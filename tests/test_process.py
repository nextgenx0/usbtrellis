# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Process-level conformance: the helper as a separate process wired to the fake device, driven only through its
real stdin/stdout and both inherited data pipes.

By default the process is `python -m usbtrellis.testing.fake_main`. With USBTRELLIS_FAKE_EXE set to the TEST-ONLY
frozen bundle (packaging/usbtrellis-helper-test.spec) the same tests run against frozen code; CI does that on Windows.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import time

import pytest

HELPER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UDID = "00008110-000A1B2C3D4E5F60"
HEADER = struct.Struct("<IIQI")
FLAG_END = 1


def helper_command() -> list[str]:
    exe = os.environ.get("USBTRELLIS_FAKE_EXE")
    return [exe] if exe else [sys.executable, "-m", "usbtrellis.testing.fake_main"]


def _child_handle(fd: int) -> int:
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415

        handle = msvcrt.get_osfhandle(fd)
        os.set_handle_inheritable(handle, True)
        return handle
    os.set_inheritable(fd, True)
    return fd


class Proc:
    """A helper process with data pipes; collects stdout messages and data-out frames on threads."""

    def __init__(self, *extra: str, utility: bool = False, pipes: bool | None = None) -> None:
        cmd = helper_command() + ["--protocol", "1"]
        kwargs: dict = {}
        self.din_w = self.dout_r = None
        pipes = not utility if pipes is None else pipes
        if utility:
            cmd.append("--utility")
        else:
            cmd += ["--udid", UDID, "--transport", "usb"]
        if pipes:
            in_r, self.din_w = os.pipe()
            self.dout_r, out_w = os.pipe()
            handles = [_child_handle(in_r), _child_handle(out_w)]
            cmd += ["--data-in", str(handles[0]), "--data-out", str(handles[1])]
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.lpAttributeList = {"handle_list": handles}
                kwargs["startupinfo"] = si
            else:
                kwargs["pass_fds"] = handles
        cmd += list(extra)
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA", "WINDIR")}
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  cwd=HELPER_DIR, env=env, **kwargs)
        if pipes:
            os.close(in_r)
            os.close(out_w)
        self.messages: list[dict] = []
        self.cond = threading.Condition()
        self.streams: dict[int, bytearray] = {}
        self.ended: set[int] = set()
        self.ids = iter(range(1, 1 << 30))
        threading.Thread(target=self._read, daemon=True).start()
        if self.dout_r is not None:
            threading.Thread(target=self._read_data, daemon=True).start()

    def _read(self) -> None:
        for raw in self.p.stdout:
            msg = json.loads(raw)
            with self.cond:
                self.messages.append(msg)
                self.cond.notify_all()

    def _read_data(self) -> None:
        f = os.fdopen(self.dout_r, "rb", buffering=0)

        def exact(n: int) -> bytes | None:
            out = b""
            while len(out) < n:
                c = f.read(n - len(out))
                if not c:
                    return None
                out += c
            return out

        while True:
            head = exact(HEADER.size)
            if head is None:
                return
            sid, flags, offset, length = HEADER.unpack(head)
            payload = exact(length) if length else b""
            if payload is None:
                return
            with self.cond:
                buf = self.streams.setdefault(sid, bytearray())
                assert offset == len(buf)
                buf += payload
                if flags & FLAG_END:
                    self.ended.add(sid)
                self.cond.notify_all()

    def send(self, obj: dict) -> None:
        self.p.stdin.write(json.dumps(obj).encode() + b"\n")
        self.p.stdin.flush()

    def wait_for(self, pred, timeout: float = 10.0) -> dict:
        end = time.monotonic() + timeout
        with self.cond:
            i = 0
            while True:
                while i < len(self.messages):  # each message is tested once (no quadratic rescans)
                    if pred(self.messages[i]):
                        return self.messages[i]
                    i += 1
                left = end - time.monotonic()
                if left <= 0:
                    raise TimeoutError("message not received")
                self.cond.wait(left)

    def request(self, op: str, args: dict | None = None, **extra) -> str:
        rid = f"r{next(self.ids)}"
        self.send({"v": 1, "id": rid, "op": op, "args": args or {}, **extra})
        return rid

    def call(self, op: str, args: dict | None = None, timeout: float = 10.0, **extra) -> dict:
        rid = self.request(op, args, **extra)
        return self.wait_for(lambda m: m.get("re") == rid and "ok" in m, timeout)

    def ready(self) -> int:
        self.wait_for(lambda m: m.get("ev") == "hello")
        assert self.call("session.hello", {"version": 1})["ok"]
        return self.wait_for(lambda m: m.get("ev") == "state" and m["data"]["state"] == "ready")["data"]["epoch"]

    def credit(self, rid: str, sid: int) -> int:
        with self.cond:
            return max([m["progress"].get("credit", 0) for m in self.messages
                        if m.get("re") == rid and "progress" in m and m["progress"].get("stream") == sid] or [0])

    def write_stream(self, rid: str, sid: int, data: bytes) -> None:
        sent = 0
        end = time.monotonic() + 30
        while sent < len(data):
            credit = self.credit(rid, sid)
            if credit <= sent:
                assert time.monotonic() < end, "no credit"
                time.sleep(0.002)
                continue
            n = min(256 * 1024, credit - sent, len(data) - sent)
            os.write(self.din_w, HEADER.pack(sid, 0, sent, n) + data[sent:sent + n])
            sent += n
        os.write(self.din_w, HEADER.pack(sid, FLAG_END, sent, 0))

    def wait_stream(self, sid: int, timeout: float = 15.0) -> bytes:
        end = time.monotonic() + timeout
        with self.cond:
            while sid not in self.ended:
                left = end - time.monotonic()
                assert left > 0, "stream did not end"
                self.cond.wait(left)
            return bytes(self.streams[sid])

    def close(self, timeout: float = 6.0) -> tuple[int | None, float]:
        t = time.monotonic()
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            code = self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            code = None
        took = time.monotonic() - t
        if self.din_w is not None:
            try:
                os.close(self.din_w)
            except OSError:
                pass
        return code, took


