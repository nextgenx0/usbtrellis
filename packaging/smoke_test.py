# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Smoke test of a built release executable on a machine with no phone (CI). Needs psutil (in build.lock).

    python packaging/smoke_test.py dist/usbtrellis-helper/usbtrellis-helper.exe --json out/smoke-test.json

Checks:
- start-up: time from process start to the `hello` line (5 runs: first = cold), hello fields and versions;
- handshake (`session.hello`), `ping` round trips (p99 <= 100 ms), `session.status`;
- utility mode: `devices.list` without a network browse answers `ok` (no Apple service on CI: empty list);
- session mode with both data pipes and no phone: `state` `waiting_device` with reason
  `transport.usbmux_unavailable` or `device.not_found`;
- no listening TCP socket and no bound UDP socket owned by the helper while it waits for a device;
- shutdown: stdin EOF and `session.close` each end the process with exit code 0 within 3 s (3 s p95, 5 s max);
- command line: bad arguments exit 2, an unsupported protocol exits 3 with a `fatal` event, a bad pipe handle
  exits 4.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import queue
import statistics
import subprocess
import sys
import threading
import time

import psutil

UDID = "00008110-000A1B2C3D4E5F60"  # well-formed, not attached
EXPECT_PMD3 = "11.67.2"
SHUTDOWN_LIMIT_S = 3.0
PING_P99_LIMIT_MS = 100.0
results: dict = {"checks": [], "platform": f"{platform.system()} {platform.release()} {platform.machine()}"}
failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    results["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + str(detail) if detail != '' else ''}", flush=True)
    if not ok:
        failures.append(name)


class Helper:
    def __init__(self, exe: str, args: list[str], data_pipes: bool = False) -> None:
        kwargs: dict = {}
        self.pipe_fds: list[int] = []
        cmd = [exe, *args]
        if data_pipes:
            in_r, in_w = os.pipe()
            out_r, out_w = os.pipe()
            handles = [self._child_handle(in_r), self._child_handle(out_w)]
            cmd += ["--data-in", str(handles[0]), "--data-out", str(handles[1])]
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.lpAttributeList = {"handle_list": handles}
                kwargs["startupinfo"] = si
            else:
                kwargs["pass_fds"] = handles
            self.pipe_fds = [in_w, out_r]
            child_ends = [in_r, out_w]
        self.t0 = time.monotonic()
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
        if data_pipes:
            for fd in child_ends:
                os.close(fd)
        self.lines: "queue.Queue[dict]" = queue.Queue()
        self.stderr: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    @staticmethod
    def _child_handle(fd: int) -> int:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415

            handle = msvcrt.get_osfhandle(fd)
            os.set_handle_inheritable(handle, True)
            return handle
        os.set_inheritable(fd, True)
        return fd

    def _read(self) -> None:
        for raw in self.p.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = {"unparsed": raw.decode("utf-8", "replace")}
            msg["_rx"] = time.monotonic()
            self.lines.put(msg)

    def _read_err(self) -> None:
        for raw in self.p.stderr:
            self.stderr.append(raw.decode("utf-8", "replace").rstrip())

    def send(self, obj: dict) -> float:
        t = time.monotonic()
        self.p.stdin.write(json.dumps(obj).encode() + b"\n")
        self.p.stdin.flush()
        return t

    def wait_for(self, pred, timeout: float) -> dict | None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                m = self.lines.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                return None
            if pred(m):
                return m
        return None

    def call(self, rid: str, op: str, args: dict | None = None, timeout: float = 15) -> tuple[dict | None, float]:
        t = self.send({"v": 1, "id": rid, "op": op, "args": args or {}})
        m = self.wait_for(lambda m: m.get("re") == rid and "ok" in m, timeout)
        return m, ((m["_rx"] - t) * 1000 if m else float("nan"))

    def sockets(self) -> list[str]:
        found = []
        procs = [psutil.Process(self.p.pid)]
        procs += procs[0].children(recursive=True)
        for proc in procs:
            for c in proc.net_connections(kind="inet"):
                if c.type == 1 and c.status == psutil.CONN_LISTEN:  # SOCK_STREAM
                    found.append(f"pid {proc.pid} TCP LISTEN {c.laddr}")
                elif c.type == 2:  # SOCK_DGRAM: any bound UDP socket can receive
                    found.append(f"pid {proc.pid} UDP {c.laddr}")
        return found

    def close_stdin_and_wait(self, limit: float = 6.0) -> tuple[int | None, float]:
        t = time.monotonic()
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            code = self.p.wait(limit)
        except subprocess.TimeoutExpired:
            self.p.kill()
            return None, limit
        return code, time.monotonic() - t

    def finish(self) -> None:
        for fd in self.pipe_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait(5)


