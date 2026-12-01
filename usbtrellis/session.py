# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Session lifecycle and automatic recovery.

States: starting -> waiting_device -> needs_user(reason) -> preparing(phase) -> ready(epoch) ->
reconnecting(reason) -> ready(epoch + 1) ... -> stopped(reason).

Every step is bounded by a timeout. ``needs_user`` re-checks at most every ``poll_s`` seconds and continues by
itself when the condition clears; ``reconnecting`` retries with exponential backoff capped at ``backoff_cap_s``
until the host closes the session. Permanent conditions (identity mismatch, unsupported OS) move to ``stopped``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from .device.api import Connector, DeviceCondition, DeviceLink, LockdownHandle
from .errors import HelperError

log = logging.getLogger(__name__)


@dataclass
class SessionConfig:
    lockdown_timeout: float = 8.0
    checks_timeout: float = 5.0
    tunnel_timeout: float = 15.0
    services_timeout: float = 12.0
    close_timeout: float = 2.0
    poll_s: float = 2.0
    backoff_first_s: float = 0.25
    backoff_cap_s: float = 2.0  # at most 5 s between attempts
    heartbeat_s: float = 5.0


class SessionManager:
    def __init__(self, *, connector: Connector, udid: str, transport: str,
                 emit_state: Callable[[dict], None],
                 attach_input: Callable[[DeviceLink, Callable[[str], None]], Awaitable[dict]],
                 on_lost: Callable[[str], Awaitable[None]],
                 config: Optional[SessionConfig] = None) -> None:
        self.connector = connector
        self.udid = udid
        self.transport = transport
        self.emit_state = emit_state
        self.attach_input = attach_input
        self.on_lost = on_lost
        self.cfg = config or SessionConfig()
        self.state = "starting"
        self.reason: Optional[str] = None
        self.phase: Optional[str] = None
        self.epoch = 0
        self.attempt = 0
        self.link: Optional[DeviceLink] = None
        self.lockdown: Optional[LockdownHandle] = None
        self.capabilities: dict[str, Any] = {}
        self.history: list[dict] = []  # every state event, for tests and diagnostics
        self._entered = time.monotonic()
        self._last_emit = 0.0
        self._closing = False
        self._wake: Optional[asyncio.Event] = None
        self._loss: Optional[asyncio.Future[str]] = None
        self._lockdown_users = 0

    # -- state reporting ----------------------------------------------------------------------------------------
    def _set(self, state: str, *, reason: Optional[str] = None, phase: Optional[str] = None,
             extra: Optional[dict] = None) -> None:
        changed = (state, reason, phase) != (self.state, self.reason, self.phase)
        if changed:
            self._entered = time.monotonic()
        self.state, self.reason, self.phase = state, reason, phase
        self._emit(extra)

    def _emit(self, extra: Optional[dict] = None) -> None:
        data: dict[str, Any] = {"state": self.state, "took_ms": int((time.monotonic() - self._entered) * 1000)}
        if self.reason is not None:
            data["reason"] = self.reason
        if self.phase is not None:
            data["phase"] = self.phase
        if self.epoch:
            data["epoch"] = self.epoch
        if self.state == "reconnecting" or (self.state == "waiting_device" and self.attempt):
            data["attempt"] = self.attempt
        if extra:
            data.update(extra)
        self._last_emit = time.monotonic()
        self.history.append(data)
        self.emit_state(data)

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self.state not in ("ready", "stopped") and time.monotonic() - self._last_emit >= self.cfg.heartbeat_s:
                self._emit()

    def status(self) -> dict:
        data: dict[str, Any] = {"state": self.state, "epoch": self.epoch,
                                "took_ms": int((time.monotonic() - self._entered) * 1000)}
        if self.reason:
            data["reason"] = self.reason
        if self.phase:
            data["phase"] = self.phase
        if self.state == "ready":
            data["capabilities"] = self.capabilities
        return data

    # -- external signals ---------------------------------------------------------------------------------------
    def transport_error(self, exc: BaseException) -> None:
        """Input or another lane saw the transport fail: leave ``ready`` now."""
        if self._loss is not None and not self._loss.done():
            log.info("transport error reported: %s", type(exc).__name__)
            self._loss.set_result("transport.lost")

    def wake(self) -> None:
        """Re-check now (e.g. after ``ddi.mount`` or ``devmode.reveal``)."""
        if self._wake is not None:
            self._wake.set()

    @contextlib.asynccontextmanager
    async def lockdown_use(self):  # type: ignore[no-untyped-def]
        """Borrow the lockdown connection for an op; the poll loop does not replace it meanwhile."""
        if self.lockdown is None:
            raise HelperError("session.not_ready", "no lockdown connection yet")
        self._lockdown_users += 1
        try:
            yield self.lockdown
        finally:
            self._lockdown_users -= 1

    # -- main loop ------------------------------------------------------------------------------------------------
    async def run(self) -> None:
        self._wake = asyncio.Event()
        self._set("starting")
        ticker = asyncio.get_running_loop().create_task(self._ticker())
        try:
            while not self._closing:
                try:
                    await self._establish()
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001 - every failure is classified below
                    cond = self._classify(exc)
                    if self._closing:
                        break
                    if cond.permanent:
                        await self._drop_lockdown()
                        self._set("stopped", reason=cond.code)
                        return
                    if cond.needs_user:
                        self._set("needs_user", reason=cond.needs_user)
                        await self._sleep(self.cfg.poll_s)
                    else:
                        await self._drop_lockdown()
                        await self._retry_wait(cond.code)
                    continue
                self.attempt = 0
                reason = await self._wait_loss()
                if self._closing:
                    break
                await self._lose(reason)
        finally:
            ticker.cancel()
            if self.link is not None:
                link, self.link = self.link, None
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(link.aclose(), self.cfg.close_timeout)
            await self._drop_lockdown()
            if self.state != "stopped":
                self._set("stopped", reason="closed" if self._closing else "ended")

    def _classify(self, exc: BaseException) -> DeviceCondition:
        if isinstance(exc, DeviceCondition):
            return exc
        if isinstance(exc, TimeoutError):
            return DeviceCondition("timeout", "start-up step timed out")
        if isinstance(exc, HelperError):
            return DeviceCondition(exc.code, exc.message)
        mapped = self.connector.map_exception(exc)
        if isinstance(mapped, DeviceCondition):
            return mapped
        return DeviceCondition(mapped.code, mapped.message)

    async def _sleep(self, seconds: float) -> None:
        """Wait at least ``seconds`` (checked on the monotonic clock) unless woken by :meth:`wake`."""
        assert self._wake is not None
        self._wake.clear()
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(remaining):
                    await self._wake.wait()
                return

    async def _retry_wait(self, reason: str) -> None:
        delay = min(self.cfg.backoff_cap_s, self.cfg.backoff_first_s * (2 ** self.attempt))
        self.attempt += 1
        if self.epoch == 0:
            self._set("waiting_device", reason=reason)
        else:
            self._set("reconnecting", reason=reason)
        await self._sleep(delay)

    async def _drop_lockdown(self) -> None:
        if self.lockdown is not None and self._lockdown_users == 0:
            lk, self.lockdown = self.lockdown, None
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(lk.aclose(), self.cfg.close_timeout)

    def _phase(self, phase: str) -> None:
        self._set("preparing", phase=phase)

    async def _establish(self) -> None:
        cfg = self.cfg
        if self.state in ("starting",):
            self._set("waiting_device")
        lk = self.lockdown
        if lk is None:
            async with asyncio.timeout(cfg.lockdown_timeout):
                lk = await self.connector.lockdown(self.udid, self.transport)
            self.lockdown = lk
        self._phase("lockdown")
        if lk.udid != self.udid:  # T-CONN-3: never use a device that answers for another UDID
            raise DeviceCondition("device.identity_mismatch", "device identity differs from the requested UDID",
                                  permanent=True)
        self._phase("developer")
        async with asyncio.timeout(cfg.checks_timeout):
            devmode, mounted = await asyncio.gather(lk.developer_mode(), lk.ddi_mounted())
        if not devmode:
            raise DeviceCondition("devmode.off", "Developer Mode is off", needs_user="devmode_off")
        self._phase("image")
        if not mounted:
            raise DeviceCondition("ddi.required", "developer disk image is not mounted", needs_user="ddi_required")
        self._phase("tunnel")
        async with asyncio.timeout(cfg.tunnel_timeout):
            link = await lk.open_link()
        try:
            if link.udid != self.udid:
                raise DeviceCondition("device.identity_mismatch", "tunnel reached a different device",
                                      permanent=True)
            self._phase("services")
            async with asyncio.timeout(cfg.services_timeout):
                caps = await self.attach_input(link, self._phase)
        except BaseException:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(link.aclose(), cfg.close_timeout)
            raise
        self.link = link
        self.capabilities = caps
        self.epoch += 1
        self._loss = asyncio.get_running_loop().create_future()
        self._set("ready", extra={"capabilities": caps})

    async def _wait_loss(self) -> str:
        assert self.link is not None and self._loss is not None
        closed = asyncio.ensure_future(self.link.wait_closed())
        closing = asyncio.ensure_future(self._wait_closing())
        try:
            done, _ = await asyncio.wait({closed, self._loss, closing}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            closed.cancel()
            closing.cancel()
        if self._loss.done():
            return self._loss.result()
        if closed in done and not closed.cancelled() and closed.exception() is None:
            return closed.result() or "transport.lost"
        return "closed"

    async def _wait_closing(self) -> None:
        while not self._closing:
            assert self._wake is not None
            self._wake.clear()
            await self._wake.wait()

    async def _lose(self, reason: str) -> None:
        link, self.link = self.link, None
        self._set("reconnecting", reason=reason)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.on_lost(reason), self.cfg.close_timeout)
        if link is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(link.aclose(), self.cfg.close_timeout)
        await self._drop_lockdown()

    async def close(self) -> None:
        self._closing = True
        self.wake()
