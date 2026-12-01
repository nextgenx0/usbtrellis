# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Lanes never block each other and ping is answered within 100 ms under load."""

import os
import time

from conftest import touch

from test_ops import make_ipa


def pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * len(values) + 0.5)) - 1)]


def load_everything(h, device):
    """Busy files (slow AFC), apps (slow install), info (hung), text, logs."""
    device.fs.add_file("/big.bin", os.urandom(8 * 1024 * 1024))
    device.fs.bytes_per_second = 1024 * 1024  # slow AFC at 1 MB/s
    reads = [h.request("fs.read", {"path": "big.bin"}, deadline_ms=600_000) for _ in range(3)]
    device.install_step_s = 0.3
    ipa = make_ipa(1024)
    install = h.request("apps.install", {"stream": 900, "length": len(ipa)})
    h.write_stream(install, 900, ipa)
    device.faults.set("info.identity", hang=True)
    info = [h.request("device.info", deadline_ms=600_000) for _ in range(2)]
    text = h.request("text.enter", {"text": "a" * 30, "method": "type"})
    assert h.call_op("logs.start")["ok"]
    return reads + [install] + info + [text]


def test_ping_under_full_load(h, device):
    load_everything(h, device)
    latencies = []
    epoch = h.epoch()
    for i in range(300):
        rid = f"ping{i}"
        t0 = time.perf_counter()
        h.send({"v": 1, "id": rid, "op": "ping"})
        h.send({"v": 1, "op": "input.touch", "n": i, "epoch": epoch,
                "args": {"contacts": [touch(0, "down" if i == 0 else "move", (i % 100) / 100, 0.5)]}})
        m = h.wait_response(rid, 2)
        latencies.append((m["_rx"] - t0) * 1000)
        time.sleep(0.005)
    p99 = pct(latencies, 99)
    print(f"\nping under load: p50={pct(latencies, 50):.2f} ms p99={p99:.2f} ms max={max(latencies):.2f} ms")
    assert p99 <= 100.0
    assert h.helper.lanes["files"].running and h.helper.lanes["info"].running  # load was really there


def test_slow_transfer_does_not_delay_input_stat_or_logs(h, device):
    device.fs.add_file("/big.bin", os.urandom(4 * 1024 * 1024))
    device.fs.add_file("/small.txt", b"s")
    device.fs.bytes_per_second = 1024 * 1024
    read = h.request("fs.read", {"path": "big.bin"})
    assert h.call_op("logs.start")["ok"]
    time.sleep(0.2)
    t0 = time.monotonic()
    r = h.call_op("fs.stat", {"path": "small.txt"})  # another file connection
    assert r["ok"] and time.monotonic() - t0 < 0.3
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    time.sleep(0.05)
    assert any(r.kind == "touch" for r in device.reports[base:])
    n_logs = len(h.events("log"))
    time.sleep(0.4)
    assert len(h.events("log")) > n_logs
    assert not h.responses(read)  # the transfer is still running


def test_install_does_not_stop_logs(h, device):
    device.install_step_s = 0.15
    assert h.call_op("logs.start")["ok"]
    ipa = make_ipa(1024)
    rid = h.request("apps.install", {"stream": 910, "length": len(ipa)})
    h.write_stream(rid, 910, ipa)
    time.sleep(0.6)
    seen = len(h.events("log"))
    time.sleep(0.5)
    assert len(h.events("log")) > seen and not h.responses(rid)
    assert h.wait_response(rid, 5)["ok"]


def test_optional_failures_never_take_down_input(h, device):
    """Clipboard, logs, orientation and battery failing leave input working."""
    for m in ("clipboard.set", "clipboard.get", "logs.open", "info.orientation", "info.battery"):
        device.faults.set(m, error="unsupported")
    assert not h.call_op("text.enter", {"text": "日本", "method": "paste"})["ok"]
    assert not h.call_op("logs.start")["ok"]
    assert h.call_op("display.info")["ok"]
    assert h.call_op("device.info")["result"]["battery"]["available"] is False
    base = len(device.reports)
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    time.sleep(0.05)
    assert any(r.kind == "touch" for r in device.reports[base:])
    assert h.helper.session.state == "ready"


def test_hung_service_times_out_per_lane(h, device):
    """A never-answering service ends with timeout within deadline + 1 s; other lanes unaffected."""
    device.faults.set("apps.list", hang=True)
    t0 = time.monotonic()
    rid = h.request("apps.list", deadline_ms=500)
    assert h.call_op("fs.stat", {"path": "DCIM"})["ok"]
    r = h.wait_response(rid, 3)
    assert r["error"]["code"] == "timeout" and r["error"]["phase"] == "running"
    assert time.monotonic() - t0 < 1.5
