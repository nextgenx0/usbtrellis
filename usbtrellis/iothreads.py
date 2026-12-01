# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Dedicated threads for the control channel: a line reader for stdin and a writer for stdout.

The reader never stops reading: it timestamps each complete line, enforces the maximum line
length with resynchronisation at the next newline, and hands batches of lines to the event loop. The writer owns
stdout so a host that reads slowly never blocks device I/O; ``log`` events go to a low-priority queue that is
dropped first when the host stalls or the buffer budget is exceeded.
"""

from __future__ import annotations

import asyncio
import collections
import os
import threading
import time
from typing import Callable, Optional

READ_CHUNK = 64 * 1024
OVERSIZE_PREFIX = 4096
WRITE_BATCH = 64 * 1024  # queued lines are joined into writes of up to this size


class LineReader(threading.Thread):
    """Reads ``\\n``-terminated lines from a file descriptor on its own thread."""

    def __init__(self, fd: int, loop: asyncio.AbstractEventLoop, *, max_line: int,
                 on_lines: Callable[[list[tuple[str, bytes, int]]], None], on_eof: Callable[[], None]) -> None:
        super().__init__(name="stdin-reader", daemon=True)
        self.fd = fd
        self.loop = loop
        self.max_line = max_line
        self.on_lines = on_lines
        self.on_eof = on_eof

    def _post(self, batch: list[tuple[str, bytes, int]]) -> bool:
        try:
            self.loop.call_soon_threadsafe(self.on_lines, batch)
            return True
        except RuntimeError:  # loop closed
            return False

    def run(self) -> None:  # noqa: C901 - one tight loop on purpose
        buf = bytearray()
        discarding = False
        prefix = b""
        while True:
            try:
                chunk = os.read(self.fd, READ_CHUNK)
            except OSError:
                chunk = b""
            if not chunk:
                break
            batch: list[tuple[str, bytes, int]] = []
            start = 0
            while True:
                nl = chunk.find(b"\n", start)
                if nl < 0:
                    if not discarding:
                        buf += chunk[start:]
                        if len(buf) > self.max_line:
                            discarding = True
                            prefix = bytes(buf[:OVERSIZE_PREFIX])
                            buf = bytearray()
                    break
                t_ns = time.perf_counter_ns()
                if discarding:
                    batch.append(("oversize", prefix, t_ns))
                    discarding = False
                    prefix = b""
                else:
                    buf += chunk[start:nl]
                    if len(buf) > self.max_line:
                        batch.append(("oversize", bytes(buf[:OVERSIZE_PREFIX]), t_ns))
                    else:
                        line = bytes(buf)
                        if line.endswith(b"\r"):
                            line = line[:-1]
                        if line.strip():
                            batch.append(("line", line, t_ns))
                    buf = bytearray()
                start = nl + 1
            if batch and not self._post(batch):
                return
        try:
            self.loop.call_soon_threadsafe(self.on_eof)
        except RuntimeError:
            pass


class OutputWriter:
    """Single writer for stdout with a high-priority and a droppable low-priority (log) queue."""

    def __init__(self, fd: int, *, stall_seconds: float = 10.0, low_budget_bytes: int = 8 * 1024 * 1024) -> None:
        self.fd = fd
        self.stall_seconds = stall_seconds
        self.low_budget = low_budget_bytes
        self._hi: collections.deque[bytes] = collections.deque()
        self._lo: collections.deque[bytes] = collections.deque()
        self._lo_bytes = 0
        self._cond = threading.Condition()
        self._closed = False
        self._broken = False
        self._write_started: Optional[float] = None
        self.dropped_low = 0
        self.writes = 0  # write calls made (lines are batched, so usually far fewer than lines)
        self._thread = threading.Thread(target=self._run, name="stdout-writer", daemon=True)
        self._thread.start()

    @property
    def broken(self) -> bool:
        return self._broken

    def stalled(self) -> bool:
        started = self._write_started
        return started is not None and time.monotonic() - started > self.stall_seconds

    def write(self, line: bytes, *, low: bool = False) -> bool:
        if self._broken:
            return False
        with self._cond:
            if low:
                if self.stalled() or self._lo_bytes + len(line) > self.low_budget:
                    self.dropped_low += 1
                    return False
                self._lo.append(line)
                self._lo_bytes += len(line)
            else:
                self._hi.append(line)
            self._cond.notify()
        return True

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._hi and not self._lo and not self._closed:
                    self._cond.wait()
                # Everything queued goes out in as few writes as possible: one syscall (and one wake-up of the
                # host's reader) per line makes a burst of output cost far more than producing it.
                if self._hi:
                    data = self._take(self._hi)
                elif self._lo:
                    data = self._take(self._lo)
                    self._lo_bytes -= len(data)
                else:
                    return  # closed and drained
            self.writes += 1
            view = memoryview(data)
            self._write_started = time.monotonic()
            try:
                while view:
                    n = os.write(self.fd, view)
                    view = view[n:]
            except OSError:
                self._broken = True
                return
            finally:
                self._write_started = None

    @staticmethod
    def _take(queue: "collections.deque[bytes]") -> bytes:
        parts = [queue.popleft()]
        size = len(parts[0])
        while queue and size + len(queue[0]) <= WRITE_BATCH:
            line = queue.popleft()
            parts.append(line)
            size += len(line)
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def close(self, timeout: float = 1.0) -> None:
        """Flush what is queued (bounded by ``timeout``) and stop the thread."""
        with self._cond:
            self._closed = True
            self._cond.notify()
        self._thread.join(timeout)
