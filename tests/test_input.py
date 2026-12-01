# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Input lane: coalescing and ordering, touch semantics, keys, buttons, release on reconnect, stalls, panel switch."""

import time

import pytest
from conftest import touch

from usbtrellis.device.api import BUTTON_DOWN, BUTTON_UP
from usbtrellis.inputpipe import BUTTONS, ui_to_panel
from usbtrellis.testing.fakes import button_events, pressed


def settle(h, s=0.15):
    time.sleep(s)
    return [r for r in h.device.reports]


def kinds(reports):
    return [r.kind for r in reports]


def test_coalescing_keeps_latest_and_never_drops_phases(h, device):
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(0, "down", 0.1, 0.1), touch(1, "down", 0.9, 0.9)]}, 1)
    settle(h)
    device.hid_stalled = True
    n = 2
    for i in range(1, 101):
        h.input("input.touch", {"contacts": [touch(0, "move", i / 200, 0.1), touch(1, "move", 0.9, i / 200)]}, n)
        n += 1
        if i == 50:
            h.input("input.keys", {"down": [0x04]}, n)
            n += 1
    h.input("input.button", {"button": "volume_up", "action": "down"}, n)
    n += 1
    h.input("input.touch", {"contacts": [touch(0, "up", 0.5, 0.1)]}, n)
    n += 1
    time.sleep(0.2)
    pipe = h.helper.pipeline
    moves_pending = h.call(lambda: sum(1 for e in pipe.pending if e.kind == "touch" and e.move_only))
    assert moves_pending <= 1  # at most one pending position per finger (one report carries all fingers)
    device.hid_stalled = False
    reports = settle(h, 0.3)[base:]
    seq = kinds(reports)
    # down report first, then key, button and the lift in order; moves coalesced to very few reports
    assert seq.count("keys") == 1 and seq.count("button") == 1
    touches = [r for r in reports if r.kind == "touch"]
    assert len(touches) <= 5
    lift = touches[-1].payload
    assert any(not c.touching for c in lift)
    order = [k for k in seq if k != "touch"]
    assert order == ["keys", "button"]
    assert seq.index("keys") < seq.index("button") < len(seq) - 1
    # the latest finger-1 position (0.5 * 65535) was delivered before the lift
    f1 = [c for r in touches for c in r.payload if c.identity == 1]
    assert f1[-1].y == round(100 / 200 * 65535)


def test_lift_visible_before_reuse(h, device):
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(7, "down", 0.2, 0.2)]}, 1)
    h.input("input.touch", {"contacts": [touch(7, "up", 0.2, 0.2), touch(8, "down", 0.6, 0.6)]}, 2)
    reports = [r for r in settle(h)[base:] if r.kind == "touch"]
    assert len(reports) == 3
    assert reports[1].payload == (reports[1].payload[0],) and reports[1].payload[0].touching is False
    assert reports[2].payload[0].touching and reports[2].payload[0].identity == 0  # slot reused after the lift


def test_sixth_finger_rejected_without_stealing(h, device):
    for f in range(5):
        h.input("input.touch", {"contacts": [touch(f, "down", 0.1 * f, 0.5)]}, f)
    h.input("input.touch", {"contacts": [touch(9, "down", 0.9, 0.9)]}, 10)
    ev = h.wait_event("input_rejected", lambda d: d["n"] == 10)
    assert "5 fingers" in ev["data"]["message"]
    reports = [r for r in settle(h) if r.kind == "touch"]
    assert len(reports[-1].payload) == 5 and {c.identity for c in reports[-1].payload} == set(range(5))


def test_unknown_finger_and_invalid_message(h, device):
    h.input("input.touch", {"contacts": [touch(3, "move")]}, 1)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 1)["data"]["code"] == "proto.bad_args"
    h.input("input.touch", {"contacts": [touch(0, "down", x=2.0)]}, 2)  # T-TOUCH-5
    assert h.wait_event("input_rejected", lambda d: d["n"] == 2)["data"]["code"] == "proto.bad_args"
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(0, "down", 0.3, 0.3)]}, 3)
    assert [r.kind for r in settle(h)[base:]] == ["touch"]
    assert h.helper.session.state == "ready"


def test_down_for_held_finger_is_a_move(h, device):
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(0, "down", 0.1, 0.1)]}, 1)
    settle(h)
    h.input("input.touch", {"contacts": [touch(0, "down", 0.2, 0.2)]}, 2)
    reports = [r for r in settle(h)[base:] if r.kind == "touch"]
    assert len(reports) == 2 and reports[1].payload[0].identity == reports[0].payload[0].identity


