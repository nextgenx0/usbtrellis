# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Security properties that can be checked without a device, and the public-API guard."""

import inspect
import logging
import os
import re
import subprocess
import sys

from conftest import touch

PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "usbtrellis")


def release_sources():
    for root, _dirs, files in os.walk(PKG):
        if os.sep + "testing" in root:
            continue
        for f in files:
            if f.endswith(".py"):
                path = os.path.join(root, f)
                with open(path, encoding="utf-8") as fh:
                    yield path, fh.read()


def test_spdx_headers_everywhere():
    base = os.path.dirname(PKG)
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".")
                   and d not in ("__pycache__", "build", "dist", "build-test", "dist-test", "release", "venv")]
        for f in files:
            if f.endswith((".py", ".spec", ".toml")):
                text = open(os.path.join(root, f), encoding="utf-8").read()
                assert "SPDX-License-Identifier: GPL-3.0-or-later" in text, f
                assert "Copyright (c) 2026 usbtrellis contributors" in text, f


def test_no_listening_sockets_in_helper_code():
    for path, text in release_sources():
        for pattern in (r"\.listen\(", r"\.bind\(", r"socket\.socket\(", r"start_server\(", r"create_server\("):
            assert not re.search(pattern, text), (path, pattern)


def test_never_autopair():
    text = open(os.path.join(PKG, "device", "pmd3.py"), encoding="utf-8").read()
    calls = re.findall(r"(create_using_usbmux|UserspaceRsdTunnel)\(([^)]*)\)", text)
    assert calls
    for name, args in calls:
        assert "autopair=False" in args, (name, args)
    assert not re.search(r"\.pair(_cu)?\(", text)  # never pairs
    # the only pairing is wifi.provision's explicit RemotePairing pair-setup over USB
    assert text.count("autopair=True") == 1
    body = text[text.index("async def provision_wifi"):]
    assert "autopair=True" in body[:body.index("\n    async def ", 10)]
    for forbidden in ("enable_developer_mode", "set_enable_wifi_connections(True)", "fetch_personalized_ddi",
                      "auto_mount_personalized"):
        assert forbidden not in text


def test_2_7_no_environment_reads():
    for path, text in release_sources():
        hits = re.findall(r"os\.environ|getenv\(", text)
        if path.endswith("cli.py"):
            assert len(hits) == 1 and "LOG_LEVEL_VARIABLE" in text
        else:
            assert not hits, path


def test_testing_package_refuses_frozen_builds():
    code = "import sys; sys.frozen = True\ntry:\n import usbtrellis.testing\nexcept ImportError:\n print('refused')"
    out = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(PKG), capture_output=True, text=True,
                         timeout=60)
    assert out.stdout.strip() == "refused"
    for path, text in release_sources():
        assert "usbtrellis.testing" not in text and "from .testing" not in text, path


def test_normal_session_makes_no_trust_wifi_or_process_calls(h, device):
    h.input("input.touch", {"contacts": [touch(0, "down")]}, 1)
    h.call_op("fs.list", {"path": ""})
    h.call_op("device.info")
    h.call_op("apps.list")
    kinds = {c[0] for c in device.calls}
    assert not kinds & {"wifi.set", "wifi.provision", "signal", "devmode.reveal", "ddi.mount", "power"}


def test_no_secrets_in_logs(h, device, caplog):
    secret = "S3cret-Paste-Text-ÄÖ"
    caplog.set_level(logging.DEBUG)
    device.clipboard = "clipboard-secret-123"
    h.call_op("text.enter", {"text": secret, "method": "paste", "restore_clipboard": True})
    h.call_op("text.enter", {"text": "TypedSecret", "method": "type"})
    device.fs.add_file("/f.txt", b"file-content-secret")
    r = h.call_op("fs.read", {"path": "f.txt"})
    h.wait_stream(r["result"]["stream"])
    for rec in caplog.records:
        msg = rec.getMessage()
        for s in (secret, "clipboard-secret-123", "TypedSecret", "file-content-secret"):
            assert s not in msg


