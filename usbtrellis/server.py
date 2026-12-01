# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""The helper process core: control channel, dispatch, lanes, input and shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import logging
import os
import platform
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from . import HELPER_VERSION, SUPPORTED_PROTOCOLS
from .bulk import MAX_PAYLOAD, DataIn, DataOut
from .device.api import Connector, DeviceLink
from .errors import HelperError, bad_args
from .fsops import FilesState
from .inputpipe import MAX_FINGERS, InputPipeline, InputRejected
from .iothreads import LineReader, OutputWriter
from .lanes import Job, Lane
from .logs import LogStreamer
from .ops import CLOSE_OP, INLINE_OPS, OPS, JobContext, OpSpec
from .session import SessionConfig, SessionManager
from .usb.relay import RelayEntry, UsbAccess, close_all, relay_close, relay_status

log = logging.getLogger(__name__)

MAX_LINE = 1024 * 1024
MAX_DEADLINE_MS = 6 * 3600 * 1000
ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
ID_IN_PREFIX = re.compile(rb'"id"\s*:\s*"([A-Za-z0-9_.\-]{1,64})"')
REJECT_WINDOW_S = 0.25
CAPABILITIES = ["touch", "keys", "text", "buttons", "display", "device_info", "power", "apps", "files", "crash",
                "logs", "location", "wifi", "ddi", "devmode", "devices", "usb"]
UTILITY_CAPABILITIES = ["devices", "usb"]
# lane: (concurrency, queue limit). "files" keeps >= 2 device connections busy in parallel.
# "relay" has no queue: a usb.relay request either starts at once or gets busy.
LANES = {"control": (2, 8), "text": (1, 4), "files": (3, 32), "apps": (2, 8), "logs": (1, 4), "info": (2, 16),
         "usb": (2, 8), "relay": (4, 0), "close": (1, 1)}
SHUTDOWN_HARD_LIMIT_S = 4.5


@dataclass
class HelperConfig:
    hard_exit: bool = True  # force process exit if shutdown overruns (off for in-process tests)
    session: SessionConfig = field(default_factory=SessionConfig)
    files_pool: int = LANES["files"][0]


async def _close_op(ctx: JobContext, args: dict) -> dict:
    await ctx.helper.close_session()
    return {"closed": True}


CLOSE_SPEC = OpSpec(CLOSE_OP, "close", 5_000, _close_op, requires="none", utility=True)


def _quote(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=True)
    except (TypeError, ValueError):
        text = repr(type(value))
    return text[:80]


