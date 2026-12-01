# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""The real pymobiledevice3 backend on a machine without any device or usbmux service."""

import asyncio
import json
import os
import subprocess
import sys
import time

from usbtrellis.device.api import DeviceCondition
from usbtrellis.device.pmd3 import Pmd3Connector

HELPER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_lockdown_without_usbmux_is_a_transient_condition():
    async def run():
        try:
            await asyncio.wait_for(Pmd3Connector().lockdown("00008110-000A1B2C3D4E5F60", "usb"), 10)
        except DeviceCondition as exc:
            return exc
        return None

    exc = asyncio.run(run())
    assert exc is not None and not exc.permanent
    assert exc.code in ("transport.usbmux_unavailable", "device.not_found")


def test_list_devices_without_usbmux():
    listing = asyncio.run(Pmd3Connector().list_devices(include_network=False, per_device_timeout=1,
                                                       total_timeout=3))
    assert listing.devices == [] or all("udid" in d for d in listing.devices)


def test_real_cli_reports_waiting_device():
    env = {k: v for k, v in os.environ.items() if k.upper() in ("PATH", "HOME", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA")}
    p = subprocess.Popen([sys.executable, "-m", "usbtrellis", "--udid", "00008110-000A1B2C3D4E5F60",
                          "--transport", "usb", "--protocol", "1"], cwd=HELPER_DIR, env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    hello = json.loads(p.stdout.readline())
    assert hello["ev"] == "hello" and hello["data"]["pymobiledevice3"] == "11.67.2"
    # the session starts its first device attempt on hello; pymobiledevice3 imports must not stall the loop
    p.stdin.write(b'{"v":1,"id":"h","op":"session.hello","args":{"version":1}}\n')
    p.stdin.flush()
    time.sleep(0.05)
    p.stdin.write(b'{"v":1,"id":"p","op":"ping","args":{}}\n')
    p.stdin.flush()
    t_ping = time.monotonic()
    seen = None
    ping_ms = None
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        m = json.loads(p.stdout.readline())
        if m.get("re") == "p":
            ping_ms = (time.monotonic() - t_ping) * 1000
        if m.get("ev") == "state" and m["data"]["state"] == "waiting_device" and "reason" in m["data"]:
            seen = m["data"]
        if seen is not None and ping_ms is not None:
            break
    assert ping_ms is not None and ping_ms < 250, ping_ms  # about 470 ms when the imports ran on the loop
    t = time.monotonic()
    p.stdin.close()
    assert p.wait(6) == 0 and time.monotonic() - t < 3.0
    assert seen is not None and seen["reason"] in ("transport.usbmux_unavailable", "device.not_found")


def test_every_lazy_pmd3_import_is_warmed_off_the_loop():
    import importlib
    import re

    from usbtrellis.device import pmd3

    text = open(pmd3.__file__, encoding="utf-8").read()
    lazy = set(re.findall(r"from (pymobiledevice3\.[\w.]+) import", text))
    lazy |= {f"pymobiledevice3.{m.strip()}" for group in re.findall(r"from pymobiledevice3 import ([\w, ]+)", text)
             for m in group.split(",") if m.strip() != "exceptions as E"}
    assert lazy <= set(pmd3._PMD3_MODULES) | set(pmd3._PMD3_OPTIONAL_MODULES) | {"pymobiledevice3.exceptions"}
    for name in pmd3._PMD3_MODULES + pmd3._PMD3_OPTIONAL_MODULES:
        importlib.import_module(name)


_WITHOUT_SYMBOLICATOR = """
import asyncio, sys
sys.modules["symbolicator_server"] = None  # as in the release bundle, which leaves it out
from usbtrellis.device import pmd3
from usbtrellis.errors import HelperError
pmd3._import_all()  # the required modules still import
assert not any(m.startswith("symbolicator_server") and sys.modules[m] for m in sys.modules)
try:
    pmd3._crash_reports_manager()
except HelperError as exc:
    assert exc.code == "unsupported" and "symbolicator-server" in exc.message, exc.message
else:
    raise AssertionError("crash reports should be unavailable")
link = pmd3.Pmd3Link.__new__(pmd3.Pmd3Link)
link.rsd = None
for coro in (link.crash_flush(), link.open_files("crash")):
    try:
        asyncio.run(coro)
    except HelperError as exc:
        assert exc.code == "unsupported", exc.code
    else:
        raise AssertionError("expected unsupported")
print("ok")
"""


def test_without_symbolicator_server_crash_ops_are_unsupported():
    """The release bundle leaves out symbolicator-server; the helper must still import and say why."""
    r = subprocess.run([sys.executable, "-c", _WITHOUT_SYMBOLICATOR], cwd=HELPER_DIR, capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0 and r.stdout.strip().endswith("ok"), r.stdout + r.stderr
