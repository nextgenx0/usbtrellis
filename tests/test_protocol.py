# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Protocol conformance: framing, handshake, ids, one response per request, busy, deadlines, cancel."""

import json
import os
import random
import time

from conftest import touch

from usbtrellis.iothreads import WRITE_BATCH, OutputWriter
from usbtrellis.testing.harness import HelperHarness


def test_hello_is_first_line(raw):
    first = raw.wait_for(lambda m: True)
    assert first["ev"] == "hello"
    d = first["data"]
    assert d["protocols"] == [1]
    assert d["pymobiledevice3"] == "11.67.2"
    assert d["python"] and d["helper_version"]
    assert "touch" in d["capabilities"]
    assert d["limits"]["max_line"] == 1024 * 1024
    assert d["limits"]["lanes"]["files"]["concurrency"] >= 2
    assert d["limits"]["frame_payload_max"] == 1024 * 1024


def test_handshake_required(raw):
    raw.wait_event("hello")
    r = raw.call_op("ping")
    assert r["error"]["code"] == "proto.handshake_required"
    raw.input("input.touch", {"contacts": [touch(0, "down")]}, 1, epoch=1)
    ev = raw.wait_event("input_rejected")
    assert ev["data"]["code"] == "proto.handshake_required" and ev["data"]["n"] == 1
    assert raw.call_op("session.hello", {"version": 1, "unknown_field": 1})["ok"]
    assert raw.call_op("ping")["ok"]


def test_unsupported_version_exits_3(device):
    h = HelperHarness(device).start()
    h.wait_event("hello")
    r = h.call_op("session.hello", {"version": 7})
    assert r["error"]["code"] == "proto.version_unsupported"
    h.thread.join(5)
    assert h.exit_code == 3
    h.close()


def test_unknown_op_and_unknown_fields(h):
    r = h.call_op("no.such.op")
    assert r["error"]["code"] == "proto.unknown_op"
    r = h.call_op("ping", {"extra": [1, 2]}, future_field={"x": 1})
    assert r["ok"]


def test_malformed_lines_never_end_session(h, device):
    links_before = len(device.links)
    calls_before = device.lockdown_calls
    h.send_raw(b"\xff\xfe not utf8\n")
    h.send_raw(b"{not json\n")
    h.send_raw(b"[1,2,3]\n")
    h.send_raw(b'{"v":1,"id":"bad id!","op":"ping"}\n')
    h.send_raw(b'{"v":1,"id":42,"op":"ping"}\n')
    h.send_raw(b"\n\n")
    reasons = set()
    deadline = time.time() + 3
    while len(reasons) < 4 and time.time() < deadline:
        reasons = {e["data"]["reason"] for e in h.events("proto_error")}
        time.sleep(0.01)
    assert {"invalid_utf8", "invalid_json", "not_object", "bad_id"} <= reasons
    bad = [e for e in h.events("proto_error") if e["data"]["reason"] == "bad_id"]
    assert any('"bad id!"' in e["data"]["id"] for e in bad)
    assert h.call_op("ping")["ok"]
    assert len(device.links) == links_before and device.lockdown_calls == calls_before
    assert h.helper.session.state == "ready"


def test_too_large_line_with_and_without_id(h):
    big = "x" * (1024 * 1024 + 10)
    h.send_raw(('{"v":1,"id":"big1","op":"ping","args":{"pad":"' + big + '"}}\n').encode())
    r = h.wait_response("big1")
    assert r["error"]["code"] == "proto.too_large"
    h.send_raw(("[" + big + "]\n").encode())
    h.wait_event("proto_error", lambda d: d["reason"] == "too_large")
    assert h.call_op("ping")["ok"]  # resynchronised at the next newline


def test_duplicate_inflight_id(h, device):
    device.fs.faults.set("listdir", delay=0.5)
    h.request("fs.list", {"path": ""}, rid="dup")
    time.sleep(0.05)
    h.request("ping", rid="dup")
    first = h.wait_response("dup")
    assert first["error"]["code"] == "proto.duplicate_id"
    time.sleep(0.7)
    rs = h.responses("dup")
    assert len(rs) == 2 and rs[1]["ok"]  # the earlier request continued


def test_busy_and_exactly_one_response(h, device):
    device.fs.faults.set("stat", hang=True)
    ids = [h.request("fs.stat", {"path": "DCIM"}) for _ in range(60)]
    time.sleep(0.3)
    busy = [i for i in ids if any(r["error"]["code"] == "busy" for r in h.responses(i) if not r["ok"])]
    assert len(busy) == 60 - 3 - 32  # 3 workers + 32 queued
    for i in ids:
        h.request("cancel", {"target": i})
    for i in ids:
        h.wait_response(i, 3)
    time.sleep(0.2)
    for i in ids:
        assert len(h.responses(i)) == 1
    assert busy and all(r["error"]["retryable"] for i in busy for r in h.responses(i))