@pytest.fixture
def proc():
    p = Proc()
    yield p
    if p.p.poll() is None:
        p.close()


def test_hello_first_and_handshake_rules(proc):
    hello = proc.wait_for(lambda m: True)
    assert hello["ev"] == "hello" and hello["data"]["protocols"] == [1] and hello["data"]["mode"] == "session"
    assert hello["data"]["limits"]["data_pipes"] is True
    assert proc.call("ping")["error"]["code"] == "proto.handshake_required"
    proc.send({"v": 1, "op": "input.touch", "n": 1, "args": {"contacts": []}})
    proc.wait_for(lambda m: m.get("ev") == "input_rejected")
    assert proc.call("session.hello", {"version": 1})["ok"]
    assert proc.call("ping")["ok"]


def test_version_unsupported_exits_3():
    p = Proc()
    p.wait_for(lambda m: m.get("ev") == "hello")
    r = p.call("session.hello", {"version": 2})
    assert r["error"]["code"] == "proto.version_unsupported"
    assert p.p.wait(6) == 3
    p.close()


def test_framing_errors_and_duplicate_ids(proc):
    proc.ready()
    proc.p.stdin.write(b"{not json\n\xff\xfe\n[1]\n")
    proc.p.stdin.flush()
    for reason in ("invalid_json", "invalid_utf8", "not_object"):
        proc.wait_for(lambda m, r=reason: m.get("ev") == "proto_error" and m["data"]["reason"] == r)
    proc.p.stdin.write(b'{"v":1,"id":"' + b"x" * 1_100_000 + b'","op":"ping","args":{}}\n')
    proc.p.stdin.flush()
    proc.wait_for(lambda m: m.get("ev") == "proto_error" and m["data"]["reason"] == "too_large"
                  or m.get("error", {}).get("code") == "proto.too_large")
    assert proc.call("ping")["ok"]  # the reader carried on
    assert proc.call("no.such.op")["error"]["code"] == "proto.unknown_op"