def test_keys_order_dedupe_and_release_all(h, device):
    base = len(device.reports)
    seq = [[0xE1], [0xE1, 0x04], [0xE1, 0x04], [0xE1], []]
    for n, down in enumerate(seq):
        h.input("input.keys", {"down": down}, n)
    reports = [r.payload for r in settle(h)[base:] if r.kind == "keys"]
    assert reports == [(0xE1,), (0x04, 0xE1), (0xE1,), ()]
    h.input("input.keys", {"down": [0x05]}, 10)
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 11)
    h.input("input.button", {"button": "volume_down", "action": "down"}, 12)
    settle(h)
    h.send({"v": 1, "op": "input.release_all", "n": 13, "epoch": h.epoch(), "args": {}})
    reports = settle(h, 0.3)
    assert reports[-3:][0].kind == "touch" and not any(c.touching for c in reports[-3].payload)
    assert reports[-2].payload == ()
    assert reports[-1].payload == (0x0C, 0xEA, BUTTON_UP)
    assert pressed(reports) == set()


def test_invalid_keys(h):
    h.input("input.keys", {"down": list(range(1, 40))}, 1)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 1)["data"]["code"] == "proto.bad_args"
    h.input("input.keys", {"down": [240]}, 2)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 2)["data"]["code"] == "proto.bad_args"


def test_button_press_min_hold_and_does_not_block_touch(h, device):
    base = len(device.reports)
    t0 = time.perf_counter_ns()
    h.input("input.button", {"button": "power", "action": "press", "hold_ms": 10}, 1)
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 2)
    h.input("input.touch", {"contacts": [touch(0, "up")]}, 3)
    time.sleep(0.8)
    reports = device.reports[base:]
    btn = [r for r in reports if r.kind == "button"]
    assert [b.payload[2] for b in btn] == [BUTTON_DOWN, BUTTON_UP]
    hold_ms = (btn[1].t_ns - btn[0].t_ns) / 1e6
    assert hold_ms >= 495  # power minimum hold enforced
    touches = [r for r in reports if r.kind == "touch"]
    assert touches[-1].t_ns < btn[1].t_ns  # touch was not held up behind the button hold
    assert (touches[0].t_ns - t0) / 1e6 < 100


def test_double_and_separate_home_presses(h, device):
    base = len(device.reports)
    h.input("input.button", {"button": "home", "action": "double"}, 1)
    time.sleep(0.5)
    ev = button_events(device.reports[base:])
    assert [e[2] for e in ev] == [BUTTON_DOWN, BUTTON_UP, BUTTON_DOWN, BUTTON_UP]
    base = len(device.reports)
    h.input("input.button", {"button": "home", "action": "press"}, 2)
    h.input("input.button", {"button": "home", "action": "press"}, 3)
    time.sleep(1.4)
    btn = [r for r in device.reports[base:] if r.kind == "button"]
    assert len(btn) == 4
    gap_ms = (btn[2].t_ns - btn[1].t_ns) / 1e6
    assert gap_ms >= 440  # spaced so iOS does not merge them into a double press


def test_button_pass_through_and_validation(h, device):
    h.input("input.button", {"button": {"page": 0x0C, "usage": 0xB5}, "action": "press"}, 1)
    time.sleep(0.3)
    assert (0x0C, 0xB5, BUTTON_UP) in button_events(device.reports)
    h.input("input.button", {"button": "nope", "action": "press"}, 2)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 2)
    h.input("input.button", {"button": "home", "action": "press", "hold_ms": 99999}, 3)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 3)


def test_release_after_reconnect(h, device):
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    h.input("input.keys", {"down": [0xE1]}, 2)
    h.input("input.button", {"button": "volume_down", "action": "down"}, 3)
    settle(h, 0.3)
    base = len(device.reports)
    h.call(device.drop_link)
    h.wait_state("ready", epoch=2)
    after = device.reports[base:]
    assert after[0].kind == "touch" and after[0].payload == ()  # all fingers released on the new link
    assert after[1].kind == "keys" and after[1].payload == ()
    assert (0x0C, 0xEA, BUTTON_UP) in button_events(after)


def test_stall_then_latest_only(h, device):
    h.input("input.touch", {"contacts": [touch(0, "down", 0.0, 0.0)]}, 0)
    settle(h)
    device.hid_stalled = True
    base = len(device.reports)
    t_end = time.monotonic() + 1.5
    n = 1
    while time.monotonic() < t_end:  # 120 Hz moves while the HID transport is stalled
        h.input("input.touch", {"contacts": [touch(0, "move", (n % 100) / 100, 0.5)]}, n)
        n += 1
        time.sleep(1 / 120)
    assert h.wait_event("input_backlog")
    device.hid_stalled = False
    reports = settle(h, 0.3)[base:]
    assert len(reports) <= 2  # the report in flight when the stall started + the latest position
    assert reports[-1].payload[0].x == round(((n - 1) % 100) / 100 * 65535)
    assert h.helper.session.state == "ready"