def test_deadline_running_and_queued(h, device):
    device.fs.faults.set("stat", hang=True)
    t0 = time.monotonic()
    running = [h.request("fs.stat", {"path": "DCIM"}, deadline_ms=400) for _ in range(3)]
    queued = h.request("fs.stat", {"path": "DCIM"}, deadline_ms=200)
    rq = h.wait_response(queued, 3)
    assert rq["error"]["code"] == "timeout" and rq["error"]["phase"] == "queued"
    for rid in running:
        r = h.wait_response(rid, 3)
        assert r["error"]["code"] == "timeout" and r["error"]["phase"] == "running"
    assert time.monotonic() - t0 < 0.4 + 1.0  # within deadline + 1 s


def test_cancel_within_one_second(h, device):
    device.fs.add_file("/big.bin", b"\0" * 4 * 1024 * 1024)
    device.fs.bytes_per_second = 512 * 1024
    rid = h.request("fs.read", {"path": "big.bin"})
    h.wait_for(lambda m: m.get("re") == rid and "progress" in m)
    t0 = time.monotonic()
    c = h.call_op("cancel", {"target": rid})
    assert c["ok"] and c["result"]["found"] is True
    r = h.wait_response(rid, 2)
    assert r["error"]["code"] == "cancelled"
    assert time.monotonic() - t0 < 1.0
    assert h.call_op("cancel", {"target": "nope"})["result"]["found"] is False


def test_stale_epoch(h):
    r = h.call_op("device.info", epoch=99)
    assert r["error"]["code"] == "session.stale_epoch"
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 5, epoch=99)
    ev = h.wait_event("input_rejected", lambda d: d["n"] == 5)
    assert ev["data"]["code"] == "session.stale_epoch"


def test_rejections_are_rate_limited(h):
    for n in range(200):
        h.input("input.touch", {"contacts": [touch(0, "down", x=2.0)]}, n)
    time.sleep(0.6)
    evs = [e["data"] for e in h.events("input_rejected") if e["data"]["code"] == "proto.bad_args"]
    assert len(evs) < 20
    assert sum(e["count"] for e in evs) == 200


def test_fuzz_does_not_disturb_input(h, device):
    """Scaled to 100,000 lines: malformed lines interleaved with valid touches."""
    rng = random.Random(1234)
    links_before = len(device.links)
    samples = [b"{", b"[]", b"null", b'{"v":1}', b'{"op":"input.touch"}', b'{"v":1,"op":"input.touch","n":-1}',
               b'{"v":1,"id":"","op":"x"}', b'{"v":"1","id":"a","op":"ping"}', b"\x80\x81",
               b'{"v":1,"op":"input.keys","n":1,"epoch":1,"args":{"down":[999]}}',
               b'{"v":1,"op":"input.touch","n":1,"epoch":1,"args":{"contacts":"x"}}']
    valid = 0
    lines = []
    epoch = h.epoch()
    for i in range(100_000):
        if i % 50 == 0:
            phase = "down" if valid % 2 == 0 else "up"
            lines.append(json.dumps({"v": 1, "op": "input.touch", "n": i, "epoch": epoch,
                                     "args": {"contacts": [touch(0, phase, 0.25, 0.75)]}}).encode())
            valid += 1
        else:
            s = rng.choice(samples)
            if rng.random() < 0.3:
                s = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 40))).replace(b"\n", b"")
            lines.append(s)
    data = b"\n".join(lines) + b"\n"
    for i in range(0, len(data), 1 << 16):
        h.send_raw(data[i:i + (1 << 16)])
    assert h.call_op("ping", timeout=30)["ok"]
    time.sleep(0.3)
    touches = [r for r in device.reports if r.kind == "touch" and r.payload]
    assert len(touches) == valid
    assert len(device.links) == links_before and h.helper.session.state == "ready"


def test_writer_batches_queued_lines_in_order():
    """A burst of output leaves in a few large writes, in order, high priority before log lines."""
    r, w = os.pipe()
    writer = OutputWriter(w)
    hi = [b'{"n":%d}\n' % i for i in range(20_000)]
    lo = [b'{"log":%d}\n' % i for i in range(1_000)]
    with writer._cond:  # hold the writer so the whole burst is queued before it runs
        for line in lo:
            writer.write(line, low=True)
        for line in hi:
            writer.write(line)
    got = bytearray()
    want = sum(map(len, hi + lo))
    while len(got) < want:
        got += os.read(r, 1 << 20)
    writer.close()
    os.close(w)
    os.close(r)
    assert bytes(got) == b"".join(hi + lo)
    assert writer.writes <= 2 * (want // WRITE_BATCH + 2)

