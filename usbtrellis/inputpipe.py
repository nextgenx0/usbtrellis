# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Input lane: touch, keys and hardware buttons.

Input messages are applied on the event loop as soon as the reader hands them over and turned into an ordered
queue of transport reports, drained by one pump task:

* A touch report carries every finger that is down (public: ``build_multitouch_report`` docstring). Reports that
  only move fingers are coalesced: a newer move-only report replaces the newest pending move-only report as long
  as no down/up/cancel report was queued after it, so each finger has at most one pending position.
* Down/up/cancel reports, key reports and button actions are never dropped and keep their relative order.
* Buttons run on ONE timeline shared by all buttons, in request order, in a
  separate task so their timing never holds up touch or key reports. Each step waits for a deadline computed from
  the moment the previous button report was actually handed to the transport (not from when it was planned), then
  queues its report and waits until that report has been handed over before the next step is planned. So a report
  that goes out late only makes everything after it later: minimum holds and gaps cannot shrink, and the next
  button cannot go down before the previous one's release was sent. Waits are checked against
  ``time.perf_counter`` (high resolution everywhere; loop timers can fire early or late, and time.monotonic ticks
  in 15.6 ms steps on Windows before Python 3.13). Two buttons are never down at the same time: while a button is
  held by an explicit ``down``, an action for another button is rejected with ``busy``.

