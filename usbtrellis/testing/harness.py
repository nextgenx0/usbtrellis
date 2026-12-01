# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Drive a helper in-process through real pipes (stdin/stdout/data-in/data-out) for tests and benchmarks."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import os
import threading
import time
from typing import Any, Callable, Optional

from ..bulk import FLAG_END, FLAG_ERROR, HEADER_SIZE, decode_header, encode_header
from ..server import Helper, HelperConfig
from ..session import SessionConfig
from .fakes import FakeConnector, FakeDevice


class Stream:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.ended = False
        self.error: Optional[str] = None
        self.offsets_ok = True
        self.next_offset = 0
        self.frames = 0

    @property
    def data(self) -> bytes:
        return b"".join(self.chunks)


class HelperHarness:
    def __init__(self, device: Optional[FakeDevice] = None, *, mode: str = "session", transport: str = "usb",
                 connector: Optional[FakeConnector] = None, session_config: Optional[SessionConfig] = None,
                 udid: Optional[str] = None, usb: Any = None) -> None:
        self.usb = usb
        self.discard: set[int] = set()  # data-out streams that are only counted (throughput tests)
        self.connector = connector or FakeConnector(device)
        self.device = self.connector.device
        self.mode = mode
        self.transport = transport
        self.udid = udid or self.device.udid
        self.session_config = session_config or SessionConfig(backoff_first_s=0.05, backoff_cap_s=0.2, poll_s=0.2)
        self.messages: list[dict] = []
        self.raw_lines = 0
        self.cond = threading.Condition()
        self.streams: dict[int, Stream] = {}
        self.ids = itertools.count(1)
        self.exit_code: Optional[int] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.helper: Optional[Helper] = None

    # -- lifecycle ----------------------------------------------------------------------------------------------
    def start(self) -> "HelperHarness":
        self.in_r, self.in_w = os.pipe()
        self.out_r, self.out_w = os.pipe()
        self.din_r, self.din_w = os.pipe()
        self.dout_r, self.dout_w = os.pipe()
        self.helper = Helper(mode=self.mode, udid=self.udid if self.mode == "session" else None,
                             transport=self.transport if self.mode == "session" else None,
                             stdin_fd=self.in_r, stdout_fd=self.out_w, data_in_fd=self.din_r,
                             data_out_fd=self.dout_w, connector=self.connector,
                             config=HelperConfig(hard_exit=False, session=self.session_config), usb=self.usb)
        ready = threading.Event()

        def run() -> None:
            self.loop = asyncio.new_event_loop()
            ready.set()
            try:
                assert self.helper is not None
                self.exit_code = self.loop.run_until_complete(self.helper.run())
            finally:
                os.close(self.out_w)
                self.loop.close()

        self.thread = threading.Thread(target=run, name="helper-under-test", daemon=True)
        self.thread.start()
        ready.wait(5)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_data, daemon=True).start()
        return self

    def close(self, timeout: float = 6.0) -> Optional[int]:
        try:
            os.close(self.in_w)
        except OSError:
            pass
        self.thread.join(timeout)
        for fd in (self.din_w, self.in_r, self.din_r):
            try:
                os.close(fd)
            except OSError:
                pass
        return self.exit_code

    def __enter__(self) -> "HelperHarness":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- readers --------------------------------------------------------------------------------------------------
    def _read_stdout(self) -> None:
        buf = b""
        while True:
            try:
                chunk = os.read(self.out_r, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            *lines, buf = buf.split(b"\n")
            parsed = []
            for line in lines:
                if not line:
                    continue
                try:
                    parsed.append(json.loads(line))
                except ValueError:  # keep reading: a bad line must fail the test that looks for it, not all later waits
                    parsed.append({"_bad_line": line[:200].decode("utf-8", "replace")})
            with self.cond:
                self.raw_lines += len(parsed)
                for msg in parsed:
                    msg["_rx"] = time.perf_counter()
                self.messages.extend(parsed)
                self.cond.notify_all()
        with self.cond:
            self.cond.notify_all()

    def _read_data(self) -> None:
        def exact(n: int) -> Optional[bytes]:
            out = b""
            while len(out) < n:
                try:
                    c = os.read(self.dout_r, n - len(out))
                except OSError:
                    return None
                if not c:
                    return None
                out += c
            return out

        while True:
            head = exact(HEADER_SIZE)
            if head is None:
                return
            sid, flags, offset, length = decode_header(head)
            payload = exact(length) if length else b""
            if payload is None:
                return
            with self.cond:
                st = self.streams.setdefault(sid, Stream())
                if offset != st.next_offset:
                    st.offsets_ok = False
                if flags & FLAG_ERROR:
                    st.error = payload.decode()
                elif payload:
                    if sid not in self.discard:
                        st.chunks.append(payload)
                    st.next_offset += len(payload)
                    st.frames += 1
                if flags & FLAG_END:
                    st.ended = True
                self.cond.notify_all()

    # -- sending --------------------------------------------------------------------------------------------------
    def send_raw(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self.in_w, view)
            view = view[n:]

    def send(self, obj: dict) -> None:
        self.send_raw((json.dumps(obj) + "\n").encode())

    def request(self, op: str, args: Optional[dict] = None, *, rid: Optional[str] = None, **extra: Any) -> str:
        rid = rid or f"r{next(self.ids)}"
        msg = {"v": 1, "id": rid, "op": op, "args": args or {}}
        msg.update(extra)
        self.send(msg)
        return rid

    def call_op(self, op: str, args: Optional[dict] = None, timeout: float = 10.0, **extra: Any) -> dict:
        return self.wait_response(self.request(op, args, **extra), timeout)

    def send_frame(self, sid: int, offset: int, payload: bytes = b"", flags: int = 0) -> None:
        data = encode_header(sid, flags, offset, len(payload)) + payload
        view = memoryview(data)
        while view:
            n = os.write(self.din_w, view)
            view = view[n:]

    def input(self, op: str, args: dict, n: int, epoch: Optional[int] = None) -> None:
        self.send({"v": 1, "op": op, "n": n, "epoch": self.epoch() if epoch is None else epoch, "args": args})

    # -- waiting ----------------------------------------------------------------------------------------------------
    def wait_for(self, pred: Callable[[dict], bool], timeout: float = 5.0, start: int = 0) -> dict:
        deadline = time.monotonic() + timeout
        with self.cond:
            i = start
            while True:
                # Test each message once: rescanning the whole list on every wake-up is quadratic and, with the
                # lock held, starves the stdout reader during large bursts (tens of thousands of events).
                msgs = self.messages
                while i < len(msgs):
                    if pred(msgs[i]):
                        return msgs[i]
                    i += 1
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("message not received")
                self.cond.wait(left)

    def wait_response(self, rid: str, timeout: float = 10.0) -> dict:
        return self.wait_for(lambda m: m.get("re") == rid and "ok" in m, timeout)

    def responses(self, rid: str) -> list[dict]:
        with self.cond:
            return [m for m in self.messages if m.get("re") == rid and "ok" in m]

    def progress(self, rid: str) -> list[dict]:
        with self.cond:
            return [m["progress"] for m in self.messages if m.get("re") == rid and "progress" in m]

    def events(self, name: str) -> list[dict]:
        with self.cond:
            return [m for m in self.messages if m.get("ev") == name]

    def wait_event(self, name: str, pred: Callable[[dict], bool] = lambda d: True, timeout: float = 5.0) -> dict:
        return self.wait_for(lambda m: m.get("ev") == name and pred(m.get("data", {})), timeout)

    def wait_state(self, state: str, timeout: float = 5.0, **match: Any) -> dict:
        def ok(d: dict) -> bool:
            return d.get("state") == state and all(d.get(k) == v for k, v in match.items())

        return self.wait_event("state", ok, timeout)["data"]

    def epoch(self) -> int:
        assert self.helper is not None and self.helper.session is not None
        return self.helper.session.epoch

    def handshake(self, options: Optional[dict] = None) -> dict:
        self.wait_event("hello")
        resp = self.call_op("session.hello", {"version": 1, "options": options or {}})
        assert resp["ok"], resp
        return resp

    def ready(self, options: Optional[dict] = None, timeout: float = 5.0) -> "HelperHarness":
        self.handshake(options)
        self.wait_state("ready", timeout)
        return self

    def wait_stream(self, sid: int, timeout: float = 10.0) -> Stream:
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                st = self.streams.get(sid)
                if st is not None and st.ended:
                    return st
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("stream not ended")
                self.cond.wait(left)

    def call(self, fn: Callable[[], Any], timeout: float = 5.0) -> Any:
        """Run ``fn`` on the helper's event loop and return its result."""
        assert self.loop is not None

        async def wrap() -> Any:
            return fn()

        return asyncio.run_coroutine_threadsafe(wrap(), self.loop).result(timeout)

    def write_stream(self, rid: str, sid: int, data: bytes, *, chunk: int = 256 * 1024,
                     stop_at: Optional[int] = None) -> None:
        """Send ``data`` on data-in honouring the credit the helper grants in progress messages."""
        sent = 0
        deadline = time.monotonic() + 30
        while sent < len(data):
            if stop_at is not None and sent >= stop_at:
                return
            credit = max([p.get("credit", 0) for p in self.progress(rid) if p.get("stream") == sid] or [0])
            if credit <= sent:
                if self.responses(rid):
                    return
                if time.monotonic() > deadline:
                    raise TimeoutError("no credit")
                time.sleep(0.002)
                continue
            n = min(chunk, credit - sent, len(data) - sent)
            self.send_frame(sid, sent, data[sent: sent + n])
            sent += n
        self.send_frame(sid, sent, b"", FLAG_END)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