def startup(exe: str, runs: int) -> None:
    times = []
    hello = None
    for _ in range(runs):
        h = Helper(exe, ["--protocol", "1", "--utility"])
        m = h.wait_for(lambda m: True, 30)
        if m is not None:
            times.append((m["_rx"] - h.t0) * 1000)
            hello = hello or m
        h.close_stdin_and_wait()
        h.finish()
    results["startup_ms"] = {"cold": round(times[0], 1) if times else None,
                             "median_warm": round(statistics.median(times[1:]), 1) if len(times) > 1 else None,
                             "all": [round(t, 1) for t in times]}
    check("start-up: hello line from every run", len(times) == runs and hello is not None and hello.get("ev") == "hello",
          results["startup_ms"])
    if hello is None:
        return
    d = hello.get("data", {})
    results["hello"] = d
    check("hello: protocols [1], mode utility", d.get("protocols") == [1] and d.get("mode") == "utility")
    check(f"hello: pymobiledevice3 {EXPECT_PMD3}", d.get("pymobiledevice3") == EXPECT_PMD3, d.get("pymobiledevice3"))
    check("hello: helper_version and python reported", bool(d.get("helper_version")) and bool(d.get("python")),
          f"helper {d.get('helper_version')}, python {d.get('python')}")


def utility(exe: str) -> None:
    h = Helper(exe, ["--protocol", "1", "--utility"])
    try:
        h.wait_for(lambda m: m.get("ev") == "hello", 30)
        r, _ = h.call("hello", "session.hello", {"version": 1})
        check("utility: session.hello ok", bool(r and r.get("ok")), r and r.get("result"))
        lat = []
        for i in range(200):
            r, ms = h.call(f"p{i}", "ping", timeout=5)
            if r and r.get("ok"):
                lat.append(ms)
        lat.sort()
        q = lambda f: round(lat[min(len(lat) - 1, int(f * len(lat)))], 2) if lat else None  # noqa: E731
        results["ping_ms"] = {"n": len(lat), "p50": q(0.5), "p95": q(0.95), "p99": q(0.99), "max": q(1.0)}
        check(f"ping: 200/200 answered, p99 <= {PING_P99_LIMIT_MS:.0f} ms",
              len(lat) == 200 and lat[int(0.99 * len(lat))] <= PING_P99_LIMIT_MS, results["ping_ms"])
        t = time.monotonic()
        r, ms = h.call("dl", "devices.list", {"network": False}, timeout=15)
        results["devices_list"] = r and {k: r.get(k) for k in ("ok", "result", "error", "timing")}
        check("utility: devices.list (no network browse) answers ok", bool(r and r.get("ok")),
              f"{ms:.0f} ms, {r and (r.get('result') or r.get('error'))}")
        socks = h.sockets()
        check("utility: no listening/bound sockets", not socks, socks or "none")
        code, took = h.close_stdin_and_wait()
        results["shutdown_utility_eof_s"] = round(took, 3)
        check(f"utility: stdin EOF -> exit 0 within {SHUTDOWN_LIMIT_S:.0f} s",
              code == 0 and took <= SHUTDOWN_LIMIT_S, f"code {code}, {took:.3f} s")
    finally:
        h.finish()
        results["stderr_utility"] = h.stderr[-50:]