def test_panel_switch_lifts_first(h, device):
    h.call_op("display.info", {"subscribe": True})
    h.input("input.touch", {"contacts": [touch(0, "down", 0.4, 0.4)]}, 1)
    settle(h, 0.2)
    base = len(device.reports)
    device.active_display = 2
    time.sleep(0.4)
    after = device.reports[base:]
    assert after[0].kind == "touch" and not after[0].payload[0].touching
    assert after[1].kind == "retarget" and after[1].payload == 258
    h.input("input.touch", {"contacts": [touch(0, "move", 0.5, 0.5)]}, 2)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 2)  # the finger was lifted with the old panel


def test_ui_space_mapping():
    assert ui_to_panel(0.2, 0.3, 1) == (0.2, 0.3)
    assert ui_to_panel(0.2, 0.3, 2) == (0.8, 0.7)
    x, y = ui_to_panel(0.0, 0.0, 3)
    assert (x, y) == (1.0, 0.0)
    x, y = ui_to_panel(0.0, 0.0, 4)
    assert (x, y) == (0.0, 1.0)


def test_ui_space_keeps_orientation_of_down(h, device):
    h.helper.pipeline.orientation = 2
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(0, "down", 0.25, 0.25)], "space": "ui"}, 1)
    settle(h)
    h.helper.pipeline.orientation = 1
    h.input("input.touch", {"contacts": [touch(0, "move", 0.25, 0.25)], "space": "ui"}, 2)
    reports = [r for r in settle(h)[base:] if r.kind == "touch"]
    assert reports[0].payload[0].x == round(0.75 * 65535) and reports[1].payload[0].x == round(0.75 * 65535)


def test_named_buttons_table():
    assert BUTTONS["home"][:2] == (0x0C, 0x40) and BUTTONS["power"][:2] == (0x0C, 0x30)
    assert BUTTONS["volume_up"][:2] == (0x0C, 0xE9) and BUTTONS["volume_down"][:2] == (0x0C, 0xEA)


class _SkewedTimerLoop(__import__("asyncio").SelectorEventLoop):
    """Event loop whose timers fire off schedule: "early" moves every timer up to 30 ms earlier (exaggerating the
    ~15.6 ms Windows behaviour); "jitter" moves each one by a seeded random amount in [-30, +30] ms (never before
    now). With ``coarse`` the loop clock and time.monotonic() advance in 15.625 ms ticks, like Windows before
    Python 3.13; the recorded event times use time.perf_counter(), the real high-resolution clock."""

    def __init__(self, mode, seed):
        super().__init__()
        self.mode = mode
        self.rng = __import__("random").Random(seed)

    def call_at(self, when, callback, *args, context=None):
        now = self.time()
        if self.mode == "early":
            when -= min(0.03, max(0.0, when - now))
        else:
            when = max(now, when + self.rng.uniform(-0.03, 0.03))
        return super().call_at(when, callback, *args, context=context)


class _RecordingHid:
    keyboard_available = True

    def __init__(self):
        self.events = []

    async def send_touch(self, contacts):
        pass

    async def send_keys(self, usages):
        pass

    async def send_button(self, page, usage, state):
        self.events.append((time.perf_counter(), (page, usage), state))