def test_ready_info_status_and_stale_epoch(proc):
    epoch = proc.ready()
    r = proc.call("device.info")
    assert r["ok"] and r["result"]["identity"]["values"]["udid"] == UDID
    st = proc.call("session.status")["result"]
    assert st["session"]["state"] == "ready"
    assert proc.call("device.info", epoch=epoch + 1)["error"]["code"] == "session.stale_epoch"
    assert proc.call("apps.list")["ok"]
    assert proc.call("cancel", {"target": "nothing"})["result"] == {"found": False}


def test_file_write_then_read_through_data_pipes(proc):
    proc.ready()
    data = os.urandom(3 * 1024 * 1024 + 77)
    digest = hashlib.sha256(data).hexdigest()
    rid = proc.request("fs.write", {"path": "DCIM/p.bin", "mode": "create", "length": len(data), "stream": 5,
                                    "sha256": digest})
    proc.write_stream(rid, 5, data)
    r = proc.wait_for(lambda m: m.get("re") == rid and "ok" in m, 30)
    assert r["ok"], r
    r = proc.call("fs.read", {"path": "DCIM/p.bin"}, timeout=30)
    assert r["ok"], r
    assert r["result"]["sha256"] == digest and r["result"]["bytes"] == len(data)
    assert proc.wait_stream(r["result"]["stream"]) == data
    st = proc.call("fs.stat", {"path": "DCIM/p.bin"})["result"]
    assert st["size"] == len(data) and st["version"].startswith("v1-")


def test_input_and_text(proc):
    epoch = proc.ready()
    proc.send({"v": 1, "op": "input.touch", "n": 1, "epoch": epoch,
               "args": {"contacts": [{"finger": 0, "phase": "down", "x": 2, "y": 0.5}]}})
    rej = proc.wait_for(lambda m: m.get("ev") == "input_rejected")["data"]
    assert rej["n"] == 1 and rej["op"] == "input.touch"
    for n, phase in ((2, "down"), (3, "move"), (4, "up")):
        proc.send({"v": 1, "op": "input.touch", "n": n, "epoch": epoch,
                   "args": {"contacts": [{"finger": 0, "phase": phase, "x": 0.5, "y": 0.5}]}})
    proc.send({"v": 1, "op": "input.button", "n": 5, "epoch": epoch, "args": {"button": "home", "action": "press"}})
    r = proc.call("text.enter", {"text": "Hello 123", "method": "type"}, timeout=15)
    assert r["ok"], r
    assert not [m for m in proc.messages if m.get("ev") == "input_rejected" and m["data"]["n"] != 1]


def test_eof_with_finger_down_exits_quickly(proc):
    """stdin EOF -> exit 0 within 3 s, also with input held."""
    epoch = proc.ready()
    proc.send({"v": 1, "op": "input.touch", "n": 1, "epoch": epoch,
               "args": {"contacts": [{"finger": 0, "phase": "down", "x": 0.3, "y": 0.3}]}})
    time.sleep(0.1)
    code, took = proc.close()
    assert code == 0 and took < 3.0, (code, took)


def test_session_close_exits_quickly(proc):
    proc.ready()
    t = time.monotonic()
    assert proc.call("session.close")["ok"]
    assert proc.p.wait(5) == 0 and time.monotonic() - t < 3.0


def test_unresponsive_device_shutdown_bounded():
    """Against the process: the device never answers; closing stdin still ends it within 3 s."""
    p = Proc("--fake-unresponsive")
    p.wait_for(lambda m: m.get("ev") == "hello")
    assert p.call("session.hello", {"version": 1})["ok"]
    time.sleep(0.5)
    code, took = p.close()
    assert code == 0 and took < 3.0, (code, took)


