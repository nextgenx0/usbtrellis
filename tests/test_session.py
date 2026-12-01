# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Session lifecycle and recovery (start-up, recovery, shutdown, developer image states)."""

import json
import os
import plistlib
import subprocess
import sys
import time

from conftest import touch

from usbtrellis.session import SessionConfig
from usbtrellis.testing.fakes import FakeConnector, FakeDevice
from usbtrellis.testing.harness import HelperHarness

HELPER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def states(h):
    return [(e["data"]["state"], e["data"].get("phase"), e["data"].get("reason")) for e in h.events("state")]


def test_startup_sequence_and_ready_proof(device):
    with HelperHarness(device) as h:
        h.ready()
        seq = states(h)
        assert seq[0][0] == "starting"
        phases = [p for s, p, r in seq if s == "preparing"]
        assert phases == ["lockdown", "developer", "image", "tunnel", "services", "input"]
        ready = h.wait_state("ready")
        assert ready["epoch"] == 1 and "touch" in ready["capabilities"]["usable"]
        assert device.reports[0].kind == "touch" and device.reports[0].payload == ()  # all-released proof
        assert ready["took_ms"] >= 0


def test_startup_helper_share_is_small(device):
    """Helper-side start-up time with an instant fake device stays well under 300 ms."""
    with HelperHarness(device) as h:
        t0 = time.monotonic()
        h.handshake()
        h.wait_state("ready")
        assert time.monotonic() - t0 < 0.3


def test_waiting_device_then_ready(device):
    device.present = False
    with HelperHarness(device) as h:
        h.handshake()
        h.wait_state("waiting_device", reason="device.not_found")
        time.sleep(0.3)
        assert h.helper.session.state == "waiting_device"
        device.present = True
        h.wait_state("ready", 3)


def test_needs_user_unlock_clears_automatically(device):
    device.locked = True
    with HelperHarness(device) as h:
        h.handshake()
        h.wait_state("needs_user", reason="unlock")
        t = time.monotonic()
        device.locked = False
        h.wait_state("ready", 3)
        assert time.monotonic() - t < 3.0


def test_devmode_off_then_on(device):
    device.devmode = False
    with HelperHarness(device) as h:
        h.handshake()
        h.wait_state("needs_user", reason="devmode_off")
        assert h.call_op("devmode.reveal")["ok"]
        assert ("devmode.reveal", None) in device.calls
        device.devmode = True
        h.wait_state("ready", 3)


def test_ddi_required_invalid_then_mount(device, tmp_path):
    device.ddi = False
    with HelperHarness(device) as h:
        h.handshake()
        h.wait_state("needs_user", reason="ddi_required")
        bad = h.call_op("ddi.mount", {"dir": str(tmp_path)})
        assert bad["error"]["code"] == "ddi.invalid"
        assert not [c for c in device.calls if c[0] == "ddi.mount"]  # T-DDI-3: before any device call
        (tmp_path / "Image.dmg").write_bytes(b"dmg")
        (tmp_path / "Image.dmg.trustcache").write_bytes(b"tc")
        (tmp_path / "BuildManifest.plist").write_bytes(plistlib.dumps({"BuildIdentities": [{"x": 1}]}))
        r = h.call_op("ddi.mount", {"dir": str(tmp_path)})
        assert r["ok"], r
        h.wait_state("ready", 3)


def test_identity_mismatch_stops_without_input(device):
    device.identity = "00008110-FFFFFFFFFFFFFFFF"
    with HelperHarness(device, udid=device.udid) as h:
        h.handshake()
        st = h.wait_state("stopped")
        assert st["reason"] == "device.identity_mismatch"
        assert device.reports == [] and not [c for c in device.calls if c[0] == "open_input"]


def test_tunnel_identity_mismatch(device):
    device.link_udid = "00008110-EEEEEEEEEEEEEEEE"
    with HelperHarness(device) as h:
        h.handshake()
        assert h.wait_state("stopped")["reason"] == "device.identity_mismatch"
        assert device.reports == []


def test_reconnect_new_epoch_and_session_changed(h, device):
    device.fs.add_file("/slow.bin", b"x" * (4 * 1024 * 1024))
    device.fs.bytes_per_second = 1024 * 1024
    rid = h.request("fs.read", {"path": "slow.bin"})
    h.wait_for(lambda m: m.get("re") == rid and "progress" in m)
    h.call(device.drop_link)
    r = h.wait_response(rid, 3)
    assert r["error"]["code"] == "session.changed"
    h.wait_state("reconnecting", reason="transport.lost")
    h.wait_state("ready", 3, epoch=2)
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1, epoch=1)
    assert h.wait_event("input_rejected", lambda d: d["n"] == 1)["data"]["code"] == "session.stale_epoch"


def test_repeated_drops(h, device):
    for i in range(2, 12):
        h.call(device.drop_link)
        h.wait_state("ready", 3, epoch=i)
    assert h.call_op("ping")["ok"]