def _button_timeline_run(mode, seed, coarse, pipelines=10):
    """Run the button-timeline scenario (Home press, Home press, Home double, Power press) on ``pipelines`` independent
    pipelines at once on one skewed loop, each started at its own seeded offset. Returns every pipeline's events."""
    import asyncio
    import random

    from usbtrellis.inputpipe import InputPipeline

    async def one(i):
        await asyncio.sleep(random.Random(seed * 1000 + i).uniform(0, 0.05))
        pipe = InputPipeline(emit_event=lambda *a: None, reject=lambda *a: None, on_transport_error=lambda e: None)
        hid = _RecordingHid()
        await pipe.attach(hid)
        pipe.button({"button": "home", "action": "press"}, 1, None)
        pipe.button({"button": "home", "action": "press"}, 2, None)
        pipe.button({"button": "home", "action": "double"}, 3, None)
        pipe.button({"button": "power", "action": "press"}, 4, None)
        end = time.perf_counter() + 4.0
        while len(hid.events) < 10 and time.perf_counter() < end:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)  # anything extra would show up as an order failure
        pipe.detach()
        return hid.events

    async def run():
        return await asyncio.gather(*(one(i) for i in range(pipelines)))

    real_monotonic = time.monotonic
    if coarse:
        tick = 0.015625
        time.monotonic = lambda: (real_monotonic() // tick) * tick
    loop = _SkewedTimerLoop(mode, seed)
    try:
        return loop.run_until_complete(run())
    finally:
        loop.close()
        time.monotonic = real_monotonic



@pytest.mark.parametrize("mode,coarse", [("early", False), ("jitter", False), ("jitter", True)])
def test_button_timeline_c1_under_skewed_timers(mode, coarse):
    """One timeline for all buttons, strict request order, never two buttons down, every minimum
    hold and gap met, with timers firing early or late (50 seeded scenarios per variant)."""
    from usbtrellis.inputpipe import BUTTON_GAP_MS, DOUBLE_GAP_MS, HOME_SEPARATE_GAP_MS

    home, power = BUTTONS["home"][:2], BUTTONS["power"][:2]
    home_hold, power_hold = BUTTONS["home"][2] / 1000, BUTTONS["power"][2] / 1000
    expected = [(home, BUTTON_DOWN), (home, BUTTON_UP)] * 4 + [(power, BUTTON_DOWN), (power, BUTTON_UP)]
    failures = []
    for seed in range(5):
        for i, ev in enumerate(_button_timeline_run(mode, seed, coarse)):
            name = f"seed {seed} pipeline {i}"
            got = [(b, s) for _, b, s in ev]
            if got != expected:
                failures.append(f"{name}: order {got}")
                continue
            down = set()
            for _, b, s in ev:  # never two buttons down at once
                if s == BUTTON_DOWN:
                    if down:
                        failures.append(f"{name}: {b} down while {down} held")
                    down.add(b)
                else:
                    down.discard(b)
            t = [x for x, _, _ in ev]
            checks = [(t[i + 1] - t[i], home_hold, f"home hold {i}") for i in (0, 2, 4, 6)]
            checks += [(t[2] - t[1], HOME_SEPARATE_GAP_MS / 1000, "separate home presses 1-2"),
                       (t[4] - t[3], HOME_SEPARATE_GAP_MS / 1000, "separate home presses 2-3"),
                       (t[6] - t[5], DOUBLE_GAP_MS / 1000, "double press gap"),
                       (t[8] - t[7], BUTTON_GAP_MS / 1000, "home -> power gap"),
                       (t[9] - t[8], power_hold, "power hold")]
            failures += [f"{name}: {what} {got * 1000:.1f} ms < {need * 1000:.0f} ms"
                         for got, need, what in checks if got < need]
    kinds = sorted({f.split(": ", 1)[1].split(" ")[0] for f in failures})
    assert not failures, f"{len(failures)} problems ({kinds}), first: {failures[:5]}"


def test_button_held_by_down_blocks_other_buttons(h, device):
    """Never two buttons down at once; an action for another button while one is held is rejected (busy)."""
    base = len(device.reports)
    h.input("input.button", {"button": "volume_up", "action": "down"}, 1)
    h.input("input.button", {"button": "power", "action": "press"}, 2)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 2)["data"]["code"] == "busy"
    h.input("input.button", {"button": "volume_up", "action": "up"}, 3)
    h.input("input.button", {"button": "power", "action": "press"}, 4)
    end = time.monotonic() + 5
    while len(button_events(device.reports[base:])) < 4 and time.monotonic() < end:
        time.sleep(0.05)
    time.sleep(0.1)
    ev = button_events(device.reports[base:])
    assert [(u, s) for _, u, s in ev] == [(0xE9, BUTTON_DOWN), (0xE9, BUTTON_UP),
                                          (0x30, BUTTON_DOWN), (0x30, BUTTON_UP)]
    t = [r.t_ns for r in device.reports[base:] if r.kind == "button"]
    assert (t[1] - t[0]) / 1e6 >= 50 and (t[2] - t[1]) / 1e6 >= 80 and (t[3] - t[2]) / 1e6 >= 500


def input_counters(h):
    r = h.call_op("session.status")
    assert r["ok"]
    return r["result"]["input"]


