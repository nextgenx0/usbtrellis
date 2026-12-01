# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""System log streaming.

Lines are batched into ``log`` events (at most 200 lines or 100 ms). The stream survives device loss: it stops
with the link and restarts on the next ``ready`` with a gap marker. Buffered lines are bounded to 8 MiB; lines the
helper or the stdout writer had to drop are counted and reported in ``dropped`` (cumulative).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import re
from typing import Any, Callable, Optional

from .errors import HelperError, bad_args

BATCH_LINES = 200
BATCH_SECONDS = 0.1
MAX_LINE_CHARS = 8192
MAX_BUFFER_BYTES = 8 * 1024 * 1024
LEVELS = ["debug", "info", "notice", "error", "fault"]
_LEVEL_RE = re.compile(r"<(Debug|Info|Notice|Error|Fault)>")
# "Mon DD HH:MM:SS Device process[pid] <Level>: message" (the syslog relay line shape)
_PROC_RE = re.compile(r"^\w{3}\s+\d+\s+[\d:]+\s+\S+\s+([^\[\s(]+)")


def parse_filters(args: dict) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    for key in ("process", "contains"):
        v = args.get(key)
        if v is not None:
            if not isinstance(v, str) or not 0 < len(v) <= 256:
                raise bad_args(f"{key} must be a non-empty string of at most 256 characters")
            filters[key] = v
    level = args.get("level")
    if level is not None:
        if level not in LEVELS:
            raise bad_args("level must be one of " + ", ".join(LEVELS))
        filters["level"] = level
    return filters


def line_matches(text: str, filters: dict[str, Any]) -> bool:
    if "contains" in filters and filters["contains"].lower() not in text.lower():
        return False
    if "process" in filters:
        m = _PROC_RE.match(text)
        if m is None or m.group(1) != filters["process"]:
            return False
    if "level" in filters:
        m = _LEVEL_RE.search(text)
        if m is not None and LEVELS.index(m.group(1).lower()) < LEVELS.index(filters["level"]):
            return False
    return True


def decode_line(line: Any) -> str:
    text = line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else str(line)
    text = text.encode("utf-8", "replace").decode("utf-8")  # drop lone surrogates
    return text[:MAX_LINE_CHARS]


class LogStreamer:
    def __init__(self, emit_low: Callable[[str, dict], bool]) -> None:
        self.emit_low = emit_low
        self.filters: Optional[dict[str, Any]] = None
        self.stream_id = 0
        self.seq = 0
        self.dropped = 0
        self._task: Optional[asyncio.Task[None]] = None
        self._link: Any = None

    @property
    def active(self) -> bool:
        return self.filters is not None

    async def start(self, link: Any, filters: dict[str, Any]) -> int:
        await self._stop_task()
        self.filters = filters
        self.stream_id += 1
        self.seq = 0
        try:
            source = await link.open_logs()
        except HelperError:
            self.filters = None
            raise
        except Exception as exc:  # noqa: BLE001
            self.filters = None
            raise HelperError("logs.unavailable", f"log stream could not start: {type(exc).__name__}") from exc
        self._run_source(source)
        return self.stream_id

    async def stop(self) -> None:
        self.filters = None
        await self._stop_task()

    async def on_ready(self, link: Any) -> None:
        """Restart after reconnection, with a gap marker."""
        if self.filters is None:
            return
        self.emit_low("log", {"stream": self.stream_id, "gap": True, "lines": [], "dropped": self.dropped})
        try:
            source = await link.open_logs()
        except Exception:  # noqa: BLE001 - optional feature; never affects input
            self.emit_low("log", {"stream": self.stream_id, "error": "logs.unavailable", "lines": [],
                                  "dropped": self.dropped})
            return
        self._run_source(source)

    async def on_lost(self) -> None:
        await self._stop_task()

    def _run_source(self, source: Any) -> None:
        self._task = asyncio.get_running_loop().create_task(self._pump(source), name="log-stream")

    async def _stop_task(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(task, 1.0)

    async def _pump(self, source: Any) -> None:
        buf: collections.deque[dict] = collections.deque()
        size = 0
        flush_now = asyncio.Event()
        filters = self.filters or {}

        async def reader() -> None:
            nonlocal size
            try:
                async for raw in source:
                    text = decode_line(raw)
                    if not text or not line_matches(text, filters):
                        continue
                    self.seq += 1
                    if size + len(text) > MAX_BUFFER_BYTES:
                        self.dropped += 1
                        continue
                    buf.append({"seq": self.seq, "text": text})
                    size += len(text)
                    if len(buf) >= BATCH_LINES:
                        flush_now.set()
            finally:
                flush_now.set()

        task = asyncio.get_running_loop().create_task(reader())
        try:
            while True:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(BATCH_SECONDS):
                        await flush_now.wait()
                flush_now.clear()
                while buf:
                    lines = []
                    while buf and len(lines) < BATCH_LINES:
                        item = buf.popleft()
                        size -= len(item["text"])
                        lines.append(item)
                    if not self.emit_low("log", {"stream": self.stream_id, "lines": lines, "dropped": self.dropped}):
                        self.dropped += len(lines)
                if task.done():
                    break
        finally:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            aclose = getattr(source, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(aclose(), 1.0)
