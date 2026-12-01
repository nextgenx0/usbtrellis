# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Bulk data side channel.

Frame layout (protocol v1, little-endian, 20-byte header, then the payload):

    offset 0  u32  stream id
    offset 4  u32  flags      bit 0 END (end of stream), bit 1 ERROR (payload = UTF-8 error code)
    offset 8  u64  offset     byte offset of the payload within the stream
    offset 16 u32  length     payload length, at most 1 MiB

data-out (helper -> host): stream ids are assigned by the helper and named in a progress message or result.
data-in (host -> helper): stream ids are chosen by the host in the consuming request; the helper grants credit in
progress messages (``"credit"`` = total bytes the host may have sent so far) and rejects frames beyond it.
"""

from __future__ import annotations

import asyncio
import collections
import os
import struct
import threading
from typing import Callable, Optional

from .errors import HelperError

HEADER = struct.Struct("<IIQI")
HEADER_SIZE = HEADER.size
FLAG_END = 0x1
FLAG_ERROR = 0x2
MAX_PAYLOAD = 1024 * 1024
MAX_STREAM_ID = 0xFFFFFFFF


def encode_header(stream_id: int, flags: int, offset: int, length: int) -> bytes:
    return HEADER.pack(stream_id, flags, offset, length)


def decode_header(data: bytes) -> tuple[int, int, int, int]:
    return HEADER.unpack(data)


def _read_exact(fd: int, n: int) -> Optional[bytes]:
    parts = []
    while n > 0:
        try:
            chunk = os.read(fd, min(n, 1 << 20))
        except OSError:
            return None
        if not chunk:
            return None
        parts.append(chunk)
        n -= len(chunk)
    return b"".join(parts)


class DataOut:
    """Writes frames to the data-out pipe on a dedicated thread; producers await when too much is pending."""

    def __init__(self, fd: int, loop: asyncio.AbstractEventLoop, *, max_pending: int = 8 * 1024 * 1024) -> None:
        self.fd = fd
        self.loop = loop
        self.max_pending = max_pending
        self._pending = 0
        self._queue: collections.deque[tuple[bytes, bytes, Optional[Callable[[], None]]]] = collections.deque()
        self._cond = threading.Condition()
        self._waiters: list[asyncio.Future[None]] = []
        self._next_id = 1
        self._closed = False
        self.broken = False
        self._thread = threading.Thread(target=self._run, name="data-out", daemon=True)
        self._thread.start()

    def new_stream_id(self) -> int:
        sid = self._next_id
        self._next_id = 1 if self._next_id >= MAX_STREAM_ID else self._next_id + 1
        return sid

    async def send(self, stream_id: int, offset: int, payload: bytes = b"", flags: int = 0) -> None:
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("payload too large")
        while True:
            if self.broken or self._closed:
                raise HelperError("data.unavailable", "data-out pipe is closed")
            if self._pending < self.max_pending:
                break
            fut = self.loop.create_future()
            self._waiters.append(fut)
            await fut
        header = encode_header(stream_id, flags, offset, len(payload))
        with self._cond:
            self._pending += len(header) + len(payload)
            self._queue.append((header, payload, None))
            self._cond.notify_all()

    def send_blocking(self, stream_id: int, offset: int, payload: bytes, flags: int = 0, *,
                      stop: Callable[[], bool], on_written: Optional[Callable[[], None]] = None) -> bool:
        """Queue a frame from a non-loop thread, waiting while too much is pending (checks ``stop`` every 50 ms).

        Returns False when the pipe is broken or closed or ``stop()`` became true; ``on_written`` runs on the writer
        thread once the frame has been written to the pipe.
        """
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("payload too large")
        header = encode_header(stream_id, flags, offset, len(payload))
        with self._cond:
            while self._pending >= self.max_pending:
                if self.broken or self._closed or stop():
                    return False
                self._cond.wait(0.05)
            if self.broken or self._closed:
                return False
            self._pending += len(header) + len(payload)
            self._queue.append((header, payload, on_written))
            self._cond.notify_all()
        return True

    async def end(self, stream_id: int, offset: int, error_code: Optional[str] = None) -> None:
        if error_code is None:
            await self.send(stream_id, offset, b"", FLAG_END)
        else:
            await self.send(stream_id, offset, error_code.encode("utf-8"), FLAG_END | FLAG_ERROR)

    def end_nowait(self, stream_id: int, offset: int, error_code: str) -> None:
        """Queue an error end frame without waiting for space (used while a job is being cancelled)."""
        if self.broken or self._closed:
            return
        payload = error_code.encode("utf-8")
        header = encode_header(stream_id, FLAG_END | FLAG_ERROR, offset, len(payload))
        with self._cond:
            self._pending += len(header) + len(payload)
            self._queue.append((header, payload, None))
            self._cond.notify_all()

    def _wake(self) -> None:
        if self._pending < self.max_pending // 2 or self.broken:
            waiters, self._waiters = self._waiters, []
            for fut in waiters:
                if not fut.done():
                    fut.set_result(None)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait()
                if not self._queue:
                    return
                header, payload, on_written = self._queue.popleft()
            try:
                for part in (header, payload):
                    view = memoryview(part)
                    while view:
                        n = os.write(self.fd, view)
                        view = view[n:]
            except OSError:
                self.broken = True
            if on_written is not None and not self.broken:
                try:
                    on_written()
                except Exception:  # noqa: BLE001 - a statistics callback must not stop the writer
                    pass
            with self._cond:
                self._pending -= len(header) + len(payload)
                self._cond.notify_all()  # wakes send_blocking() callers
            try:
                self.loop.call_soon_threadsafe(self._wake)
            except RuntimeError:
                return
            if self.broken:
                return

    def close(self, timeout: float = 1.0) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._thread.join(timeout)
        try:
            os.close(self.fd)
        except OSError:
            pass


UNBOUNDED = (1 << 64) - 1  # total of a data-in stream without a declared length (the USB relay's bulk OUT stream)


class InStream:
    """One host-to-helper stream with credit accounting."""

    def __init__(self, stream_id: int, total: int) -> None:
        self.stream_id = stream_id
        self.total = total
        self.granted = 0
        self.arrived = 0
        self.failed: Optional[str] = None
        self.queue: asyncio.Queue[tuple[int, int, bytes]] = asyncio.Queue()

    def grant(self, n: int) -> int:
        """Grant ``n`` more bytes (bounded by the declared total); returns the new cumulative credit."""
        self.granted = min(self.total, self.granted + n)
        return self.granted

    def _fail(self, code: str) -> None:
        if self.failed is None:
            self.failed = code
            self.queue.put_nowait((FLAG_ERROR | FLAG_END, self.arrived, code.encode()))

    async def read(self) -> tuple[int, int, bytes]:
        return await self.queue.get()


class DataIn:
    """Reads frames from the data-in pipe on a thread and routes them to open streams on the loop."""

    def __init__(self, fd: int, loop: asyncio.AbstractEventLoop, *,
                 on_error: Callable[[str, str], None]) -> None:
        self.fd = fd
        self.loop = loop
        self.on_error = on_error
        self.streams: dict[int, InStream] = {}
        self.orphan_frames = 0
        self.broken = False
        self._thread = threading.Thread(target=self._run, name="data-in", daemon=True)
        self._thread.start()

    def open_stream(self, stream_id: int, total: int) -> InStream:
        if self.broken:
            raise HelperError("data.unavailable", "data-in pipe is closed")
        if stream_id in self.streams:
            raise HelperError("proto.bad_args", "stream id already in use", details={"stream": stream_id})
        stream = InStream(stream_id, total)
        self.streams[stream_id] = stream
        return stream

    def close_stream(self, stream_id: int) -> None:
        self.streams.pop(stream_id, None)

    def _dispatch(self, stream_id: int, flags: int, offset: int, payload: bytes) -> None:
        stream = self.streams.get(stream_id)
        if stream is None:
            self.orphan_frames += 1  # e.g. frames still in flight for a cancelled stream
            return
        if stream.failed is not None:
            return
        if flags & FLAG_ERROR:
            stream.queue.put_nowait((flags, offset, payload))
            return
        if offset != stream.arrived or stream.arrived + len(payload) > stream.granted:
            stream._fail("data.flow_violation")
            return
        stream.arrived += len(payload)
        stream.queue.put_nowait((flags, offset, payload))

    def _desync(self, reason: str, code: str = "data.desync") -> None:
        self.broken = True
        for stream in list(self.streams.values()):
            stream._fail("data.unavailable")
        self.on_error(code, reason)

    def _run(self) -> None:
        while True:
            head = _read_exact(self.fd, HEADER_SIZE)
            if head is None:
                break
            stream_id, flags, offset, length = decode_header(head)
            if length > MAX_PAYLOAD:
                self._post(self._desync, f"frame length {length} exceeds {MAX_PAYLOAD}")
                return
            payload = _read_exact(self.fd, length) if length else b""
            if payload is None:
                break
            if not self._post(self._dispatch, stream_id, flags, offset, payload):
                return
        self._post(self._desync, "data-in pipe closed", "data.closed")

    def _post(self, fn: Callable[..., None], *args: object) -> bool:
        try:
            self.loop.call_soon_threadsafe(fn, *args)
            return True
        except RuntimeError:
            return False
