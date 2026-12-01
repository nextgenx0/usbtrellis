# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Micro-benchmarks for touch processing (input latency shape, 1000-move burst). Prints the numbers; asserts the targets."""

import asyncio
import os
import time

from conftest import touch

from usbtrellis.inputpipe import InputPipeline


def test_touch_latency_under_load(h, device):
    device.fs.add_file("/big.bin", os.urandom(16 * 1024 * 1024))
    device.fs.bytes_per_second = 4 * 1024 * 1024
    h.request("fs.read", {"path": "big.bin"}, deadline_ms=600_000)  # file transfer active
    assert h.call_op("logs.start")["ok"]  # log stream active
    epoch = h.epoch()
    h.input("input.touch", {"contacts": [touch(0, "down", 0.0, 0.5)]}, 0)
    stats = h.helper.pipeline.stats
    h.call(stats.values.clear)
    n = 1
    t_end = time.monotonic() + 3.0
    while time.monotonic() < t_end:  # 120 Hz move stream
        h.send({"v": 1, "op": "input.touch", "n": n, "epoch": epoch,
                "args": {"contacts": [touch(0, "move", (n % 1000) / 1000, 0.5)]}})
        n += 1
        time.sleep(1 / 120)
    time.sleep(0.2)
    s = h.call(stats.summary)
    print(f"\nM1 read->transport latency over {s['count']} reports: p50={s['p50']:.3f} ms "
          f"p95={s['p95']:.3f} ms p99={s['p99']:.3f} ms")
    assert s["count"] >= 300
    assert s["p50"] <= 3.0 and s["p95"] <= 10.0 and s["p99"] <= 25.0


def test_500_messages_per_second_no_backlog(h, device):
    device.hid_latency = 0.004  # transport slower than the input rate: coalescing must absorb it
    epoch = h.epoch()
    h.input("input.touch", {"contacts": [touch(0, "down"), touch(1, "down", 0.2, 0.2)]}, 0)
    t0 = time.monotonic()
    n = 1
    while n <= 1000:  # 500 msg/s for 2 s
        h.send({"v": 1, "op": "input.touch", "n": n, "epoch": epoch,
                "args": {"contacts": [touch(0, "move", (n % 100) / 100, 0.5), touch(1, "move", 0.5, (n % 100) / 100)]}})
        n += 1
        target = t0 + n / 500
        delay = target - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    time.sleep(0.05)
    pending = h.call(lambda: len(h.helper.pipeline.pending))
    sent = h.helper.pipeline.handled
    coalesced = h.helper.pipeline.coalesced
    print(f"\nM3: 1000 msgs in {time.monotonic() - t0:.2f} s, reports sent {sent}, coalesced {coalesced}, "
          f"pending after {pending}")
    assert pending <= 1
    assert not h.events("input_backlog")


def test_touch_processing_cost():
    """Pure in-helper CPU cost of applying one input.touch message (no transport)."""

    class NullHid:
        keyboard_available = True

    async def run():
        pipe = InputPipeline(emit_event=lambda *a: None, reject=lambda *a: None, on_transport_error=lambda e: None)
        pipe.hid = NullHid()  # no pump: measure only message application + coalescing
        pipe.touch({"contacts": [touch(0, "down"), touch(1, "down")]}, 0, None)
        samples = []
        for i in range(20000):
            args = {"contacts": [touch(0, "move", (i % 100) / 100, 0.5), touch(1, "move", 0.5, (i % 100) / 100)]}
            t = time.perf_counter_ns()
            pipe.touch(args, i, t)
            samples.append(time.perf_counter_ns() - t)
        samples.sort()
        return samples[len(samples) // 2] / 1000, samples[int(len(samples) * 0.95)] / 1000, len(pipe.pending)

    p50_us, p95_us, pending = asyncio.run(run())
    print(f"\ntouch processing cost: p50={p50_us:.1f} us p95={p95_us:.1f} us, pending entries {pending}")
    assert pending == 2 and p95_us < 1000