def test_public_api_guard():
    """1.5: fail loudly if a pymobiledevice3 name this helper relies on disappears or changes shape."""
    from pymobiledevice3 import exceptions, lockdown, pair_records, usbmux
    from pymobiledevice3.lockdown_service_provider import LockdownServiceProvider
    from pymobiledevice3.remote.core_device import (
        app_service, device_info, display_service, hid_service, pasteboard_service,
    )
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.services import afc, crash_reports, installation_proxy, mobile_image_mounter, springboard
    from pymobiledevice3.services.amfi import AmfiService
    from pymobiledevice3.services.diagnostics import DiagnosticsService
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
    from pymobiledevice3.services.syslog import SyslogService

    U = hid_service.UniversalHIDServiceService
    for name in ("send_multitouch", "send_keyboard", "create_keyboard_service", "touchscreen_service_id",
                 "active_touchscreen_service_id"):
        assert hasattr(U, name), name
    assert hasattr(hid_service.IndigoHIDService, "send_button")
    assert (hid_service.HID_BUTTON_STATE_DOWN, hid_service.HID_BUTTON_STATE_UP) == (1, 2)
    assert hid_service.TOUCHSCREEN_CONTACT_COUNT_MAXIMUM == 5
    assert hid_service.TouchscreenContact._fields == ("identity", "x", "y", "touching")
    assert callable(hid_service.touch_session)
    assert display_service.MEDIA_IN_USE_ERROR_CODE == 9022
    assert "autopair" in inspect.signature(UserspaceRsdTunnel).parameters
    assert "remotepairing" in inspect.signature(UserspaceRsdTunnel).parameters
    assert "autopair" in inspect.signature(lockdown.create_using_usbmux).parameters
    assert hasattr(lockdown, "create_using_mobdev2") and hasattr(lockdown, "get_mobdev2_lockdowns")
    assert hasattr(usbmux, "list_devices") and hasattr(usbmux.MuxDevice, "matches_udid")
    assert hasattr(pair_records, "iter_remote_paired_identifiers")
    from pymobiledevice3.exceptions import RemotePairingCompletedError  # noqa: F401
    from pymobiledevice3.remote.tunnel_service import RemotePairingLockdownService
    assert hasattr(RemotePairingLockdownService, "create") and hasattr(RemotePairingLockdownService, "close")
    assert "autopair" in inspect.signature(RemotePairingLockdownService.connect).parameters
    for name in ("get_developer_mode_status", "get_enable_wifi_connections", "set_enable_wifi_connections",
                 "get_value"):
        assert hasattr(LockdownServiceProvider, name), name
    for name in ("stat", "listdir", "fopen", "fclose", "pread", "pwrite", "rename", "rm_single", "makedirs",
                 "set_file_time"):
        assert hasattr(afc.AfcService, name), name
    assert hasattr(crash_reports.CrashReportsManager, "flush")
    assert crash_reports.CrashReportsManager.RSD_COPY_MOBILE_NAME
    for name in ("browse", "uninstall", "send_package"):
        assert hasattr(installation_proxy.InstallationProxyService, name), name
    for name in ("list_apps", "launch_application", "list_processes", "send_signal_to_process"):
        assert hasattr(app_service.AppServiceService, name), name
    for name in ("get_display_info", "display_info_updates", "get_lockstate"):
        assert hasattr(device_info.DeviceInfoService, name), name
    assert callable(device_info.select_display) and callable(device_info.display_rotation)
    assert hasattr(pasteboard_service.PasteboardService, "set_text")
    assert hasattr(pasteboard_service.PasteboardService, "get_text")
    assert hasattr(springboard.SpringBoardServicesService, "get_interface_orientation")
    assert hasattr(mobile_image_mounter.MobileImageMounterService, "is_image_mounted")
    assert hasattr(mobile_image_mounter.PersonalizedImageMounter, "mount")
    assert hasattr(AmfiService, "reveal_developer_mode_option_in_ui")
    assert hasattr(DiagnosticsService, "restart") and hasattr(DiagnosticsService, "shutdown")
    assert hasattr(SyslogService, "watch")
    assert DvtProvider and hasattr(LocationSimulation, "set") and hasattr(LocationSimulation, "clear")
    for name in ("PasswordRequiredError", "NotPairedError", "PairingError", "DeveloperModeIsNotEnabledError",
                 "ConnectionFailedToUsbmuxdError", "DeviceNotFoundError", "NoDeviceConnectedError", "CoreDeviceError",
                 "AfcException", "AfcFileNotFoundError", "AppInstallError", "InvalidServiceError",
                 "ConnectionTerminatedError", "ConnectionFailedError", "MuxException"):
        assert isinstance(getattr(exceptions, name, None), type), name


def test_exception_mapping():
    from pymobiledevice3 import exceptions

    from usbtrellis.device.pmd3 import map_pmd3_exception

    assert map_pmd3_exception(exceptions.PasswordRequiredError()).needs_user == "unlock"
    assert map_pmd3_exception(exceptions.NotPairedError()).needs_user == "trust"
    assert map_pmd3_exception(exceptions.AfcFileNotFoundError("x", 8)).code == "fs.not_found"
    assert map_pmd3_exception(exceptions.AfcException("x", 16)).code == "fs.exists"
    assert map_pmd3_exception(exceptions.ConnectionTerminatedError()).code == "transport.lost"
    assert map_pmd3_exception(ValueError("x")).code == "internal"