def _dump(obj: dict) -> bytes:
    try:
        return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    except UnicodeEncodeError:  # lone surrogates in device-supplied text
        return (json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")


class Helper:
    def __init__(self, *, mode: str, udid: Optional[str], transport: Optional[str], stdin_fd: int, stdout_fd: int,
                 data_in_fd: Optional[int], data_out_fd: Optional[int], connector: Connector,
                 config: Optional[HelperConfig] = None, usb: Optional[UsbAccess] = None) -> None:
        assert mode in ("session", "utility")
        self.mode = mode
        self.udid = udid
        self.transport = transport
        self.stdin_fd = stdin_fd
        self.stdout_fd = stdout_fd
        self.data_in_fd = data_in_fd
        self.data_out_fd = data_out_fd
        self.connector = connector
        self.usb = usb or UsbAccess(None)
        self.relays: dict[str, RelayEntry] = {}
        self.cfg = config or HelperConfig()
        self.exit_code = 0
        self.handshaken = False
        self.protocol: Optional[int] = None
        self.options: dict[str, Any] = {"auth_gate": "auto", "hide_keyboard": True, "touch_keepalive_ms": 0}
        self.spool_dir: Optional[str] = None
        self.inflight: dict[str, Job] = {}
        self.session: Optional[SessionManager] = None
        self.data_in: Optional[DataIn] = None
        self.data_out: Optional[DataOut] = None
        self.pipeline = InputPipeline(emit_event=self.emit_event, reject=self.reject_input,
                                      on_transport_error=self._transport_error)
        self.logs = LogStreamer(self.emit_low)
        self.display_subscribed = False
        self._display_task: Optional[asyncio.Task[None]] = None
        self._files: Optional[FilesState] = None
        self._rejects: dict[tuple[str, str], dict[str, Any]] = {}
        self._t0 = time.monotonic()
        self._exit: Optional[asyncio.Event] = None
        self._hello_event: Optional[asyncio.Event] = None
        self._session_task: Optional[asyncio.Task[None]] = None
        self._closing = False
        self.lanes: dict[str, Lane] = {}

    # -- output ---------------------------------------------------------------------------------------------------
    def now_ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def emit_event(self, name: str, data: dict) -> None:
        self.writer.write(_dump({"v": 1, "ev": name, "t": self.now_ms(), "data": data}))

    def emit_low(self, name: str, data: dict) -> bool:
        return self.writer.write(_dump({"v": 1, "ev": name, "t": self.now_ms(), "data": data}), low=True)

    def send_progress(self, rid: str, data: dict) -> None:
        self.writer.write(_dump({"v": 1, "re": rid, "progress": data}))

    def _respond(self, rid: str, result: Optional[dict] = None, error: Optional[HelperError] = None,
                 phase: Optional[str] = None, timing: Optional[dict] = None) -> None:
        msg: dict[str, Any] = {"v": 1, "re": rid}
        if error is None:
            msg["ok"] = True
            msg["result"] = result if result is not None else {}
        else:
            msg["ok"] = False
            msg["error"] = error.to_wire(phase)
        if timing is not None:
            msg["timing"] = timing
        self.writer.write(_dump(msg))

    def _job_done(self, job: Job, result: Optional[dict], error: Optional[HelperError], phase: Optional[str]) -> None:
        if self.inflight.get(job.rid) is job:
            del self.inflight[job.rid]
        self._respond(job.rid, result, error, phase, job.timing())
        if job.spec.name == CLOSE_OP and error is None and self._exit is not None:
            self._exit.set()

    def proto_error(self, reason: str, **details: Any) -> None:
        self.emit_event("proto_error", {"reason": reason, **details})

    def reject_input(self, n: Optional[int], op: str, code: str, message: str) -> None:
        """input_rejected events, rate-limited to one per (op, code) per 250 ms with a count."""
        key = (op, code)
        now = time.monotonic()
        st = self._rejects.get(key)
        if st is not None and now - st["t"] < REJECT_WINDOW_S:
            st["count"] += 1
            st["n"] = n
            if st["handle"] is None:
                delay = REJECT_WINDOW_S - (now - st["t"])
                st["handle"] = asyncio.get_running_loop().call_later(delay, self._flush_reject, key)
            return
        self._rejects[key] = {"t": now, "count": 0, "n": n, "handle": None, "message": message}
        self.emit_event("input_rejected", {"n": n, "op": op, "code": code, "message": message, "count": 1})

    def _flush_reject(self, key: tuple[str, str]) -> None:
        st = self._rejects.get(key)
        if st is None:
            return
        st["handle"] = None
        if st["count"]:
            self.emit_event("input_rejected", {"n": st["n"], "op": key[0], "code": key[1],
                                               "message": st["message"], "count": st["count"]})
            st["count"] = 0
            st["t"] = time.monotonic()

    # -- shared state for handlers -------------------------------------------------------------------------------
    def current_link(self) -> Optional[DeviceLink]:
        s = self.session
        if s is None or s.state != "ready":
            return None
        return s.link

    def files_state(self, link: Any) -> FilesState:
        if self._files is None or self._files.link is not link:
            old, self._files = self._files, FilesState(link, self.cfg.files_pool)
            if old is not None:
                asyncio.get_running_loop().create_task(old.aclose())
        return self._files

    def map_exception(self, exc: BaseException) -> HelperError:
        if isinstance(exc, HelperError):
            return exc
        if isinstance(exc, TimeoutError):
            return HelperError("timeout", "device call timed out")
        if isinstance(exc, InputRejected):
            return HelperError(exc.code, exc.message)
        try:
            return self.connector.map_exception(exc)
        except Exception:  # noqa: BLE001
            return HelperError("internal", f"{type(exc).__name__}")

    # -- run ------------------------------------------------------------------------------------------------------
    def _hello_data(self) -> dict:
        try:
            pmd3 = importlib.metadata.version("pymobiledevice3")
        except importlib.metadata.PackageNotFoundError:
            pmd3 = None
        return {
            "protocols": list(SUPPORTED_PROTOCOLS),
            "helper_version": HELPER_VERSION,
            "pymobiledevice3": pmd3,
            "python": platform.python_version(),
            "mode": self.mode,
            "transport": self.transport,
            "capabilities": CAPABILITIES if self.mode == "session" else UTILITY_CAPABILITIES,
            "limits": {
                "max_line": MAX_LINE,
                "lanes": {k: {"concurrency": c, "queue": q} for k, (c, q) in LANES.items() if k != "close"},
                "frame_header": "<IIQI",
                "frame_payload_max": MAX_PAYLOAD,
                "data_pipes": self.data_in is not None and self.data_out is not None,
                "max_fingers": MAX_FINGERS,
                "max_text_bytes": 64 * 1024,
            },
        }

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        self._exit = asyncio.Event()
        self._hello_event = asyncio.Event()
        self.writer = OutputWriter(self.stdout_fd)
        for name, (conc, qlim) in LANES.items():
            self.lanes[name] = Lane(name, concurrency=conc, queue_limit=qlim, map_exception=self.map_exception,
                                    make_context=lambda job: JobContext(self, job))
        if self.data_out_fd is not None:
            self.data_out = DataOut(self.data_out_fd, loop)
        if self.data_in_fd is not None:
            self.data_in = DataIn(self.data_in_fd, loop, on_error=self._data_error)
        self.emit_event("hello", self._hello_data())  # first stdout line
        LineReader(self.stdin_fd, loop, max_line=MAX_LINE, on_lines=self._on_lines, on_eof=self._on_eof).start()
        if self.mode == "session":
            assert self.udid is not None and self.transport is not None
            self.session = SessionManager(connector=self.connector, udid=self.udid, transport=self.transport,
                                          emit_state=lambda d: self.emit_event("state", d),
                                          attach_input=self._attach_input, on_lost=self._on_lost,
                                          config=self.cfg.session)
            self._session_task = loop.create_task(self.session.run(), name="session")
        await self._exit.wait()
        await self._shutdown()
        return self.exit_code

    def _on_eof(self) -> None:
        log.info("stdin closed")
        if self._exit is not None:
            self._exit.set()

    def _data_error(self, code: str, reason: str) -> None:
        if code == "data.closed":
            log.info("data-in pipe closed")
        else:
            self.proto_error(code, message=reason)

    async def close_session(self) -> None:
        """Release input, stop the device session and the log stream (bounded)."""
        if self._closing:
            return
        self._closing = True
        self.pipeline.release_all()
        await self.pipeline.flush(0.2)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.logs.stop(), 0.5)
        self.display_watch(False)
        if self.session is not None and self._session_task is not None:
            await self.session.close()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(self._session_task), 2.0)
            if not self._session_task.done():
                self._session_task.cancel()
        self.pipeline.detach()
        if self._files is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._files.aclose(), 0.5)

    async def _shutdown(self) -> None:
        if self.cfg.hard_exit:
            def _force() -> None:
                time.sleep(SHUTDOWN_HARD_LIMIT_S)
                os._exit(self.exit_code)

            threading.Thread(target=_force, name="exit-watchdog", daemon=True).start()
        with contextlib.suppress(BaseException):
            await close_all(self, "session_end")
        for job in list(self.inflight.values()):
            self.lanes[job.spec.lane].cancel(job, HelperError("session.ended", "helper is stopping"))
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.close_session(), 2.5)
        # anything still in flight gets its terminal response now
        await asyncio.sleep(0)
        for job in list(self.inflight.values()):
            job.finish(error=HelperError("session.ended", "helper stopped"), phase=job.state)
        await asyncio.to_thread(self.writer.close, 0.5)
        if self.data_out is not None:
            await asyncio.to_thread(self.data_out.close, 0.3)

    # -- session callbacks ----------------------------------------------------------------------------------------
    def _transport_error(self, exc: BaseException) -> None:
        if self.session is not None:
            self.session.transport_error(exc)

    async def _attach_input(self, link: DeviceLink, phase: Any) -> dict:
        assert self._hello_event is not None
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(2.0):
                await self._hello_event.wait()
        hid = await link.open_input(dict(self.options))
        try:
            phase("input")
            await self.pipeline.attach(hid)
        except BaseException:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(hid.aclose(), 1.0)
            raise
        ka = self.options.get("touch_keepalive_ms") or 0
        self.pipeline.keepalive_s = ka / 1000.0 if ka else None
        asyncio.get_running_loop().create_task(self._after_ready(link))
        caps = [c for c in CAPABILITIES if c != "keys" or hid.keyboard_available]
        want_hide = bool(self.options.get("hide_keyboard", True))
        return {
            "usable": caps,
            "auth_gate": hid.auth_gate,
            "settings": {"hide_keyboard": {"requested": want_hide,
                                           "honoured": want_hide == bool(hid.keyboard_available)}},
        }

    async def _after_ready(self, link: DeviceLink) -> None:
        """Optional work after ``ready``, off the start-up path: orientation, log restart."""
        with contextlib.suppress(Exception):
            async with asyncio.timeout(3.0):
                self.pipeline.orientation = await link.info().interface_orientation() or 1
        with contextlib.suppress(Exception):
            await self.logs.on_ready(link)
        if self.display_subscribed:
            self._start_display_task()

    async def _on_lost(self, reason: str) -> None:
        self.pipeline.detach()
        for job in list(self.inflight.values()):
            if job.uses_device and job.state == "running":
                self.lanes[job.spec.lane].cancel(job, HelperError("session.changed", f"device session ended: {reason}"))
        self._stop_display_task()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.logs.on_lost(), 0.5)
        if self._files is not None:
            files, self._files = self._files, None
            asyncio.get_running_loop().create_task(files.aclose())

    # -- display events -------------------------------------------------------------------------------------------
    def display_watch(self, on: bool) -> None:
        self.display_subscribed = on
        if on:
            self._start_display_task()
        else:
            self._stop_display_task()

    def _start_display_task(self) -> None:
        if self._display_task is None or self._display_task.done():
            link = self.current_link()
            if link is not None:
                self._display_task = asyncio.get_running_loop().create_task(self._watch_display(link))

    def _stop_display_task(self) -> None:
        if self._display_task is not None:
            self._display_task.cancel()
            self._display_task = None

    async def _watch_display(self, link: DeviceLink) -> None:
        info = link.info()
        state: dict[str, Any] = {"active": None, "orientation": None}

        def changed(key: str, value: Any) -> None:
            if state[key] != value:
                first = state[key] is None
                state[key] = value
                if not first:
                    self.emit_event("display", {"active": state["active"], "interface_orientation": state["orientation"],
                                                "t": self.now_ms()})

        async def updates() -> None:
            with contextlib.suppress(Exception):
                async for snap in info.display_updates():
                    active = snap.get("active")
                    if state["active"] is not None and active != state["active"]:
                        unique = next((d.get("unique_id") for d in snap.get("displays", []) if d.get("id") == active), None)
                        self.pipeline.retarget(unique)
                    changed("active", active)

        async def orientation() -> None:
            while True:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(2.0):
                        o = await info.interface_orientation()
                    self.pipeline.orientation = o or 1
                    changed("orientation", o)
                await asyncio.sleep(0.2)  # at most 5 Hz

        await asyncio.gather(updates(), orientation())

    # -- input path ----------------------------------------------------------------------------------------------
    def _on_lines(self, batch: list[tuple[str, bytes, int]]) -> None:
        for kind, data, t_read in batch:
            try:
                if kind == "oversize":
                    m = ID_IN_PREFIX.search(data)
                    if m is not None:
                        self._respond(m.group(1).decode(), error=HelperError("proto.too_large", "line exceeds 1 MiB"))
                    else:
                        self.proto_error("too_large")
                else:
                    self._handle_line(data, t_read)
            except Exception as exc:  # noqa: BLE001 - the reader path must survive anything
                log.exception("dispatch failure")
                self.proto_error("internal", message=type(exc).__name__)

    def _handle_line(self, data: bytes, t_read: int) -> None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.proto_error("invalid_utf8")
            return
        try:
            msg = json.loads(text)
        except (ValueError, RecursionError):
            self.proto_error("invalid_json")
            return
        if not isinstance(msg, dict):
            self.proto_error("not_object")
            return
        op = msg.get("op")
        if isinstance(op, str) and op.startswith("input."):
            self._handle_input(msg, op, t_read)
            return
        rid = msg.get("id")
        if not isinstance(rid, str) or not ID_RE.match(rid):
            self.proto_error("bad_id", id=_quote(rid), op=_quote(op))
            return
        if rid in self.inflight:
            self._respond(rid, error=HelperError("proto.duplicate_id", "id is already in flight"))
            return
        try:
            self._dispatch(rid, op, msg)
        except HelperError as exc:
            self._respond(rid, error=exc)

    def _dispatch(self, rid: str, op: Any, msg: dict) -> None:
        if msg.get("v") != 1:
            raise HelperError("proto.version_unsupported", "message version must be 1")
        if not isinstance(op, str):
            raise bad_args("op must be a string")
        args = msg.get("args", {})
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise bad_args("args must be an object")
        known = op in OPS or op in INLINE_OPS or op == CLOSE_OP
        if not known:
            raise HelperError("proto.unknown_op", "unknown op", details={"op": op[:64]})
        if not self.handshaken and op != "session.hello":
            raise HelperError("proto.handshake_required", "send session.hello first")
        epoch = msg.get("epoch")
        if epoch is not None:
            if not isinstance(epoch, int) or isinstance(epoch, bool):
                raise bad_args("epoch must be an integer")
            if self.session is not None and epoch != self.session.epoch:
                raise HelperError("session.stale_epoch", "epoch is not current",
                                  details={"current": self.session.epoch})
        deadline_ms = msg.get("deadline_ms")
        if deadline_ms is not None and (not isinstance(deadline_ms, int) or isinstance(deadline_ms, bool)
                                        or not 1 <= deadline_ms <= MAX_DEADLINE_MS):
            raise bad_args(f"deadline_ms must be an integer 1..{MAX_DEADLINE_MS}")
        cap_ms = msg.get("cap_ms")
        if cap_ms is not None and (not isinstance(cap_ms, int) or isinstance(cap_ms, bool)
                                   or not 1 <= cap_ms <= MAX_DEADLINE_MS):
            raise bad_args(f"cap_ms must be an integer 1..{MAX_DEADLINE_MS}")
        if op in INLINE_OPS:
            self._respond(rid, self._inline(op, args))
            return
        spec = CLOSE_SPEC if op == CLOSE_OP else OPS[op]
        if self.mode == "utility" and not spec.utility:
            raise HelperError("unsupported", "not available in utility mode")
        if spec.requires == "ready" and self.current_link() is None:
            raise HelperError("session.not_ready", "device session is not ready",
                              details={"state": self.session.state if self.session else None})
        if spec.requires == "lockdown" and (self.session is None or self.session.lockdown is None):
            raise HelperError("session.not_ready", "no device connection yet")
        job = Job(rid, spec, args, deadline_s=(deadline_ms or spec.deadline_ms) / 1000.0,
                  cap_s=cap_ms / 1000.0 if cap_ms else None, respond=self._job_done)
        self.inflight[rid] = job
        if not self.lanes[spec.lane].submit(job):
            del self.inflight[rid]
            self._respond(rid, error=HelperError("busy", f"{spec.lane} lane is full"))

    def _inline(self, op: str, args: dict) -> dict:
        if op == "ping":
            return {"t": self.now_ms()}
        if op == "cancel":
            target = args.get("target")
            if not isinstance(target, str):
                raise bad_args("target must be a request id")
            job = self.inflight.get(target)
            if job is None:
                return {"found": False}
            self.lanes[job.spec.lane].cancel(job, HelperError("cancelled", "cancelled by the host"))
            return {"found": True}
        if op == "usb.relay.close":
            return relay_close(self, args)
        if op == "session.status":
            status: dict[str, Any] = {"mode": self.mode, "inflight": len(self.inflight),
                                      "input": self.pipeline.counters(),
                                      "lanes": {k: {"running": len(v.running), "queued": len(v.queue)}
                                                for k, v in self.lanes.items()},
                                      "log_dropped": self.logs.dropped + self.writer.dropped_low,
                                      "usb": relay_status(self)}
            if self.session is not None:
                status["session"] = self.session.status()
            return status
        # session.hello
        version = args.get("version")
        if version not in SUPPORTED_PROTOCOLS:
            self.exit_code = 3
            if self._exit is not None:
                asyncio.get_running_loop().call_soon(self._exit.set)
            raise HelperError("proto.version_unsupported", "protocol version not supported",
                              details={"supported": list(SUPPORTED_PROTOCOLS)})
        options = args.get("options") or {}
        if not isinstance(options, dict):
            raise bad_args("options must be an object")
        self._apply_options(options)
        self.handshaken = True
        self.protocol = version
        assert self._hello_event is not None
        self._hello_event.set()
        result: dict[str, Any] = {"version": version, "mode": self.mode}
        if self.session is not None:
            result["session"] = self.session.status()
        return result

    def _apply_options(self, options: dict) -> None:
        spool = options.get("spool_dir")
        if spool is not None:
            if not isinstance(spool, str) or not os.path.isabs(spool) or not os.path.isdir(spool):
                raise bad_args("spool_dir must be an existing absolute directory")
            self.spool_dir = spool
        gate = options.get("auth_gate")
        if gate is not None:
            if gate not in ("auto", "always", "never"):
                raise bad_args("auth_gate must be auto, always or never")
            self.options["auth_gate"] = gate
        hide = options.get("hide_keyboard")
        if hide is not None:
            if not isinstance(hide, bool):
                raise bad_args("hide_keyboard must be a boolean")
            self.options["hide_keyboard"] = hide
        ka = options.get("touch_keepalive_ms")
        if ka is not None:
            if not isinstance(ka, int) or isinstance(ka, bool) or not 0 <= ka <= 10_000:
                raise bad_args("touch_keepalive_ms must be 0..10000")
            self.options["touch_keepalive_ms"] = ka

    def _handle_input(self, msg: dict, op: str, t_read: int) -> None:
        n = msg.get("n")
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            self.reject_input(None, op, "proto.bad_args", "n must be a non-negative integer")
            return
        if msg.get("v") != 1:
            self.reject_input(n, op, "proto.version_unsupported", "message version must be 1")
            return
        if not self.handshaken:
            self.reject_input(n, op, "proto.handshake_required", "send session.hello first")
            return
        if self.mode != "session":
            self.reject_input(n, op, "unsupported", "no device in utility mode")
            return
        args = msg.get("args", {})
        if not isinstance(args, dict):
            self.reject_input(n, op, "proto.bad_args", "args must be an object")
            return
        if op == "input.release_all":
            self.pipeline.release_all()
            return
        handler = {"input.touch": self.pipeline.touch, "input.keys": self.pipeline.keys,
                   "input.button": self.pipeline.button}.get(op)
        if handler is None:
            self.reject_input(n, op[:32], "proto.unknown_op", "unknown input op")
            return
        assert self.session is not None
        if self.session.state != "ready" or not self.pipeline.ready:
            self.reject_input(n, op, "session.not_ready", "device session is not ready")
            return
        if msg.get("epoch") != self.session.epoch:
            self.reject_input(n, op, "session.stale_epoch", "epoch is not current")
            return
        try:
            handler(args, n, t_read)
        except InputRejected as exc:
            self.reject_input(n, op, exc.code, exc.message)
