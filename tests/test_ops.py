# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Capability ops against fakes: text, info, apps, logs, location, Wi-Fi."""

import io
import json
import os
import time
import zipfile

from pymobiledevice3.remote.core_device.hid_service import ASCII_TO_HID

REVERSE = {v: k for k, v in ASCII_TO_HID.items()}
SHIFT, GUI, V = 0xE1, 0xE3, 0x19


def decode_typed(reports):
    """Rebuild text from key reports: a character is produced when its usage goes down."""
    out, prev = [], set()
    for r in reports:
        cur = set(r.payload)
        for u in cur - prev:
            if u == SHIFT:
                continue
            out.append(REVERSE[(u, SHIFT in cur)])
        prev = cur
    return "".join(out)


def keys_after(device, base):
    return [r for r in device.reports[base:] if r.kind == "keys"]


def test_text_type(h, device):
    base = len(device.reports)
    r = h.call_op("text.enter", {"text": "Hello, World! 123", "method": "type"})
    assert r["ok"] and r["result"]["method_used"] == "type"
    reps = keys_after(device, base)
    assert decode_typed(reps) == "Hello, World! 123"  # T-KEY-1 shape
    assert reps[-1].payload == ()  # nothing latched afterwards
    assert "Hello" not in json.dumps(r)


def test_text_type_rejects_non_ascii(h):
    r = h.call_op("text.enter", {"text": "abcé", "method": "type"})
    assert r["error"]["code"] == "proto.bad_args" and r["error"]["details"]["index"] == 3


def test_text_paste_with_restore(h, device):
    base = len(device.reports)
    text = "naïve – 日本語 – emoji 👍 – עברית"
    r = h.call_op("text.enter", {"text": text, "method": "auto", "restore_clipboard": True})
    assert r["ok"] and r["result"]["method_used"] == "paste" and r["result"]["restored"] is True
    assert device.clipboard == "previous clipboard"
    assert [k.payload for k in keys_after(device, base)] == [(GUI,), (V, GUI), (GUI,), ()]
    assert text not in json.dumps(h.messages)


def test_text_auto_types_short_ascii(h):
    assert h.call_op("text.enter", {"text": "ok"})["result"]["method_used"] == "type"


def test_device_info_sections(h, device):
    r = h.call_op("device.info")["result"]
    assert r["identity"]["available"] and r["battery"]["available"] and r["storage"]["available"]
    device.locked_values = True
    r = h.call_op("device.info")["result"]
    assert r["identity"]["available"]  # T-INFO-1: identity still returns on a locked phone
    assert r["battery"]["error"]["code"] == "device.locked" and r["storage"]["error"]["code"] == "device.locked"
    device.faults.set("info.identity", hang=True)
    r = h.call_op("device.info", deadline_ms=3000)
    assert r["ok"] and r["result"]["identity"]["error"]["code"] == "timeout" and r["result"]["lock"]["available"]


def test_display_info_and_events(h, device):
    r = h.call_op("display.info", {"subscribe": True})
    assert r["ok"] and r["result"]["interface_orientation"] == 1 and len(r["result"]["displays"]) == 2
    time.sleep(0.3)
    device.orientation = 3
    ev = h.wait_event("display", lambda d: d["interface_orientation"] == 3, timeout=2)
    assert ev["data"]["t"] >= 0
    assert h.helper.pipeline.orientation == 3
    h.call_op("display.info", {"subscribe": False})


def test_power_and_location(h, device):
    assert h.call_op("device.power", {"action": "restart"})["result"] == {"requested": "restart"}
    assert h.call_op("device.power", {"action": "explode"})["error"]["code"] == "proto.bad_args"
    assert h.call_op("location.set", {"latitude": 51.5, "longitude": -0.12})["ok"]
    assert device.location == (51.5, -0.12)
    assert h.call_op("location.set", {"latitude": 91, "longitude": 0})["error"]["code"] == "proto.bad_args"
    assert h.call_op("location.clear")["ok"] and device.location is None
    assert h.call_op("screen.start")["error"]["code"] == "unsupported"


def test_apps_list_launch_uninstall(h, device):
    r = h.call_op("apps.list")["result"]
    assert [a["bundle_id"] for a in r["apps"]] == ["com.example.app"]
    r = h.call_op("apps.list", {"system": True})["result"]
    assert r["count"] == 2
    assert h.call_op("apps.launch", {"bundle_id": "com.example.app"})["ok"]
    assert h.call_op("apps.launch", {"bundle_id": "com.none"})["error"]["code"] == "app.not_found"
    assert h.call_op("apps.uninstall", {"bundle_id": "com.example.app"})["ok"]
    assert h.call_op("apps.launch", {"bundle_id": "../x"})["error"]["code"] == "proto.bad_args"


