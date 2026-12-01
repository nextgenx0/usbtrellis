# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Lanes, jobs and deadlines.

Each lane has a fixed number of worker slots and a bounded wait queue. A request that finds the queue full is
answered ``busy`` at once. Every job has a deadline: a fixed one counted from submission, or a progress deadline
(no progress for the interval) with an optional absolute cap. A job that times out while queued is answered with
``phase: "queued"``; a running one with ``phase: "running"``. Cancellation, timeouts and session changes stop the
handler task and answer within ``ABORT_GRACE`` seconds even if the handler's clean-up is still going.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from .errors import HelperError

if TYPE_CHECKING:  # pragma: no cover
    from .ops import OpSpec

log = logging.getLogger(__name__)

ABORT_GRACE = 0.7  # seconds a handler gets to clean up before the abort is answered anyway


class Job:
    def __init__(self, rid: str, spec: "OpSpec", args: Any, *, deadline_s: float, cap_s: Optional[float],
                 respond: Callable[["Job", Optional[dict], Optional[HelperError], Optional[str]], None]) -> None:
        self.rid = rid
        self.spec = spec
        self.args = args
        self.deadline_s = deadline_s
        self.cap_s = cap_s
        self.t_submit = time.monotonic()
        self.t_start: Optional[float] = None
        self.last_progress = self.t_submit
        self.state = "queued"
        self.task: Optional[asyncio.Task[Any]] = None
        self.done = False
        self.partial: dict[str, Any] = {}
        self.uses_device = False
        self._respond = respond
        self._abort: Optional[HelperError] = None
        self._abort_fut: Optional[asyncio.Future[None]] = None
        self._queue_timer: Optional[asyncio.TimerHandle] = None

    # -- timing -------------------------------------------------------------------------------------------
    def timing(self) -> dict[str, int]:
        now = time.monotonic()
        if self.t_start is None:
            return {"queued_ms": int((now - self.t_submit) * 1000), "running_ms": 0}
        return {"queued_ms": int((self.t_start - self.t_submit) * 1000), "running_ms": int((now - self.t_start) * 1000)}

    def time_left(self) -> float:
        now = time.monotonic()
        if self.spec.kind == "progress":
            left = self.last_progress + self.deadline_s - now
            if self.cap_s is not None:
                left = min(left, self.t_submit + self.cap_s - now)
            return left
        return self.t_submit + self.deadline_s - now

    def touch(self) -> None:
        self.last_progress = time.monotonic()

    # -- completion -----------------------------------------------------------------------------------------
    def finish(self, result: Optional[dict] = None, error: Optional[HelperError] = None,
               phase: Optional[str] = None) -> None:
        if self.done:
            return
        self.done = True
        self.state = "done"
        if self._queue_timer is not None:
            self._queue_timer.cancel()
        self._respond(self, result, error, phase)

    def abort(self, error: HelperError) -> None:
        """Stop a running job with ``error`` (cancel, timeout, session change)."""
        if self.done or self._abort is not None:
            return
        self._abort = error
        if self._abort_fut is not None and not self._abort_fut.done():
            self._abort_fut.set_result(None)


class Lane:
    def __init__(self, name: str, *, concurrency: int, queue_limit: int,
                 map_exception: Callable[[BaseException], HelperError],
                 make_context: Callable[[Job], Any]) -> None:
        self.name = name
        self.concurrency = concurrency
        self.queue_limit = queue_limit
        self.running: set[Job] = set()
        self.queue: collections.deque[Job] = collections.deque()
        self.map_exception = map_exception
        self.make_context = make_context

    def submit(self, job: Job) -> bool:
        """Start or queue ``job``; False when the queue is full (caller answers ``busy``)."""
        if len(self.running) < self.concurrency:
            self._start(job)
            return True
        if len(self.queue) >= self.queue_limit:
            return False
        self.queue.append(job)
        loop = asyncio.get_running_loop()
        job._queue_timer = loop.call_later(max(0.0, job.deadline_s), self._queued_timeout, job)
        return True

    def _queued_timeout(self, job: Job) -> None:
        if job.state == "queued" and not job.done:
            try:
                self.queue.remove(job)
            except ValueError:
                pass
            job.finish(error=HelperError("timeout", "deadline passed while queued"), phase="queued")

    def cancel(self, job: Job, error: HelperError) -> None:
        if job.done:
            return
        if job.state == "queued":
            try:
                self.queue.remove(job)
            except ValueError:
                pass
            job.finish(error=error, phase="queued")
        else:
            job.abort(error)

    def _start(self, job: Job) -> None:
        if job._queue_timer is not None:
            job._queue_timer.cancel()
            job._queue_timer = None
        job.state = "running"
        job.t_start = time.monotonic()
        job.last_progress = job.t_start
        self.running.add(job)
        asyncio.get_running_loop().create_task(self._supervise(job), name=f"job-{job.rid}")

    def _next(self, job: Job) -> None:
        self.running.discard(job)
        while self.queue and len(self.running) < self.concurrency:
            nxt = self.queue.popleft()
            if not nxt.done:
                self._start(nxt)

    async def _supervise(self, job: Job) -> None:
        loop = asyncio.get_running_loop()
        job._abort_fut = loop.create_future()
        try:
            ctx = self.make_context(job)
            handler: Callable[..., Awaitable[dict]] = job.spec.handler
            task = loop.create_task(handler(ctx, job.args), name=f"op-{job.spec.name}-{job.rid}")
            job.task = task
            while True:
                left = job.time_left()
                if left <= 0 and job._abort is None:
                    job._abort = HelperError("timeout", "deadline passed while running",
                                             details={"kind": job.spec.kind})
                if job._abort is not None:
                    break
                await asyncio.wait({task, job._abort_fut}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    break
            if task.done() and not task.cancelled():
                exc = task.exception()
                if exc is None:
                    job.finish(result=task.result() or {})
                else:
                    err = exc if isinstance(exc, HelperError) else self.map_exception(exc)
                    if job.partial and not err.details:
                        err.details = dict(job.partial)
                    job.finish(error=err, phase="running")
                return
            # abort path: stop the handler, give it a bounded time to clean up, answer regardless
            err = job._abort or HelperError("cancelled")
            interrupted = task.cancel()
            await asyncio.wait({task}, timeout=ABORT_GRACE)
            if not interrupted and not task.cancelled() and task.exception() is None and err.code == "cancelled":
                # it completed before the cancel took effect: report its normal result
                job.finish(result=task.result() or {})
                return
            details = dict(err.details or {})
            details.update(job.partial)
            details["timing"] = job.timing()
            err.details = details
            job.finish(error=err, phase="running")
            if not task.done():
                log.warning("op %s %s still cleaning up after abort", job.spec.name, job.rid)
        except Exception as exc:  # pragma: no cover - supervisor must never lose a job
            log.exception("supervisor failure")
            job.finish(error=HelperError("internal", f"supervisor: {exc!r}"), phase="running")
        finally:
            self._next(job)