def test_utility_mode_lists_fake_device():
    p = Proc(utility=True)
    hello = p.wait_for(lambda m: m.get("ev") == "hello")
    assert hello["data"]["mode"] == "utility"
    assert p.call("session.hello", {"version": 1})["ok"]
    r = p.call("devices.list", {"network": False})
    assert r["ok"] and [d["udid"] for d in r["result"]["devices"]] == [UDID]
    assert p.call("fs.list")["error"]["code"] == "unsupported"
    code, took = p.close()
    assert code == 0 and took < 3.0


def test_ping_latency_under_file_transfer(proc):
    """Smoke test against the process: ping stays fast while a file streams on data-out."""
    proc.ready()
    data = os.urandom(8 * 1024 * 1024)
    rid = proc.request("fs.write", {"path": "DCIM/big.bin", "mode": "create", "length": len(data), "stream": 9})
    proc.write_stream(rid, 9, data)
    assert proc.wait_for(lambda m: m.get("re") == rid and "ok" in m, 30)["ok"]
    rid = proc.request("fs.read", {"path": "DCIM/big.bin"})
    lat = []
    for _ in range(50):
        t = time.monotonic()
        assert proc.call("ping")["ok"]
        lat.append((time.monotonic() - t) * 1000)
    lat.sort()
    assert proc.wait_for(lambda m: m.get("re") == rid and "ok" in m, 30)["ok"]
    assert lat[int(0.99 * len(lat))] < 100, lat


def test_utility_mode_usb_relay_with_scripted_phone(tmp_path):
    """Activation, relay and close through the real process with the scripted libusb0 stand-in (no Apple service)."""
    scenario = {"devices": [{"serial": UDID.replace("-", ""), "reenumerate_ms": 200, "script": [
        {"in_hex": "00000010" + "70696e67" + "00" * 8},
        {"wait_writes": 1},
        {"in_hex": "abcdef"},
        {"wait_match": "73746f70"},
        {"in_hex": "0102"},
    ]}]}
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    p = Proc("--fake-usb", str(path), utility=True, pipes=True)
    try:
        p.wait_for(lambda m: m.get("ev") == "hello")
        assert p.call("session.hello", {"version": 1})["ok"]
        r = p.call("usb.activate", {"udid": UDID, "enable": True, "wait_ms": 5000}, timeout=15)
        assert r["ok"] and r["result"]["reappeared"] and r["result"]["interface"]["interface"] == 2, r
        rid = p.request("usb.relay", {"udid": UDID, "out_stream": 9, "clear_halt": True})
        first = p.wait_for(lambda m: m.get("re") == rid and "progress" in m)["progress"]
        sid = first["stream"]
        assert first["ep_in"] == 0x86 and first["ep_out"] == 0x05 and first["credit"] > 0
        with p.cond:
            p.cond.wait_for(lambda: len(p.streams.get(sid, b"")) >= 16, 5)
        os.write(p.din_w, HEADER.pack(9, 0, 0, 4) + b"pong")
        with p.cond:
            p.cond.wait_for(lambda: len(p.streams.get(sid, b"")) >= 19, 5)
        os.write(p.din_w, HEADER.pack(9, 0, 4, 4) + b"stop")
        with p.cond:
            p.cond.wait_for(lambda: len(p.streams.get(sid, b"")) >= 21, 5)
        assert p.call("usb.relay.close", {"relay": rid})["result"] == {"found": True}
        res = p.wait_for(lambda m: m.get("re") == rid and "ok" in m, 10)
        assert res["ok"] and res["result"]["reason"] == "closed", res
        assert res["result"]["in"]["bytes"] == 21 and res["result"]["out"]["transfers"] == 2
        assert p.wait_stream(sid) == bytes.fromhex("00000010" + "70696e67" + "00" * 8 + "abcdef0102")
        r = p.call("usb.activate", {"udid": UDID, "enable": False, "wait_ms": 5000}, timeout=15)
        assert r["ok"] and r["result"]["reappeared"] and r["result"]["interface"] is None, r
    finally:
        code, took = p.close()
    assert code == 0 and took < 4
