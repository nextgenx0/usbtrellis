# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""USB listing, capture mode switch and bulk relay against the scripted libusb0 stand-in (usbtrellis.testing.fakeusb).

The relay code runs unchanged: the stand-in offers the same functions and fills the same ctypes structures.
"""

from __future__ import annotations

import ctypes
import time

import pytest

from usbtrellis.bulk import FLAG_END
from usbtrellis.testing.fakeusb import FakeLibusb0
from usbtrellis.testing.harness import HelperHarness
from usbtrellis.usb import libusb0 as L
from usbtrellis.usb.relay import UsbAccess

SERIAL = "00008110000A1B2C3D4E5F60"
UDID = "00008110-000A1B2C3D4E5F60"


def harness(lib: FakeLibusb0, mode: str = "utility") -> HelperHarness:
    h = HelperHarness(mode=mode, usb=UsbAccess(lambda: lib, path=None)).start()
    h.handshake()
    return h


def phone(**kw) -> dict:
    return {"serial": SERIAL, "reenumerate_ms": 100, **kw}


def open_relay(h: HelperHarness, **args) -> tuple[str, dict]:
    rid = h.request("usb.relay", {"udid": UDID, **args})
    first = h.wait_for(lambda m: m.get("re") == rid and ("progress" in m or "ok" in m))
    assert "progress" in first, first
    return rid, first["progress"]


def wait_bytes(h: HelperHarness, sid: int, n: int, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    with h.cond:
        while (st := h.streams.get(sid)) is None or st.next_offset < n:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"stream {sid}: {st.next_offset if st else 0} of {n} bytes")
            h.cond.wait(left)


def test_struct_layout_matches_lusb0_usb_h():
    # pshpack1 throughout (pyusb's libusb0 backend packs the same way on Windows)
    assert L.UsbDevice.config.offset == 554 and L.UsbDevice.dev.offset == 562
    assert ctypes.sizeof(L.UsbEndpointDescriptor) == 9 + 8 + 4
    assert L.UsbInterfaceDescriptor.endpoint.offset == 9
    assert L.UsbConfigDescriptor.interface.offset == 9
    assert ctypes.sizeof(L.UsbInterface) == 12


def test_unavailable_without_library():
    h = HelperHarness(mode="utility").start()
    try:
        h.handshake()
        r = h.call_op("usb.list")
        assert not r["ok"] and r["error"]["code"] == "usb.unavailable"
        assert "usb" in h.events("hello")[0]["data"]["capabilities"]
    finally:
        h.close()


def test_list_reads_serial_configuration_and_descriptors():
    lib = FakeLibusb0({"devices": [phone()]})
    h = harness(lib)
    try:
        r = h.call_op("usb.list")
        assert r["ok"], r
        (d,) = r["result"]["devices"]
        assert d["serial"] == SERIAL and d["configuration"] == 3 and d["configurations"] == 4
        assert d["descriptors"] and d["interface"] is None and d["phone"] and d["relay"] is None
        # no claim, no vendor request, no configuration change while listing
        p = lib.phones[0]
        assert p.requests == [] and p.set_configurations == [] and p.claimed_by is None
        assert lib.calls["usb_open"] == lib.calls["usb_close"]
    finally:
        h.close()


def test_activate_and_restore_wait_for_the_phone():
    lib = FakeLibusb0({"devices": [phone(reenumerate_ms=300)]})
    h = harness(lib)
    try:
        r = h.call_op("usb.activate", {"udid": UDID, "enable": True}, timeout=20)
        res = r["result"]
        assert r["ok"] and res["accepted"] and res["rc"] == 0 and res["reappeared"], r
        assert res["configuration"] == 5 and res["after_ms"] >= 250
        assert res["interface"] == {"interface": 2, "ep_in": 0x86, "ep_out": 0x05, "max_packet_in": 512,
                                    "max_packet_out": 512}
        r = h.call_op("usb.activate", {"udid": UDID, "enable": False, "wait_ms": 5000}, timeout=20)
        assert r["ok"] and r["result"]["reappeared"] and r["result"]["configuration"] == 3
        assert lib.phones[0].requests == [2, 0]
        # without waiting
        r = h.call_op("usb.activate", {"enable": True, "wait_ms": 0}, timeout=20)
        assert r["ok"] and r["result"]["reappeared"] is None
    finally:
        h.close()


def test_activate_errors():
    lib = FakeLibusb0({"devices": [phone(), phone(serial="00008110000A1B2C3D4E5F61")]})
    h = harness(lib)
    try:
        assert h.call_op("usb.activate", {"enable": True})["error"]["code"] == "usb.ambiguous"
        assert h.call_op("usb.activate", {"udid": "00008110-FFFF", "enable": True})["error"]["code"] == \
            "device.not_found"
        assert h.call_op("usb.activate", {"udid": UDID})["error"]["code"] == "proto.bad_args"
        assert all(p.requests == [] for p in lib.phones)
    finally:
        h.close()


def test_relay_carries_bytes_both_ways_and_closes():
    script = [{"in_hex": "00000010" + "70696e67" + "00" * 8}, {"wait_writes": 1}, {"in_hex": "abcdef"},
              {"wait_match": "73746f70"}, {"in_hex": "0102"}]
    lib = FakeLibusb0({"devices": [phone(capture=True, script=script)]})
    h = harness(lib)
    try:
        rid, first = open_relay(h, out_stream=7, clear_halt=True)
        sid = first["stream"]
        assert first["interface"] == 2 and first["out_stream"] == 7 and first["credit"] == 1024 * 1024
        wait_bytes(h, sid, 16)
        h.send_frame(7, 0, b"pong")
        wait_bytes(h, sid, 19)
        h.send_frame(7, 4, b"stop")
        wait_bytes(h, sid, 21)
        st = h.call_op("session.status")["result"]["usb"]["relays"][0]
        assert st["relay"] == rid and st["in"]["bytes"] == 21 and st["in"]["transfers"] == 3
        assert st["out"] == {"bytes": 8, "transfers": 2, "errors": 0}
        assert st["first_in"][0] == {"len": 16, "hex": "00000010" + "70696e67" + "00" * 8,
                                     "t_ms": st["first_in"][0]["t_ms"]}
        assert st["latency_ms"]["count"] == 3
        lst = h.call_op("usb.list")["result"]["devices"][0]
        assert lst["relay"] == rid
        assert h.call_op("usb.relay.close", {"relay": rid})["result"] == {"found": True}
        res = h.wait_response(rid)
        assert res["ok"] and res["result"]["reason"] == "closed", res
        stream = h.wait_stream(sid)
        assert stream.error is None and stream.offsets_ok
        assert stream.data == bytes.fromhex("00000010" + "70696e67" + "00" * 8 + "abcdef0102")
        p = lib.phones[0]
        assert p.writes == [b"pong", b"stop"] and p.clear_halts == [0x86, 0x05]
        assert p.claimed_by is None and p.set_configurations == [] and lib.ctxs == {}
        assert lib.calls["usb_open"] == lib.calls["usb_close"]
        assert h.call_op("usb.relay.close", {"relay": rid})["result"] == {"found": False}
    finally:
        h.close()


def test_relay_host_end_closes_normally():
    lib = FakeLibusb0({"devices": [phone(capture=True)]})
    h = harness(lib)
    try:
        rid, first = open_relay(h, out_stream=3)
        h.send_frame(3, 0, b"x" * 10)
        h.send_frame(3, 10, b"", FLAG_END)
        res = h.wait_response(rid)
        assert res["ok"] and res["result"]["reason"] == "host_end" and res["result"]["out"]["bytes"] == 10
        assert h.wait_stream(first["stream"]).error is None
    finally:
        h.close()


def test_relay_flow_violation_on_out_stream():
    lib = FakeLibusb0({"devices": [phone(capture=True)]})
    h = harness(lib)
    try:
        rid, first = open_relay(h, out_stream=3, out_window=4096)
        h.send_frame(3, 0, b"x" * 5000)  # beyond the credit
        res = h.wait_response(rid)
        assert not res["ok"] and res["error"]["code"] == "data.flow_violation"
        assert h.wait_stream(first["stream"]).error == "data.flow_violation"
        assert lib.phones[0].claimed_by is None
    finally:
        h.close()


def test_relay_reports_device_loss():
    lib = FakeLibusb0({"devices": [phone(capture=True, script=[{"in_hex": "11"}, {"delay_ms": 100},
                                                               {"disconnect": True}])]})
    h = harness(lib)
    try:
        rid, first = open_relay(h)
        res = h.wait_response(rid, 5)
        assert not res["ok"] and res["error"]["code"] == "transport.lost" and res["error"]["retryable"]
        assert res["error"]["details"]["stats"]["in"]["bytes"] == 1
        st = h.wait_stream(first["stream"])
        assert st.error == "transport.lost" and st.data == b"\x11"
        assert h.call_op("session.status")["result"]["usb"]["relays"] == []
    finally:
        h.close()


def test_relay_needs_capture_mode_and_refuses_second_relay():
    lib = FakeLibusb0({"devices": [phone()]})
    h = harness(lib)
    try:
        r = h.call_op("usb.relay", {"udid": UDID})
        assert r["error"]["code"] == "usb.no_interface" and r["error"]["details"]["configuration"] == 3
        assert h.call_op("usb.activate", {"udid": UDID, "enable": True})["result"]["reappeared"]
        rid, _ = open_relay(h)
        assert h.call_op("usb.relay", {"udid": UDID})["error"]["code"] == "usb.busy"
        assert h.call_op("usb.activate", {"udid": UDID, "enable": False})["error"]["code"] == "usb.busy"
        assert h.call_op("usb.relay", {"udid": UDID, "interface": 2})["error"]["code"] == "proto.bad_args"
        h.call_op("usb.relay.close", {"relay": rid})
        assert h.wait_response(rid)["ok"]
    finally:
        h.close()


def test_relay_configure_if_unconfigured():
    lib = FakeLibusb0({"devices": [phone(capture=True, needs_set_configuration=True)]})
    h = harness(lib)
    try:
        r = h.call_op("usb.relay", {"udid": UDID})
        assert r["error"]["code"] == "usb.claim_failed" and r["error"]["details"]["rc"] == -22
        assert lib.phones[0].set_configurations == []
        rid, first = open_relay(h, configure="if_unconfigured")
        assert first["notes"] == {"first_claim_rc": -22, "set_configuration": 5, "set_configuration_rc": 0}
        assert lib.phones[0].set_configurations == [5]  # the value the phone already reported, nothing else
        h.call_op("usb.relay.close", {"relay": rid})
        assert h.wait_response(rid)["ok"]
    finally:
        h.close()


def test_relay_explicit_interface_and_cancel():
    lib = FakeLibusb0({"devices": [phone(capture=True)]})
    h = harness(lib)
    try:
        rid, first = open_relay(h, interface=2, ep_in=0x86, ep_out=0x05, read_size=16384, reads=2)
        assert first["interface"] == 2 and first["max_packet_in"] is None
        assert h.call_op("cancel", {"target": rid})["result"] == {"found": True}
        res = h.wait_response(rid)
        assert not res["ok"] and res["error"]["code"] == "cancelled"
        assert h.wait_stream(first["stream"]).error == "cancelled"
        deadline = time.monotonic() + 3
        while lib.phones[0].claimed_by is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert lib.phones[0].claimed_by is None
    finally:
        h.close()


def test_relay_released_at_session_end():
    lib = FakeLibusb0({"devices": [phone(capture=True)]})
    h = harness(lib)
    rid, first = open_relay(h)
    t = time.monotonic()
    assert h.close() == 0
    assert time.monotonic() - t < 4
    res = h.responses(rid)
    assert res and res[0]["ok"] and res[0]["result"]["reason"] == "session_end"
    assert h.streams[first["stream"]].ended
    assert lib.phones[0].claimed_by is None and lib.calls["usb_open"] == lib.calls["usb_close"]


def test_relay_in_session_mode_is_independent_of_the_device_session():
    lib = FakeLibusb0({"devices": [phone(capture=True, script=[{"in_hex": "55"}])]})
    h = HelperHarness(usb=UsbAccess(lambda: lib)).start()
    try:
        h.ready()
        rid, first = open_relay(h)
        wait_bytes(h, first["stream"], 1)
        h.call_op("usb.relay.close", {"relay": rid})
        assert h.wait_response(rid)["ok"]
    finally:
        h.close()


def test_devices_list_waits_for_a_udid():
    h = HelperHarness(mode="utility").start()
    try:
        h.handshake()
        udid = h.device.udid
        r = h.call_op("devices.list", {"network": False, "wait_for": udid, "wait_ms": 10000}, deadline_ms=15000)
        assert r["ok"] and r["result"]["found"] and r["result"]["waited_ms"] < 1000
        r = h.call_op("devices.list", {"network": False, "wait_for": "*", "wait_ms": 5000}, deadline_ms=15000)
        assert r["ok"] and r["result"]["found"]
        t = time.monotonic()
        r = h.call_op("devices.list", {"network": False, "wait_for": "00008110-FFFFFFFFFFFFFFFF", "wait_ms": 2000},
                      deadline_ms=10000)
        assert r["ok"] and r["result"]["found"] is False and 1.0 <= time.monotonic() - t < 4
    finally:
        h.close()


@pytest.mark.parametrize("read_size", [256 * 1024])
def test_relay_throughput_and_added_latency(read_size):
    """Bulk IN at the speed the pipe takes it: must sustain >= 40 MB/s; latency is completion -> written to pipe."""
    total = 256 * 1024 * 1024
    lib = FakeLibusb0({"devices": [phone(capture=True, script=[{"stream": {"bytes": total, "chunk": read_size}}])]})
    h = harness(lib)
    try:
        t0 = time.monotonic()
        rid, first = open_relay(h, read_size=read_size, reads=4)
        sid = first["stream"]
        h.discard.add(sid)
        wait_bytes(h, sid, total, timeout=60)
        took = time.monotonic() - t0
        st = h.call_op("session.status")["result"]["usb"]["relays"][0]
        mbps = total / took / 1e6
        print(f"\nrelay throughput: {mbps:.0f} MB/s end to end ({total >> 20} MiB in {took:.2f} s, "
              f"{st['in']['transfers']} transfers of {read_size >> 10} KiB); helper rate {st['in']['mb_per_s']} MB/s; "
              f"added latency p50 {st['latency_ms']['p50']} ms, p99 {st['latency_ms']['p99']} ms, "
              f"max {st['latency_ms']['max']} ms; blocked on the pipe {st['in']['blocked_ms']} ms")
        assert mbps >= 40
        h.call_op("usb.relay.close", {"relay": rid})
        assert h.wait_response(rid)["ok"]
    finally:
        h.close()


def test_relay_latency_at_40_mb_per_s():
    """Paced at about 40 MB/s (256 KiB every 6.5 ms), below what the pipe takes: no queueing in the helper.

    Paced against absolute times (at_ms), so a coarse sleep (15.6 ms timer ticks on Windows) does not lower the rate.
    """
    script = [x for i in range(300) for x in ({"at_ms": i * 6.5},
                                              {"stream": {"bytes": 256 * 1024, "chunk": 256 * 1024}})]
    lib = FakeLibusb0({"devices": [phone(capture=True, script=script)]})
    h = harness(lib)
    try:
        rid, first = open_relay(h)
        h.discard.add(first["stream"])
        wait_bytes(h, first["stream"], 300 * 256 * 1024, timeout=30)
        st = h.call_op("session.status")["result"]["usb"]["relays"][0]
        print(f"\n40 MB/s paced: helper rate {st['in']['mb_per_s']} MB/s; added latency p50 {st['latency_ms']['p50']} "
              f"ms, p99 {st['latency_ms']['p99']} ms, max {st['latency_ms']['max']} ms")
        # same process as the reading test client, so both share one interpreter lock: allow 2 ms here
        assert st["in"]["mb_per_s"] >= 30 and st["latency_ms"]["p50"] < 2.0
        h.call_op("usb.relay.close", {"relay": rid})
        assert h.wait_response(rid)["ok"]
    finally:
        h.close()


def test_relay_latency_when_idle():
    """Small transfers spaced out (like a mirroring session's control traffic): the helper adds < 1 ms."""
    script = [x for i in range(50) for x in ({"in_hex": f"{i:08x}" * 4}, {"delay_ms": 10})]
    lib = FakeLibusb0({"devices": [phone(capture=True, script=script)]})
    h = harness(lib)
    try:
        rid, first = open_relay(h)
        wait_bytes(h, first["stream"], 50 * 16)
        time.sleep(0.05)  # the last latency sample is taken just after the frame was written
        st = h.call_op("session.status")["result"]["usb"]["relays"][0]
        print(f"\nidle latency: p50 {st['latency_ms']['p50']} ms, p99 {st['latency_ms']['p99']} ms, "
              f"max {st['latency_ms']['max']} ms over {st['latency_ms']['count']} transfers")
        assert st["latency_ms"]["count"] == 50 and st["latency_ms"]["p50"] < 1.0
        h.call_op("usb.relay.close", {"relay": rid})
        assert h.wait_response(rid)["ok"]
    finally:
        h.close()