def test_hid_revoked_recovers(h, device):
    """The HID connection fails; input works again on the next epoch, nothing held."""
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    time.sleep(0.1)
    device.hid_revoked = True
    h.input("input.touch", {"contacts": [touch(0, "move", 0.6, 0.6)]}, 2)
    h.wait_state("reconnecting")
    device.hid_revoked = False
    t = time.monotonic()
    h.wait_state("ready", 3, epoch=2)
    assert time.monotonic() - t < 2.0
    assert device.reports[-2].payload == () or device.reports[-1].payload == ()


def test_bounded_steps_and_backoff(device):
    device.faults.set("lockdown", hang=True)
    cfg = SessionConfig(lockdown_timeout=0.3, backoff_first_s=0.05, backoff_cap_s=0.2, poll_s=0.2)
    with HelperHarness(device, session_config=cfg) as h:
        h.handshake()
        h.wait_state("waiting_device", reason="timeout")
        attempts = [e["data"].get("attempt") for e in h.events("state") if e["data"]["state"] == "waiting_device"]
        assert attempts
        device.faults.clear()
        h.wait_state("ready", 3)


def test_heartbeat_during_long_phase(device):
    device.tunnel_delay = 1.6
    cfg = SessionConfig(heartbeat_s=0.4, backoff_first_s=0.05, backoff_cap_s=0.2, poll_s=0.2)
    with HelperHarness(device, session_config=cfg) as h:
        h.handshake()
        h.wait_state("ready", 5)
        tunnel = [e["data"] for e in h.events("state") if e["data"].get("phase") == "tunnel"]
        assert len(tunnel) >= 2 and tunnel[-1]["took_ms"] > tunnel[0]["took_ms"]


def test_camera_in_use(device):
    device.camera_in_use = True
    with HelperHarness(device) as h:
        h.handshake()
        h.wait_state("needs_user", reason="camera_in_use")
        device.camera_in_use = False
        h.wait_state("ready", 3)


def test_utility_mode_listing_with_hung_device():
    dev = FakeDevice()
    conn = FakeConnector(dev, others=[{"udid": "HUNG-1", "hang": True}, {"udid": "OTHER-2", "trusted": False}])
    with HelperHarness(connector=conn, mode="utility") as h:
        h.handshake()
        t = time.monotonic()
        r = h.call_op("devices.list", deadline_ms=4000)
        assert r["ok"] and r["result"]["partial"] is True  # T-DISC-2
        assert {d["udid"] for d in r["result"]["devices"]} == {dev.udid, "HUNG-1", "OTHER-2"}
        assert time.monotonic() - t < 4.0
        assert h.call_op("fs.list")["error"]["code"] == "unsupported"


def _spawn(*extra):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "HOME")}
    return subprocess.Popen([sys.executable, "-m", "usbtrellis.testing.fake_main", "--protocol", "1", *extra],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            cwd=HELPER_DIR, env=env)


def _readline(p):
    return json.loads(p.stdout.readline())


def test_process_eof_shutdown_bounded():
    """stdin EOF -> exit within 3 s (helper process with fakes)."""
    p = _spawn("--udid", "00008110-000A1B2C3D4E5F60", "--transport", "usb")
    assert _readline(p)["ev"] == "hello"
    p.stdin.write(b'{"v":1,"id":"h","op":"session.hello","args":{"version":1}}\n')
    p.stdin.flush()
    while True:
        m = _readline(p)
        if m.get("ev") == "state" and m["data"]["state"] == "ready":
            break
    t = time.monotonic()
    p.stdin.close()
    assert p.wait(5) == 0
    assert time.monotonic() - t < 3.0


def test_process_unresponsive_device_shutdown_bounded():
    """Device never answers; closing stdin still ends the process quickly."""
    p = _spawn("--udid", "00008110-000A1B2C3D4E5F60", "--transport", "usb", "--fake-unresponsive")
    assert _readline(p)["ev"] == "hello"
    time.sleep(0.5)
    t = time.monotonic()
    p.stdin.close()
    p.wait(6)
    assert time.monotonic() - t < 3.0


def test_process_bad_command_line_and_protocol():
    p = subprocess.run([sys.executable, "-m", "usbtrellis", "--protocol", "1", "--udid", "x"], cwd=HELPER_DIR,
                       capture_output=True, timeout=30)
    assert p.returncode == 2
    p = subprocess.run([sys.executable, "-m", "usbtrellis", "--utility", "--protocol", "9"], cwd=HELPER_DIR,
                       capture_output=True, timeout=30)
    assert p.returncode == 3 and json.loads(p.stdout)["data"]["code"] == "proto.version_unsupported"
    p = subprocess.run([sys.executable, "-m", "usbtrellis", "--utility", "--protocol", "1", "--data-in", "987"],
                       cwd=HELPER_DIR, capture_output=True, timeout=30)
    assert p.returncode == 4


def test_utility_process_exits_on_eof():
    p = subprocess.Popen([sys.executable, "-m", "usbtrellis", "--utility", "--protocol", "1"], cwd=HELPER_DIR,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    hello = json.loads(p.stdout.readline())
    assert hello["ev"] == "hello" and hello["data"]["mode"] == "utility"
    t = time.monotonic()
    p.stdin.close()
    assert p.wait(6) == 0
    assert time.monotonic() - t < 3.0