Counters (PROTOCOL.md "Input counters"): every input message that passes validation is counted as ``accepted`` for
its kind; it becomes ``applied`` once every transport report carrying it was handed over (a coalesced move is applied
by the newer report that replaced it; a button action once its final release was handed over), or ``failed`` when
the reports were dropped (transport lost, epoch change, ``input.release_all`` cancelling queued button actions).
Drops of accepted input are reported with one ``input_failed`` event per kind and cause.
"""

from __future__ import annotations

import asyncio
import collections
import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .clock import sleep_until_on
from .device.api import BUTTON_DOWN, BUTTON_UP, Contact, HidTransport

MAX_FINGERS = 5  # public: TOUCHSCREEN_CONTACT_COUNT_MAXIMUM
HID_MAX = 65535  # public CLI docs: X/Y are 0..65535 normalised across the display
MAX_KEYS = 32
MAX_USAGE = 239  # public build_keyboard_report bitmap covers usages 0..239
KEY_LEFT_SHIFT = 0xE1
KEY_LEFT_GUI = 0xE3
KEY_V = 0x19

# name: (usage page, usage, minimum hold ms). Consumer page values from the USB HID Usage Tables.
# Minimum holds are starting values; all are "verify on device".
BUTTONS: dict[str, tuple[int, int, int]] = {
    "home": (0x0C, 0x40, 60),
    "power": (0x0C, 0x30, 500),
    "lock": (0x0C, 0x30, 500),
    "volume_up": (0x0C, 0xE9, 50),
    "volume_down": (0x0C, 0xEA, 50),
    "siri": (0x0C, 0xCF, 1000),  # Consumer "Voice Command"; verify on device
}
DEFAULT_MIN_HOLD_MS = 50
MAX_HOLD_MS = 10_000
HOME_SEPARATE_GAP_MS = 450  # spacing so two separate Home presses are not merged into a double press (verify)
DOUBLE_GAP_MS = 80  # gap between the two presses of a "double" (verify on device)
BUTTON_GAP_MS = 80  # minimum gap between one button's final release and the next action's first down

INPUT_KINDS = ("touch", "keys", "button", "text")
REPORT_KINDS = ("touch", "keys", "button")

STALL_REPORT_S = 0.5  # a send that takes longer is reported as input backlog
STALL_FATAL_S = 10.0  # a send that takes longer is treated as transport loss
BACKLOG_LIMIT_S = 0.25


class InputRejected(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class LatencyStats:
    """Ring buffer of the last N latencies (ms) from line read to hand-over to the transport."""

    def __init__(self, size: int = 20000) -> None:
        self.values: collections.deque[float] = collections.deque(maxlen=size)

    def add(self, ms: float) -> None:
        self.values.append(ms)

    def percentile(self, p: float) -> Optional[float]:
        if not self.values:
            return None
        data = sorted(self.values)
        k = min(len(data) - 1, max(0, math.ceil(p / 100.0 * len(data)) - 1))
        return data[k]

    def summary(self) -> dict[str, Any]:
        return {"count": len(self.values), "p50": self.percentile(50), "p95": self.percentile(95),
                "p99": self.percentile(99)}


@dataclass
class Finger:
    slot: int
    x: float  # panel space 0..1
    y: float
    orientation: int


class Entry:
    __slots__ = ("kind", "payload", "t_read", "move_only", "fut", "ops", "n")

    def __init__(self, kind: str, payload: Any, t_read: Optional[int] = None, move_only: bool = False,
                 fut: Optional[asyncio.Future] = None) -> None:
        self.kind = kind
        self.payload = payload
        self.t_read = t_read
        self.move_only = move_only
        self.fut = fut
        self.ops = 0  # accepted touch/keys messages that this report applies
        self.n: Optional[int] = None  # SEQ of the newest of them


@dataclass
class ButtonAction:
    page: int
    usage: int
    action: str  # press, double, down, up
    hold: float  # seconds, already raised to the button's minimum
    min_hold: float
    first: Optional[asyncio.Future] = None  # first report already queued by button() (no wait was needed)
    n: Optional[int] = None


def ui_to_panel(x: float, y: float, orientation: int) -> tuple[float, float]:
    """Map interface-orientation coordinates to the panel's native portrait space.

    Orientation values are the public SpringBoard ``InterfaceOrientation`` enum (1 portrait, 2 upside down,
    3 landscape, 4 landscape home-to-left). The landscape directions are derived from the enum names and MUST be
    verified on a device (DEVICE_TEST_CHECKLIST T-TOUCH-1).
    """
    if orientation == 2:
        return 1.0 - x, 1.0 - y
    if orientation == 3:
        return 1.0 - y, x
    if orientation == 4:
        return y, 1.0 - x
    return x, y


def _is_unit(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0.0 <= v <= 1.0


def _to_hid(v: float) -> int:
    return int(round(v * HID_MAX))


class InputPipeline:
    def __init__(self, *, emit_event: Callable[[str, dict], None],
                 reject: Callable[[Optional[int], str, str, str], None],
                 on_transport_error: Callable[[BaseException], None]) -> None:
        self.emit_event = emit_event
        self.reject = reject
        self.on_transport_error = on_transport_error
        self.hid: Optional[HidTransport] = None
        self.pending: collections.deque[Entry] = collections.deque()
        self.fingers: dict[int, Finger] = {}
        self.last_move_entry: Optional[Entry] = None
        self.keys_queued: tuple[int, ...] = ()
        self.buttons_down: set[tuple[int, int]] = set()  # as delivered to the transport
        self._button_actions: collections.deque[ButtonAction] = collections.deque()
        self._button_task: Optional[asyncio.Task[None]] = None
        self._button_wake: Optional[asyncio.Event] = None
        self._button_idle = False  # the timeline task is waiting for work and has nothing in flight
        self._held_after_queue: Optional[tuple[int, int]] = None  # held by "down" once the queued actions ran
        # last button report handed to the transport (any path, release_all included): (button, state, perf_counter)
        self._last_button: Optional[tuple[tuple[int, int], int, float]] = None
        self._wake: Optional[asyncio.Event] = None
        self._pump_task: Optional[asyncio.Task[None]] = None
        self._monitor_task: Optional[asyncio.Task[None]] = None
        self._send_started: Optional[float] = None
        self._last_backlog_event = 0.0
        self._last_touch_sent = 0.0
        self.orientation = 1
        self.keepalive_s: Optional[float] = None
        self.stats = LatencyStats()
        self.handled = 0  # number of reports handed to the transport
        self.coalesced = 0
        self.ops: dict[str, dict[str, int]] = {k: {"accepted": 0, "applied": 0, "failed": 0} for k in INPUT_KINDS}
        self.reports: dict[str, int] = {k: 0 for k in REPORT_KINDS}

    # -- counters -------------------------------------------------------------------------------------------------
    def note(self, kind: str, what: str, count: int = 1) -> None:
        self.ops[kind][what] += count

    def counters(self) -> dict[str, Any]:
        """session.status "input": latency summary (unchanged) plus operation and report counters."""
        out = self.stats.summary()
        out["ops"] = {k: dict(v) for k, v in self.ops.items()}
        out["reports"] = dict(self.reports)
        return out

    def _failed(self, drops: dict[str, list[Optional[int]]], code: str, message: str) -> None:
        """Count dropped accepted input and report it: one input_failed event per kind."""
        for kind, ns in drops.items():
            if not ns:
                continue
            self.ops[kind]["failed"] += len(ns)
            last_n = next((n for n in reversed(ns) if n is not None), None)
            self.emit_event("input_failed", {"op": "input." + kind, "code": code, "message": message,
                                             "count": len(ns), "n": last_n})

    def _drop_pending_ops(self, entries: Any) -> dict[str, list[Optional[int]]]:
        drops: dict[str, list[Optional[int]]] = {}
        for e in entries:
            if e.ops:
                drops.setdefault(e.kind, []).extend([e.n] * e.ops)
        return drops

    # -- lifecycle ----------------------------------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self.hid is not None

    async def attach(self, hid: HidTransport, *, timeout: float = 2.0) -> None:
        """Prove the transport accepts input with all-released reports, then start the pump."""
        self.detach()
        async with asyncio.timeout(timeout):
            await hid.send_touch([])
            if hid.keyboard_available:
                await hid.send_keys([])
            for page, usage in sorted(self.buttons_down):  # release buttons held in the previous epoch
                await hid.send_button(page, usage, BUTTON_UP)
        self.buttons_down.clear()
        self.hid = hid
        self._wake = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._pump_task = loop.create_task(self._pump(), name="input-pump")
        self._monitor_task = loop.create_task(self._monitor(), name="input-monitor")
        self._start_button_task()

    def detach(self) -> None:
        """Forget the transport (epoch change). Pending reports are dropped; held buttons are remembered."""
        for task in (self._pump_task, self._monitor_task):
            if task is not None:
                task.cancel()
        self._pump_task = self._monitor_task = None
        self._stop_button_task("session.changed", "input transport changed before the input was applied")
        self._failed(self._drop_pending_ops(self.pending), "session.changed",
                     "input transport changed before the input was applied")
        for e in self.pending:
            if e.fut is not None and not e.fut.done():
                e.fut.set_exception(InputRejected("session.changed", "input transport changed"))
        self.pending.clear()
        self.fingers.clear()
        self.last_move_entry = None
        self.keys_queued = ()
        self.hid = None
        self._send_started = None

    # -- queue ------------------------------------------------------------------------------------------------
    def _append(self, entry: Entry) -> None:
        self.pending.append(entry)
        if self._wake is not None:
            self._wake.set()

    def _snapshot(self, lifted: Optional[list[tuple[Finger, float, float]]] = None) -> tuple[Contact, ...]:
        contacts = [Contact(f.slot, _to_hid(f.x), _to_hid(f.y), True) for f in self.fingers.values()]
        for f, x, y in lifted or []:
            contacts.append(Contact(f.slot, _to_hid(x), _to_hid(y), False))
        contacts.sort(key=lambda c: c.identity)
        return tuple(contacts)

    def _queue_touch(self, t_read: Optional[int], *, move_only: bool,
                     lifted: Optional[list[tuple[Finger, float, float]]] = None) -> Entry:
        snap = self._snapshot(lifted)
        if move_only and self.last_move_entry is not None:
            self.last_move_entry.payload = snap
            self.last_move_entry.t_read = t_read
            self.coalesced += 1
            return self.last_move_entry
        entry = Entry("touch", snap, t_read, move_only)
        self._append(entry)
        self.last_move_entry = entry if move_only else None
        return entry

    # -- touch --------------------------------------------------------------------------------------------------
    def touch(self, args: dict, n: Optional[int], t_read: Optional[int]) -> None:
        contacts = args.get("contacts")
        space = args.get("space", "panel")
        if space not in ("panel", "ui"):
            raise InputRejected("proto.bad_args", "space must be 'panel' or 'ui'")
        if not isinstance(contacts, list) or not 1 <= len(contacts) <= MAX_FINGERS:
            raise InputRejected("proto.bad_args", "contacts must be a list of 1-5 items")
        parsed: list[tuple[int, str, float, float]] = []
        seen: set[int] = set()
        for c in contacts:
            if not isinstance(c, dict):
                raise InputRejected("proto.bad_args", "contact must be an object")
            finger, phase, x, y = c.get("finger"), c.get("phase"), c.get("x"), c.get("y")
            if not isinstance(finger, int) or isinstance(finger, bool) or not 0 <= finger < 2**31:
                raise InputRejected("proto.bad_args", "finger must be an integer >= 0")
            if phase not in ("down", "move", "up", "cancel"):
                raise InputRejected("proto.bad_args", "phase must be down, move, up or cancel")
            if not _is_unit(x) or not _is_unit(y):
                raise InputRejected("proto.bad_args", "x and y must be numbers in [0, 1]")
            if finger in seen:
                raise InputRejected("proto.bad_args", "a finger may appear once per message")
            seen.add(finger)
            parsed.append((finger, phase, float(x), float(y)))
        if self.hid is None:
            raise InputRejected("session.not_ready", "input transport not ready")

        def to_panel(finger_state: Optional[Finger], x: float, y: float) -> tuple[float, float]:
            if space != "ui":
                return x, y
            orient = finger_state.orientation if finger_state is not None else self.orientation
            return ui_to_panel(x, y, orient)

        # 1) lifts first, so a slot freed here is visibly released before it is reused
        lifted: list[tuple[Finger, float, float]] = []
        carrier: Optional[Entry] = None  # the last report this message queued: it is applied when that one is
        for finger, phase, x, y in parsed:
            if phase in ("up", "cancel"):
                state = self.fingers.get(finger)
                if state is None:
                    self.reject(n, "input.touch", "proto.bad_args", f"{phase} for a finger that is not down")
                    continue
                px, py = to_panel(state, x, y)
                del self.fingers[finger]
                lifted.append((state, px, py))
        if lifted:
            carrier = self._queue_touch(t_read, move_only=False, lifted=lifted)
        # 2) downs and moves
        changed = False
        new_down = False
        for finger, phase, x, y in parsed:
            if phase in ("up", "cancel"):
                continue
            state = self.fingers.get(finger)
            if state is None:
                if phase == "move":
                    self.reject(n, "input.touch", "proto.bad_args", "move for a finger that is not down")
                    continue
                used = {f.slot for f in self.fingers.values()}
                free = [s for s in range(MAX_FINGERS) if s not in used]
                if not free:
                    self.reject(n, "input.touch", "proto.bad_args", "more than 5 fingers down")
                    continue
                px, py = to_panel(None, x, y)
                self.fingers[finger] = Finger(free[0], px, py, self.orientation)
                new_down = True
            else:  # move, or a repeated down (treated as a move)
                state.x, state.y = to_panel(state, x, y)
            changed = True
        if changed:
            carrier = self._queue_touch(t_read, move_only=not new_down)
        if carrier is not None:
            self.ops["touch"]["accepted"] += 1
            carrier.ops += 1
            carrier.n = n

    # -- keys -----------------------------------------------------------------------------------------------------
    def keys(self, args: dict, n: Optional[int], t_read: Optional[int], *, count: bool = True) -> None:
        """input.keys; ``count=False`` for the helper's own releases (not host input, not counted)."""
        down = args.get("down")
        if not isinstance(down, list) or len(down) > MAX_KEYS:
            raise InputRejected("proto.bad_args", f"down must be a list of at most {MAX_KEYS} usages")
        for u in down:
            if not isinstance(u, int) or isinstance(u, bool) or not 0 < u <= MAX_USAGE:
                raise InputRejected("proto.bad_args", f"key usages must be integers 1..{MAX_USAGE}")
        if self.hid is None:
            raise InputRejected("session.not_ready", "input transport not ready")
        if not self.hid.keyboard_available:
            raise InputRejected("unsupported", "virtual keyboard is not available")
        usages = tuple(sorted(set(down)))
        if count:
            self.ops["keys"]["accepted"] += 1
        if usages == self.keys_queued:
            if count:
                self.ops["keys"]["applied"] += 1  # already the state queued for the device: nothing to send
            return
        self.keys_queued = usages
        entry = Entry("keys", usages, t_read)
        entry.ops = int(count)
        entry.n = n
        self._append(entry)

    async def send_keys_and_wait(self, usages: tuple[int, ...]) -> None:
        """Used by text entry: queue a key report in order with the rest and wait until it was delivered."""
        if self.hid is None or not self.hid.keyboard_available:
            raise InputRejected("unsupported", "virtual keyboard is not available")
        fut = asyncio.get_running_loop().create_future()
        self.keys_queued = usages
        self._append(Entry("keys", usages, None, fut=fut))
        await fut

    # -- buttons ----------------------------------------------------------------------------------------------
    @staticmethod
    def parse_button(spec: Any) -> tuple[int, int, int]:
        if isinstance(spec, str):
            if spec not in BUTTONS:
                raise InputRejected("proto.bad_args", "unknown button name")
            return BUTTONS[spec]
        if isinstance(spec, dict):
            page, usage = spec.get("page"), spec.get("usage")
            ok = all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 0xFFFF for v in (page, usage))
            if not ok:
                raise InputRejected("proto.bad_args", "page and usage must be integers 0..65535")
            for p, u, hold in BUTTONS.values():
                if (p, u) == (page, usage):
                    return p, u, hold
            return page, usage, DEFAULT_MIN_HOLD_MS
        raise InputRejected("proto.bad_args", "button must be a name or {page, usage}")

    def button(self, args: dict, n: Optional[int], t_read: Optional[int]) -> None:
        page, usage, min_hold = self.parse_button(args.get("button"))
        action = args.get("action")
        if action not in ("press", "down", "up", "double"):
            raise InputRejected("proto.bad_args", "action must be press, down, up or double")
        hold_ms = args.get("hold_ms", min_hold)
        if not isinstance(hold_ms, int) or isinstance(hold_ms, bool) or not 0 <= hold_ms <= MAX_HOLD_MS:
            raise InputRejected("proto.bad_args", f"hold_ms must be an integer 0..{MAX_HOLD_MS}")
        if self.hid is None:
            raise InputRejected("session.not_ready", "input transport not ready")
        held = self._held_after_queue
        if held is not None and (held != (page, usage) or action in ("press", "double")):
            # never two buttons down at once; the held button must be released ("up") first
            raise InputRejected("busy", "another button action needs the button held by 'down' to be released")
        self.ops["button"]["accepted"] += 1
        if action == "down":
            if held == (page, usage):
                self.ops["button"]["applied"] += 1  # already held: nothing to do
                return
            self._held_after_queue = (page, usage)
        elif action == "up":
            self._held_after_queue = None
        a = ButtonAction(page, usage, action, max(hold_ms, min_hold) / 1000.0, min_hold / 1000.0, n=n)
        if (self._button_idle and not self._button_actions
                and not any(e.kind == "button" for e in self.pending)
                and time.perf_counter() >= self._first_deadline(a)):
            # Nothing to wait for: queue the first report now, so it keeps its place relative to touch and key
            # reports read after it. The timeline task continues the action from there.
            a.first = asyncio.get_running_loop().create_future()
            self._append(Entry("button", (page, usage, self._first_state(a)), fut=a.first))
        self._button_actions.append(a)
        self._button_idle = False
        assert self._button_wake is not None
        self._button_wake.set()

    @staticmethod
    def _first_state(a: ButtonAction) -> int:
        return BUTTON_UP if a.action == "up" else BUTTON_DOWN

    def _first_deadline(self, a: ButtonAction) -> float:
        """perf_counter time before which the action's first report must not be handed over."""
        button = (a.page, a.usage)
        if self._last_button is None:
            return 0.0
        if a.action == "up":  # minimum hold since this button went down, if it is down
            return self._last_button[2] + a.min_hold if self._last_button[:2] == (button, BUTTON_DOWN) else 0.0
        return self._last_button[2] + self._gap_before(button, a.action)

    def _start_button_task(self) -> None:
        self._button_wake = asyncio.Event()
        self._button_task = asyncio.get_running_loop().create_task(self._button_timeline(), name="button-timeline")

    def _stop_button_task(self, code: str, message: str) -> None:
        if self._button_task is not None:
            self._button_task.cancel()
        self._button_task = None
        # actions not finished (a started one included) are not applied
        self._failed({"button": [a.n for a in self._button_actions]}, code, message)
        self._button_actions.clear()
        self._held_after_queue = None
        self._button_idle = False

    def _gap_before(self, button: tuple[int, int], action: str) -> float:
        """Minimum seconds between the previous button report (an UP) and this action's first DOWN."""
        if self._last_button is None:
            return 0.0
        last_button, _state, _t = self._last_button
        if last_button == button and button == BUTTONS["home"][:2] and action in ("press", "double"):
            return HOME_SEPARATE_GAP_MS / 1000.0  # so iOS does not merge separate presses into a double press
        return BUTTON_GAP_MS / 1000.0

    async def _button_report(self, button: tuple[int, int], state: int, not_before: float,
                             queued: Optional[asyncio.Future] = None) -> None:
        """Wait until ``not_before`` (perf_counter), queue the report, return once it was handed over."""
        fut = queued
        if fut is None:
            await sleep_until_on(time.perf_counter, not_before)
            fut = asyncio.get_running_loop().create_future()
            self._append(Entry("button", (button[0], button[1], state), fut=fut))
        await fut  # handed over: _deliver has recorded it in _last_button

    async def _button_timeline(self) -> None:
        try:
            await self._run_button_timeline()
        except InputRejected:  # transport failed under a queued report; the session reconnects and restarts us
            return

    async def _run_button_timeline(self) -> None:
        assert self._button_wake is not None
        while True:
            while not self._button_actions:
                self._button_idle = True
                self._button_wake.clear()
                await self._button_wake.wait()
            a = self._button_actions[0]
            button = (a.page, a.usage)
            await self._button_report(button, self._first_state(a), self._first_deadline(a), a.first)
            if a.action in ("press", "double"):
                await self._button_report(button, BUTTON_UP, self._sent_at() + a.hold)
            if a.action == "double":
                await self._button_report(button, BUTTON_DOWN, self._sent_at() + DOUBLE_GAP_MS / 1000.0)
                await self._button_report(button, BUTTON_UP, self._sent_at() + a.hold)
            self._button_actions.popleft()  # removed only once applied, so a drop mid-action counts as failed
            self.ops["button"]["applied"] += 1

    def _sent_at(self) -> float:
        assert self._last_button is not None
        return self._last_button[2]

    # -- release / flush ------------------------------------------------------------------------------------------
    def release_all(self) -> None:
        """Lift every finger, release every key and button (input.release_all, focus loss, shutdown)."""
        if self.hid is None:
            return
        # pending button actions are dropped; what is down is released below
        self._stop_button_task("input.released", "input.release_all cancelled a queued button action")
        self._start_button_task()
        if self.fingers:
            lifted = [(f, f.x, f.y) for f in self.fingers.values()]
            self.fingers.clear()
            self._queue_touch(None, move_only=False, lifted=lifted)
        if self.keys_queued:
            self.keys_queued = ()
            self._append(Entry("keys", ()))
        queued_downs = {(e.payload[0], e.payload[1]) for e in self.pending
                        if e.kind == "button" and e.payload[2] == BUTTON_DOWN}
        for page, usage in sorted(self.buttons_down | queued_downs):
            self._append(Entry("button", (page, usage, BUTTON_UP)))

    async def flush(self, timeout: float) -> bool:
        """Wait until everything queued so far was handed to the transport."""
        if self.hid is None:
            return True
        fut = asyncio.get_running_loop().create_future()
        self._append(Entry("marker", None, fut=fut))
        try:
            async with asyncio.timeout(timeout):
                await fut
            return True
        except (TimeoutError, InputRejected):
            return False

    def retarget(self, display_unique_id: Optional[str]) -> None:
        """Switch to another panel's touchscreen: lift fingers on the old panel first."""
        if self.fingers:
            lifted = [(f, f.x, f.y) for f in self.fingers.values()]
            self.fingers.clear()
            self._queue_touch(None, move_only=False, lifted=lifted)
        self.last_move_entry = None
        self._append(Entry("retarget", display_unique_id))

    def backlog_seconds(self) -> float:
        now_ns = time.perf_counter_ns()
        oldest = None
        for e in self.pending:
            if e.t_read is not None:
                oldest = e.t_read
                break
        lag = 0.0 if oldest is None else (now_ns - oldest) / 1e9
        if self._send_started is not None:
            lag = max(lag, time.monotonic() - self._send_started)
        return lag

    # -- pump -------------------------------------------------------------------------------------------------
    async def _deliver(self, hid: HidTransport, e: Entry) -> None:
        if e.kind == "touch":
            await hid.send_touch(e.payload)
            self._last_touch_sent = time.monotonic()
        elif e.kind == "keys":
            await hid.send_keys(e.payload)
        elif e.kind == "button":
            page, usage, state = e.payload
            await hid.send_button(page, usage, state)
            # stamped when the send has completed, so every gap measured from it is a true lower bound
            self._last_button = ((page, usage), state, time.perf_counter())
            if state == BUTTON_DOWN:
                self.buttons_down.add((page, usage))
            else:
                self.buttons_down.discard((page, usage))
        elif e.kind == "retarget":
            await hid.retarget_touch(e.payload)

    async def _pump(self) -> None:
        assert self._wake is not None
        hid = self.hid
        assert hid is not None
        while True:
            while not self.pending:
                self._wake.clear()
                await self._wake.wait()
            e = self.pending.popleft()
            if e is self.last_move_entry:
                self.last_move_entry = None
            if e.kind != "marker":
                if e.t_read is not None:
                    self.stats.add((time.perf_counter_ns() - e.t_read) / 1e6)
                self._send_started = time.monotonic()
                try:
                    async with asyncio.timeout(STALL_FATAL_S):
                        await self._deliver(hid, e)
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # transport failure: the session manager reconnects
                    self._send_started = None
                    self._failed(self._drop_pending_ops([e]), "transport.lost", "input transport failed")
                    if e.fut is not None and not e.fut.done():
                        e.fut.set_exception(InputRejected("transport.lost", "input transport failed"))
                    self.on_transport_error(exc)
                    return
                self._send_started = None
                self.handled += 1
                if e.kind in self.reports:
                    self.reports[e.kind] += 1
                if e.ops:
                    self.ops[e.kind]["applied"] += e.ops
            if e.fut is not None and not e.fut.done():
                e.fut.set_result(None)

    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            lag = self.backlog_seconds()
            now = time.monotonic()
            if lag > BACKLOG_LIMIT_S and now - self._last_backlog_event >= 1.0:
                self._last_backlog_event = now
                self.emit_event("input_backlog", {"lag_ms": int(lag * 1000), "pending": len(self.pending)})
            if (self.keepalive_s and self.fingers and not self.pending
                    and now - self._last_touch_sent >= self.keepalive_s):
                self._queue_touch(None, move_only=True)