def make_ipa(size_pad=0):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Payload/Example.app/Info.plist", b"plist")
        z.writestr("Payload/Example.app/pad", os.urandom(size_pad))
    return buf.getvalue()


def test_apps_install_stream_progress(h, device):
    ipa = make_ipa(3 * 1024 * 1024)
    rid = h.request("apps.install", {"stream": 501, "length": len(ipa)})
    h.write_stream(rid, 501, ipa)
    r = h.wait_response(rid, 10)
    assert r["ok"], r
    phases = {p.get("phase") for p in h.progress(rid)}
    assert {"receive", "upload", "install"} <= phases
    assert device.staged == set()


def test_apps_install_invalid_and_cancel(h, device):
    junk = b"not a zip" * 100
    rid = h.request("apps.install", {"stream": 502, "length": len(junk)})
    h.write_stream(rid, 502, junk)
    assert h.wait_response(rid)["error"]["code"] == "app.install_failed"
    device.install_step_s = 0.2
    ipa = make_ipa(1024)
    rid = h.request("apps.install", {"stream": 503, "length": len(ipa)})
    h.write_stream(rid, 503, ipa)
    h.wait_for(lambda m: m.get("re") == rid and m.get("progress", {}).get("phase") == "upload", 5)
    h.call_op("cancel", {"target": rid})
    assert h.wait_response(rid, 2)["error"]["code"] == "cancelled"
    time.sleep(0.2)
    assert device.staged == set()  # staged file removed after cancel


def test_apps_install_spool_rule(device, tmp_path):
    from usbtrellis.testing.harness import HelperHarness

    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "a.ipa").write_bytes(make_ipa())
    outside = tmp_path / "outside.ipa"
    outside.write_bytes(make_ipa())
    os.symlink(outside, spool / "link.ipa")
    with HelperHarness(device) as h:
        h.ready({"spool_dir": str(spool)})
        assert h.call_op("apps.install", {"path": str(spool / "a.ipa")})["ok"]
        for bad in (str(outside), str(spool / "link.ipa"), "relative.ipa", str(spool / ".." / "outside.ipa")):
            assert h.call_op("apps.install", {"path": bad})["error"]["code"] == "proto.bad_args", bad


def test_logs_batches_and_restart_with_gap(h, device):
    device.log_burst = 500
    device.log_interval = 0.05
    r = h.call_op("logs.start")
    assert r["ok"]
    time.sleep(0.5)
    batches = [e["data"] for e in h.events("log")]
    assert batches and all(len(b["lines"]) <= 200 for b in batches)
    seqs = [ln["seq"] for b in batches for ln in b["lines"]]
    assert seqs == sorted(seqs) and seqs[0] == 1
    h.call(device.drop_link)
    h.wait_state("ready", 3, epoch=2)
    gap = h.wait_event("log", lambda d: d.get("gap") is True, 3)
    assert gap
    assert h.call_op("logs.stop")["ok"]
    time.sleep(0.3)
    n = len(h.events("log"))
    time.sleep(0.3)
    assert len(h.events("log")) == n


def test_logs_filters(h, device):
    r = h.call_op("logs.start", {"process": "proc1", "contains": "line"})
    assert r["ok"]
    time.sleep(0.4)
    lines = [ln["text"] for e in h.events("log") for ln in e["data"]["lines"]]
    assert lines and all(" proc1[" in t for t in lines)
    assert h.call_op("logs.start", {"level": "loud"})["error"]["code"] == "proto.bad_args"


def test_wifi_ops_only_on_request(h, device):
    assert not [c for c in device.calls if c[0] == "wifi.set"]
    assert h.call_op("wifi.status")["result"]["wifi_sync"] is False
    r = h.call_op("wifi.enable", {"enabled": True})
    assert r["result"] == {"enabled": True, "changed": True}
    assert ("wifi.set", True) in device.calls
    assert not [c for c in device.calls if c[0] == "wifi.provision"]
    assert h.call_op("wifi.provision")["result"] == {"created": True}
    assert h.call_op("wifi.status")["result"]["remote_pairing_record"] is True
    assert h.call_op("wifi.provision")["result"] == {"created": False}
    device.transport = "wifi"
    assert h.call_op("wifi.provision")["error"]["code"] == "unsupported"


def test_session_status(h):
    r = h.call_op("session.status")["result"]
    assert r["session"]["state"] == "ready" and r["session"]["epoch"] == 1 and "lanes" in r