def session(exe: str, how: str) -> None:
    h = Helper(exe, ["--protocol", "1", "--udid", UDID, "--transport", "usb"], data_pipes=True)
    try:
        hello = h.wait_for(lambda m: m.get("ev") == "hello", 30)
        d = (hello or {}).get("data", {})
        check(f"session[{how}]: hello mode session, transport usb, data pipes", d.get("mode") == "session"
              and d.get("transport") == "usb" and d.get("limits", {}).get("data_pipes") is True)
        r, _ = h.call("hello", "session.hello", {"version": 1})
        check(f"session[{how}]: session.hello ok", bool(r and r.get("ok")))
        st = h.wait_for(lambda m: m.get("ev") == "state" and m["data"].get("state") == "waiting_device"
                        and "reason" in m["data"], 20)
        reason = st and st["data"].get("reason")
        if how == "eof":
            results["no_device_state"] = st and st["data"]
        check(f"session[{how}]: no phone -> waiting_device with usbmux_unavailable/device.not_found",
              reason in ("transport.usbmux_unavailable", "device.not_found"), st and st["data"])
        r, ms = h.call("p", "ping", timeout=5)
        check(f"session[{how}]: ping while waiting", bool(r and r.get("ok")), f"{ms:.1f} ms")
        r, _ = h.call("s", "session.status", timeout=5)
        check(f"session[{how}]: session.status ok", bool(r and r.get("ok")),
              r and r.get("result", {}).get("session", {}).get("state"))
        r, _ = h.call("x", "fs.list", {"path": "DCIM"}, timeout=5)
        check(f"session[{how}]: device op before ready -> session.not_ready",
              bool(r and not r.get("ok") and r["error"]["code"] == "session.not_ready"), r and r.get("error"))
        socks = h.sockets()
        check(f"session[{how}]: no listening/bound sockets", not socks, socks or "none")
        if how == "close":
            t = time.monotonic()
            r, _ = h.call("c", "session.close", timeout=5)
            try:
                code = h.p.wait(6)
            except subprocess.TimeoutExpired:
                code = None
            took = time.monotonic() - t
            check("session[close]: session.close ok", bool(r and r.get("ok")))
        else:
            code, took = h.close_stdin_and_wait()
        results[f"shutdown_session_{how}_s"] = round(took, 3)
        check(f"session[{how}]: exit 0 within {SHUTDOWN_LIMIT_S:.0f} s", code == 0 and took <= SHUTDOWN_LIMIT_S,
              f"code {code}, {took:.3f} s")
    finally:
        h.finish()
        results[f"stderr_session_{how}"] = h.stderr[-50:]


def command_line(exe: str) -> None:
    p = subprocess.run([exe, "--protocol", "1", "--udid", "x"], capture_output=True, timeout=60)
    check("command line: bad udid -> exit 2", p.returncode == 2, p.returncode)
    p = subprocess.run([exe, "--utility", "--protocol", "9"], capture_output=True, timeout=60)
    fatal = {}
    try:
        fatal = json.loads(p.stdout.splitlines()[0])
    except (ValueError, IndexError):
        pass
    check("command line: protocol 9 -> exit 3 with fatal proto.version_unsupported",
          p.returncode == 3 and fatal.get("ev") == "fatal" and fatal["data"]["code"] == "proto.version_unsupported",
          p.returncode)
    p = subprocess.run([exe, "--utility", "--protocol", "1", "--data-in", "987"], capture_output=True, timeout=60)
    check("command line: bad pipe handle -> exit 4", p.returncode == 4, p.returncode)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe")
    ap.add_argument("--json")
    ap.add_argument("--startup-runs", type=int, default=5)
    ns = ap.parse_args()
    exe = os.path.abspath(ns.exe)
    startup(exe, ns.startup_runs)
    utility(exe)
    session(exe, "eof")
    session(exe, "close")
    command_line(exe)
    results["passed"] = not failures
    results["failures"] = failures
    if ns.json:
        os.makedirs(os.path.dirname(os.path.abspath(ns.json)), exist_ok=True)
        with open(ns.json, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=1, default=str)
    print(json.dumps({k: results.get(k) for k in ("startup_ms", "ping_ms", "shutdown_utility_eof_s",
                                                  "shutdown_session_eof_s", "shutdown_session_close_s")}))
    print("SMOKE TEST " + ("PASSED" if not failures else f"FAILED: {failures}"))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