def test_counters_confirm_home_press_and_other_input(h, device):
    """session.status input counters show that a fire-and-forget button press was accepted and applied."""
    before = input_counters(h)
    assert set(before["ops"]) == {"touch", "keys", "button", "text"}
    assert before["ops"]["button"] == {"accepted": 0, "applied": 0, "failed": 0}
    assert {"count", "p50", "p95", "p99"} <= set(before)  # existing fields unchanged
    h.input("input.button", {"button": "home", "action": "press"}, 1)
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 2)
    h.input("input.touch", {"contacts": [touch(0, "up")]}, 3)
    h.input("input.keys", {"down": [0x04]}, 4)
    h.input("input.keys", {"down": [0x04]}, 5)  # same state: applied without a report
    h.input("input.keys", {"down": []}, 6)
    h.input("input.keys", {"down": [999]}, 7)  # rejected: not counted
    assert h.wait_event("input_rejected", lambda d: d["n"] == 7)
    time.sleep(0.4)
    c = input_counters(h)
    assert c["ops"]["button"] == {"accepted": 1, "applied": 1, "failed": 0}
    assert c["reports"]["button"] - before["reports"]["button"] == 2  # down + up
    assert c["ops"]["touch"] == {"accepted": 2, "applied": 2, "failed": 0}
    assert c["ops"]["keys"] == {"accepted": 3, "applied": 3, "failed": 0}
    assert c["reports"]["keys"] - before["reports"]["keys"] == 2
    assert not h.events("input_failed")


def test_counters_while_button_still_held(h, device):
    """A press is applied only once its release was handed over; a pending press is accepted, not yet applied."""
    h.input("input.button", {"button": "power", "action": "press"}, 1)  # 500 ms minimum hold
    time.sleep(0.15)
    mid = input_counters(h)["ops"]["button"]
    assert mid == {"accepted": 1, "applied": 0, "failed": 0}
    time.sleep(0.6)
    assert input_counters(h)["ops"]["button"] == {"accepted": 1, "applied": 1, "failed": 0}


def test_coalesced_moves_count_as_applied(h, device):
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    settle(h)
    device.hid_stalled = True
    for n in range(2, 22):
        h.input("input.touch", {"contacts": [touch(0, "move", n / 40, 0.5)]}, n)
    time.sleep(0.1)
    device.hid_stalled = False
    settle(h, 0.3)
    c = input_counters(h)
    assert c["ops"]["touch"] == {"accepted": 21, "applied": 21, "failed": 0}
    assert c["reports"]["touch"] < 21


def test_release_all_cancelling_queued_button_reports_input_failed(h, device):
    h.input("input.button", {"button": "power", "action": "press"}, 1)
    h.input("input.button", {"button": "volume_up", "action": "press"}, 2)
    time.sleep(0.1)
    h.send({"v": 1, "op": "input.release_all", "n": 3, "epoch": h.epoch(), "args": {}})
    ev = h.wait_event("input_failed")["data"]
    assert ev["op"] == "input.button" and ev["code"] == "input.released" and ev["count"] == 2 and ev["n"] == 2
    time.sleep(0.2)
    assert input_counters(h)["ops"]["button"] == {"accepted": 2, "applied": 0, "failed": 2}
    assert pressed(device.reports) == set()


def test_transport_loss_reports_input_failed(h, device):
    """Fire-and-forget input lost with the transport is reported as an event, and counted as failed."""
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    settle(h)
    device.hid_stalled = True  # both inputs are accepted and queued, then the transport fails under them
    h.input("input.touch", {"contacts": [touch(0, "move", 0.6, 0.6)]}, 2)
    h.input("input.button", {"button": "home", "action": "press"}, 3)
    time.sleep(0.1)
    device.hid_revoked = True
    device.hid_stalled = False
    ev = h.wait_event("input_failed", lambda d: d["op"] == "input.touch")["data"]
    assert ev["code"] == "transport.lost" and ev["n"] == 2 and ev["count"] == 1
    bev = h.wait_event("input_failed", lambda d: d["op"] == "input.button")["data"]
    assert bev["code"] == "session.changed" and bev["n"] == 3
    device.hid_revoked = False
    h.wait_state("ready", 3, epoch=2)
    c = input_counters(h)
    assert c["ops"]["touch"] == {"accepted": 2, "applied": 1, "failed": 1}
    assert c["ops"]["button"] == {"accepted": 1, "applied": 0, "failed": 1}


def test_text_counters(h, device):
    assert h.call_op("text.enter", {"text": "ok", "method": "type"})["ok"]
    assert not h.call_op("text.enter", {"text": "abc\u00e9", "method": "type"})["ok"]  # rejected before it starts
    c = input_counters(h)
    assert c["ops"]["text"] == {"accepted": 1, "applied": 1, "failed": 0}
    assert c["ops"]["keys"]["accepted"] == 0  # the keys text entry sends are not host input.keys messages
