# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Device implementation on top of the public pymobiledevice3 11.67.2 API.

Every class used here is a public pymobiledevice3 class or function; nothing private is touched. Items marked
``VERIFY ON DEVICE`` are written from the public documentation only and are covered by DEVICE_TEST_CHECKLIST.md.

Security notes: every lockdown connection and tunnel is created with ``autopair=False``;
the helper never writes pairing data and never opens listening sockets of its own. The only sockets
are the ones pymobiledevice3 opens inside the userspace tunnel and for mDNS discovery.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
import logging
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Optional, Sequence

from ..device.api import (
    Contact,
    DeviceCondition,
    DeviceListing,
    ProgressCb,
    RawStat,
)
from ..errors import HelperError

log = logging.getLogger(__name__)

MIN_USB_TUNNEL_VERSION = (17, 4)  # CoreDeviceProxy over lockdown (public UserspaceRsdTunnel docstring)
MEDIA_PREFIXES = ("/var/mobile/Media", "/private/var/mobile/Media")  # VERIFY ON DEVICE (link targets)
CRASH_PREFIXES = ("/var/mobile/Library/Logs/CrashReporter", "/private/var/mobile/Library/Logs/CrashReporter")
STAGING_DIR = "/PublicStaging"
UPLOAD_CHUNK = 1024 * 1024
TUNNEL_POLL_S = 0.5  # how often the tunnel's own teardown is checked (idle loss detected within 2 s)

# Every pymobiledevice3 module the adapter imports lazily. Importing them takes about a second of CPU, which must
# not run on the event loop (it would stall input and ping), so the connector imports them on a worker thread once,
# before its first device call.
_PMD3_MODULES = (
    "pymobiledevice3.exceptions",
    "pymobiledevice3.lockdown",
    "pymobiledevice3.pair_records",
    "pymobiledevice3.remote.core_device",
    "pymobiledevice3.remote.core_device.app_service",
    "pymobiledevice3.remote.core_device.device_info",
    "pymobiledevice3.remote.core_device.hid_service",
    "pymobiledevice3.remote.core_device.pasteboard_service",
    "pymobiledevice3.remote.tunnel_service",
    "pymobiledevice3.remote.userspace_tunnel",
    "pymobiledevice3.services.afc",
    "pymobiledevice3.services.amfi",
    "pymobiledevice3.services.diagnostics",
    "pymobiledevice3.services.dvt.instruments.dvt_provider",
    "pymobiledevice3.services.dvt.instruments.location_simulation",
    "pymobiledevice3.services.installation_proxy",
    "pymobiledevice3.services.mobile_image_mounter",
    "pymobiledevice3.services.springboard",
    "pymobiledevice3.services.syslog",
    "pymobiledevice3.usbmux",
)

# Optional modules: imported like the ones above, but a build may leave out what they need. The release bundle leaves
# out symbolicator-server (it declares no licence), which crash_reports pulls in through pycrashreport and
# apple_symbols.remote, so crash report ops answer "unsupported" there instead of failing at import.
_PMD3_OPTIONAL_MODULES = (
    "pymobiledevice3.services.crash_reports",
)
CRASH_REPORTS_UNAVAILABLE = ("crash reports are not available in this build: pymobiledevice3's crash report module "
                             "needs symbolicator-server, which is left out because it declares no licence")

_IFMT = {"S_IFREG": "file", "S_IFDIR": "dir", "S_IFLNK": "link"}

# AfcError values (public enum pymobiledevice3.services.afc.AfcError)
_AFC_CODES = {4: "fs.not_found", 8: "fs.not_found", 9: "fs.is_dir", 10: "fs.read_only", 16: "fs.exists",
              33: "fs.not_empty"}


def _version_tuple(text: str) -> tuple[int, ...]:
    out = []
    for part in str(text).split("."):
        try:
            out.append(int(part))
        except ValueError:
            break
    return tuple(out)


def map_pmd3_exception(exc: BaseException) -> HelperError:
    """Translate pymobiledevice3 exceptions to protocol error codes (by public class name)."""
    from pymobiledevice3 import exceptions as E  # noqa: PLC0415

    def isa(*names: str) -> bool:
        classes = tuple(c for c in (getattr(E, n, None) for n in names) if isinstance(c, type))
        return bool(classes) and isinstance(exc, classes)

    msg = f"{type(exc).__name__}: {exc}"[:300]
    if isinstance(exc, HelperError):
        return exc
    if isa("PasswordRequiredError"):
        return DeviceCondition("device.locked", "device is locked", needs_user="unlock")
    if isa("NotPairedError", "NotTrustedError", "PairingDialogResponsePendingError", "InvalidHostIDError",
           "UserDeniedPairingError", "FatalPairingError", "PairingError"):
        return DeviceCondition("device.not_trusted", "device does not trust this computer", needs_user="trust")
    if isa("DeveloperModeIsNotEnabledError"):
        return DeviceCondition("devmode.off", "Developer Mode is off", needs_user="devmode_off")
    if isa("ConnectionFailedToUsbmuxdError"):
        return DeviceCondition("transport.usbmux_unavailable", "Apple Mobile Device service is not reachable")
    if isa("DeviceNotFoundError", "NoDeviceConnectedError"):
        return DeviceCondition("device.not_found", "device not connected")
    if isa("CoreDeviceError") and getattr(exc, "code", None) == 9022:  # public MEDIA_IN_USE_ERROR_CODE
        return DeviceCondition("media.camera_in_use", "camera or microphone in use", needs_user="camera_in_use")
    if isa("AfcException"):
        code = _AFC_CODES.get(int(getattr(exc, "status", -1) or -1), "fs.io")
        if isa("AfcFileNotFoundError"):
            code = "fs.not_found"
        return HelperError(code, msg)
    if isa("AppInstallError"):
        low = str(exc).lower()
        if "notinstalled" in low or "not installed" in low or "not found" in low:
            return HelperError("app.not_found", msg)
        return HelperError("app.install_failed", msg)
    if isa("DeviceVersionNotSupportedError", "InvalidServiceError", "UnsupportedCommandError",
           "MessageNotSupportedError"):
        return HelperError("unsupported", msg)
    if isa("ConnectionFailedError", "ConnectionTerminatedError", "NotConnectedError", "StreamClosedError",
           "MuxException") or isinstance(exc, (ConnectionError, EOFError, BrokenPipeError)):
        return DeviceCondition("transport.lost", msg)
    if isinstance(exc, OSError):
        return DeviceCondition("transport.lost", msg)
    return HelperError("internal", msg)


# -- files ----------------------------------------------------------------------------------------------------
class AfcFileBackend:
    """FileBackend over ``pymobiledevice3.services.afc.AfcService`` (an entered async context)."""

    def __init__(self, afc: Any, *, read_only: bool, prefixes: tuple[str, ...]) -> None:
        self.afc = afc
        self.read_only = read_only
        self.root_prefixes = prefixes

    async def _call(self, coro: Any) -> Any:
        try:
            return await coro
        except HelperError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise map_pmd3_exception(exc) from exc

    async def stat(self, path: str) -> RawStat:
        d = await self._call(self.afc.stat(path))
        mtime = d.get("st_mtime")
        mtime_ns = int(mtime.timestamp() * 1_000_000) * 1000 if isinstance(mtime, _dt.datetime) else 0
        return RawStat(type=_IFMT.get(d.get("st_ifmt"), "other"), size=int(d.get("st_size", 0)), mtime_ns=mtime_ns,
                       link_target=d.get("LinkTarget"))

    async def listdir(self, path: str) -> list[str]:
        return list(await self._call(self.afc.listdir(path)))

    async def open(self, path: str, mode: str) -> Any:
        return await self._call(self.afc.fopen(path, "r" if mode == "r" else "w"))

    async def pread(self, handle: Any, size: int, offset: int) -> bytes:
        return await self._call(self.afc.pread(handle, size, offset))

    async def pwrite(self, handle: Any, data: bytes, offset: int) -> None:
        await self._call(self.afc.pwrite(handle, data, offset))

    async def close(self, handle: Any) -> None:
        await self._call(self.afc.fclose(handle))

    async def rename(self, src: str, dst: str) -> None:
        await self._call(self.afc.rename(src, dst))  # VERIFY ON DEVICE: replaces an existing file atomically

    async def remove(self, path: str) -> None:
        await self._call(self.afc.rm_single(path))

    async def mkdir(self, path: str) -> None:
        await self._call(self.afc.makedirs(path))

    async def set_mtime(self, path: str, mtime_ns: int) -> None:
        await self._call(self.afc.set_file_time(path, _dt.datetime.fromtimestamp(mtime_ns / 1e9)))

    async def aclose(self) -> None:
        await self.afc.aclose()


# -- input -----------------------------------------------------------------------------------------------------
class Pmd3Hid:
    """Touch/keyboard via UniversalHIDServiceService, buttons via IndigoHIDService (public hid_service)."""

    def __init__(self) -> None:
        self.stack = contextlib.AsyncExitStack()
        self.hid: Any = None
        self.indigo: Any = None
        self.touch_service_id = 257  # public DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
        self.keyboard_id: Optional[int] = None
        self.keyboard_available = False
        self.auth_gate = "not_used"

    @classmethod
    async def open(cls, rsd: Any, options: dict) -> "Pmd3Hid":
        from pymobiledevice3.remote.core_device import hid_service  # noqa: PLC0415

        self = cls()
        try:
            gate = options.get("auth_gate", "auto")
            if gate in ("auto", "always"):
                # VERIFY ON DEVICE: which iOS versions need the media session. "auto" opens it and falls
                # back to a plain HID connection if the device refuses for any reason other than camera use.
                try:
                    self.hid = await self.stack.enter_async_context(hid_service.touch_session(rsd))
                    self.auth_gate = "open"
                except Exception as exc:  # noqa: BLE001
                    mapped = map_pmd3_exception(exc)
                    if mapped.code == "media.camera_in_use" or gate == "always":
                        raise mapped from exc
                    log.info("media session for the HID gate not available (%s)", type(exc).__name__)
                    self.auth_gate = "failed"
            if self.hid is None:
                self.hid = await self.stack.enter_async_context(hid_service.UniversalHIDServiceService(rsd))
            self.indigo = await self.stack.enter_async_context(hid_service.IndigoHIDService(rsd))
            with contextlib.suppress(Exception):
                async with asyncio.timeout(3.0):
                    self.touch_service_id = await self.hid.active_touchscreen_service_id()
            try:
                async with asyncio.timeout(4.0):
                    self.keyboard_id = await self.hid.create_keyboard_service()  # includes the public settle
                self.keyboard_available = True
            except Exception as exc:  # noqa: BLE001 - keys become unavailable, touch still works
                log.info("virtual keyboard unavailable (%s)", type(exc).__name__)
        except BaseException:
            await self.aclose()
            raise
        return self

    async def send_touch(self, contacts: Sequence[Contact]) -> None:
        from pymobiledevice3.remote.core_device.hid_service import TouchscreenContact  # noqa: PLC0415

        await self.hid.send_multitouch([TouchscreenContact(c.identity, c.x, c.y, c.touching) for c in contacts],
                                       self.touch_service_id)

    async def send_keys(self, usages: Sequence[int]) -> None:
        await self.hid.send_keyboard(self.keyboard_id, usages)

    async def send_button(self, page: int, usage: int, state: int) -> None:
        await self.indigo.send_button(page, usage, state)

    async def retarget_touch(self, display_unique_id: Optional[str]) -> int:
        self.touch_service_id = await self.hid.touchscreen_service_id(display_unique_id)
        return self.touch_service_id

    async def aclose(self) -> None:
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.stack.aclose(), 2.0)


# -- apps, info, clipboard, location ---------------------------------------------------------------------------
def _app_entry(app: dict) -> dict:
    """Normalise an AppServiceService.list_apps item (field names: VERIFY ON DEVICE)."""
    return {
        "bundle_id": app.get("bundleIdentifier") or app.get("CFBundleIdentifier"),
        "name": app.get("name") or app.get("CFBundleDisplayName") or app.get("CFBundleName"),
        "version": app.get("bundleVersion") or app.get("version") or app.get("CFBundleShortVersionString"),
        "is_system": bool(app.get("isFirstParty", app.get("ApplicationType") == "System")),
        "is_developer_signed": bool(app.get("isDeveloperApp", False)),
        "is_hidden": bool(app.get("isHidden", False)),
        "is_app_clip": bool(app.get("isAppClip", False)),
    }


class Pmd3Apps:
    def __init__(self, rsd: Any) -> None:
        self.rsd = rsd

    async def list(self, *, include_system: bool, include_hidden: bool, include_app_clips: bool) -> list[dict]:
        from pymobiledevice3.remote.core_device.app_service import AppServiceService  # noqa: PLC0415

        try:
            async with AppServiceService(self.rsd) as svc:
                raw = await svc.list_apps(include_app_clips=include_app_clips, include_removable_apps=True,
                                          include_hidden_apps=include_hidden, include_internal_apps=include_system,
                                          include_default_apps=include_system)
        except Exception as exc:  # noqa: BLE001 - documented fallback: installation proxy browse
            log.info("app service listing failed (%s); using installation proxy", type(exc).__name__)
            from pymobiledevice3.services.installation_proxy import InstallationProxyService  # noqa: PLC0415

            async with InstallationProxyService(self.rsd) as ip:
                raw = await ip.browse(options={"ApplicationType": "Any" if include_system else "User"})
        apps = [_app_entry(a) for a in raw if isinstance(a, dict)]
        if not include_system:
            apps = [a for a in apps if not a["is_system"]]
        if any(not a["bundle_id"] for a in apps):
            raise HelperError("internal", "app list has entries without a bundle id")  # never silently truncate
        return apps

    async def launch(self, bundle_id: str, *, kill_existing: bool) -> dict:
        from pymobiledevice3.remote.core_device.app_service import AppServiceService  # noqa: PLC0415

        async with AppServiceService(self.rsd) as svc:
            reply = await svc.launch_application(bundle_id, kill_existing=kill_existing)
        pid = None
        if isinstance(reply, dict):
            pid = (reply.get("processToken") or {}).get("processIdentifier")
        return {"launched": True, "pid": pid}

    async def close(self, bundle_id: str) -> bool:
        from pymobiledevice3.remote.core_device.app_service import AppServiceService  # noqa: PLC0415

        async with AppServiceService(self.rsd) as svc:
            for proc in await svc.list_processes():  # field names: VERIFY ON DEVICE
                if proc.get("bundleIdentifier") == bundle_id and isinstance(proc.get("processIdentifier"), int):
                    await svc.send_signal_to_process(proc["processIdentifier"], 15)  # only the named app
                    return True
        return False

    async def uninstall(self, bundle_id: str) -> None:
        from pymobiledevice3.services.installation_proxy import InstallationProxyService  # noqa: PLC0415

        async with InstallationProxyService(self.rsd) as ip:
            await ip.uninstall(bundle_id)

    async def install(self, local_ipa: Path, progress: ProgressCb) -> None:
        from pymobiledevice3.services.afc import AfcService  # noqa: PLC0415
        from pymobiledevice3.services.installation_proxy import InstallationProxyService  # noqa: PLC0415

        size = local_ipa.stat().st_size
        remote = f"{STAGING_DIR}/usbtrellis-{uuid.uuid4().hex}.ipa"
        async with AfcService(self.rsd) as afc:
            with contextlib.suppress(Exception):
                await afc.makedirs(STAGING_DIR)
            try:
                handle = await afc.fopen(remote, "w")
                try:
                    sent = 0
                    with open(local_ipa, "rb") as fh:
                        while True:
                            chunk = await asyncio.to_thread(fh.read, UPLOAD_CHUNK)
                            if not chunk:
                                break
                            await afc.pwrite(handle, chunk, sent)
                            sent += len(chunk)
                            progress({"phase": "upload", "bytes": sent, "total": size})
                finally:
                    with contextlib.suppress(Exception):
                        await afc.fclose(handle)

                def on_progress(percent: Any, *args: Any) -> None:
                    progress({"phase": "install", "percent": percent})

                async with InstallationProxyService(self.rsd) as ip:
                    await ip.send_package("Install", {}, on_progress, remote)
            finally:
                with contextlib.suppress(BaseException):  # staged file removed after success, failure or cancel
                    await asyncio.wait_for(afc.rm_single(remote, force=True), 2.0)


def _normalise_displays(info: dict) -> dict:
    from pymobiledevice3.remote.core_device.device_info import display_rotation, select_display  # noqa: PLC0415

    active = select_display(info).get("displayId")
    out = []
    for d in info.get("displays", []):
        mode = d.get("currentMode") or {}
        out.append({
            "id": d.get("displayId"),
            "unique_id": d.get("uniqueId"),
            "active": d.get("displayId") == active,
            "external": bool(d.get("external", False)),
            "primary": bool(d.get("primary", False)),
            "mode_size": mode.get("size"),
            "native_size": d.get("nativeSize") or d.get("pixelSize"),  # field names: VERIFY ON DEVICE
            "scale": d.get("scale") or mode.get("scale"),
            "rotation_deg": display_rotation(d),
            "orientation": d.get("currentOrientation"),
        })
    return {"displays": out, "active": active}


class Pmd3Info:
    def __init__(self, rsd: Any, lockdown: Any) -> None:
        self.rsd = rsd
        self.lockdown = lockdown

    def _provider(self) -> Any:
        return self.lockdown if self.lockdown is not None else self.rsd

    async def identity(self) -> dict:
        v = await self._provider().get_value()
        keys = {"DeviceName": "name", "ProductType": "product_type", "ModelNumber": "model_number",
                "RegionInfo": "region", "ProductVersion": "ios_version", "BuildVersion": "build",
                "HardwareModel": "hardware_model", "CPUArchitecture": "cpu_architecture", "UniqueDeviceID": "udid",
                "SerialNumber": "serial_number", "WiFiAddress": "wifi_address",
                "BluetoothAddress": "bluetooth_address"}
        return {out: v.get(k) for k, out in keys.items()}

    async def battery(self) -> dict:
        v = await self._provider().get_value(domain="com.apple.mobile.battery")
        if not v:
            raise HelperError("device.locked", "battery domain not readable")
        return {"current_capacity": v.get("BatteryCurrentCapacity"), "charging": v.get("BatteryIsCharging"),
                "external_power": v.get("ExternalConnected", v.get("ExternalChargeCapable"))}

    async def storage(self) -> dict:
        v = await self._provider().get_value(domain="com.apple.disk_usage")
        if not v:
            raise HelperError("device.locked", "disk usage domain not readable")
        return {"total_bytes": v.get("TotalDiskCapacity"),
                "available_bytes": v.get("AmountDataAvailable", v.get("TotalDataAvailable"))}

    async def lock_state(self) -> dict:
        from pymobiledevice3.remote.core_device.device_info import DeviceInfoService  # noqa: PLC0415

        async with DeviceInfoService(self.rsd) as svc:
            return dict(await svc.get_lockstate())

    async def display_info(self) -> dict:
        from pymobiledevice3.remote.core_device.device_info import DeviceInfoService  # noqa: PLC0415

        async with DeviceInfoService(self.rsd) as svc:
            return _normalise_displays(await svc.get_display_info())

    async def interface_orientation(self) -> int:
        from pymobiledevice3.services.springboard import SpringBoardServicesService  # noqa: PLC0415

        async with SpringBoardServicesService(self.rsd) as sb:
            return int(await sb.get_interface_orientation())

    async def display_updates(self) -> AsyncIterator[dict]:
        from pymobiledevice3.remote.core_device.device_info import DeviceInfoService  # noqa: PLC0415

        async with DeviceInfoService(self.rsd) as svc:
            async for snap in svc.display_info_updates():
                yield _normalise_displays(snap)

    async def power(self, action: str) -> None:
        from pymobiledevice3.services.diagnostics import DiagnosticsService  # noqa: PLC0415

        async with DiagnosticsService(self.rsd) as diag:
            if action == "restart":
                await diag.restart()
            else:
                await diag.shutdown()


class Pmd3Clipboard:
    def __init__(self, rsd: Any) -> None:
        self.rsd = rsd

    async def get_text(self) -> Optional[str]:
        from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService  # noqa: PLC0415

        async with PasteboardService(self.rsd) as pb:
            return await pb.get_text()

    async def set_text(self, text: str) -> None:
        from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService  # noqa: PLC0415

        async with PasteboardService(self.rsd) as pb:
            await pb.set_text(text)


class Pmd3Location:
    """DVT LocationSimulation; the simulation lasts while its connection is open (VERIFY ON DEVICE)."""

    def __init__(self, rsd: Any) -> None:
        self.rsd = rsd
        self.stack: Optional[contextlib.AsyncExitStack] = None
        self.sim: Any = None

    async def set(self, latitude: float, longitude: float) -> None:
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider  # noqa: PLC0415
        from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation  # noqa: PLC0415

        if self.sim is None:
            stack = contextlib.AsyncExitStack()
            try:
                dvt = await stack.enter_async_context(DvtProvider(self.rsd))
                self.sim = await stack.enter_async_context(LocationSimulation(dvt))
            except BaseException:
                await stack.aclose()
                raise
            self.stack = stack
        await self.sim.set(latitude, longitude)

    async def clear(self) -> None:
        if self.sim is not None:
            with contextlib.suppress(Exception):
                await self.sim.clear()
        await self.aclose()

    async def aclose(self) -> None:
        stack, self.stack, self.sim = self.stack, None, None
        if stack is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(stack.aclose(), 2.0)


# -- link, lockdown, connector ----------------------------------------------------------------------------------
class Pmd3Link:
    def __init__(self, tunnel: Any, rsd: Any, lockdown: Any) -> None:
        self.tunnel = tunnel
        self.rsd = rsd
        self.lockdown = lockdown
        self.udid = rsd.udid
        self.product_version = rsd.product_version
        self._location = Pmd3Location(rsd)

    @property
    def closed(self) -> bool:
        return self.tunnel.rsd is None  # the tunnel clears it when its transport closes (public attribute)

    async def wait_closed(self) -> str:
        while not self.closed:
            await asyncio.sleep(TUNNEL_POLL_S)
        return "transport.lost"

    async def open_input(self, options: dict) -> Pmd3Hid:
        return await Pmd3Hid.open(self.rsd, options)

    async def open_files(self, root: str) -> AfcFileBackend:
        from pymobiledevice3.services.afc import AfcService  # noqa: PLC0415

        if root == "crash":
            afc = AfcService(self.rsd, service_name=_crash_reports_manager().RSD_COPY_MOBILE_NAME)
            await afc.__aenter__()
            return AfcFileBackend(afc, read_only=True, prefixes=CRASH_PREFIXES)
        afc = AfcService(self.rsd)
        await afc.__aenter__()
        return AfcFileBackend(afc, read_only=False, prefixes=MEDIA_PREFIXES)

    async def crash_flush(self) -> None:
        async with _crash_reports_manager()(self.rsd) as manager:
            await manager.flush()

    def apps(self) -> Pmd3Apps:
        return Pmd3Apps(self.rsd)

    def info(self) -> Pmd3Info:
        return Pmd3Info(self.rsd, self.lockdown)

    def clipboard(self) -> Pmd3Clipboard:
        return Pmd3Clipboard(self.rsd)

    def location(self) -> Pmd3Location:
        return self._location

    async def open_logs(self) -> AsyncIterator[Any]:
        from pymobiledevice3.services.syslog import SyslogService  # noqa: PLC0415

        svc = SyslogService(self.rsd)
        await svc.__aenter__()

        async def lines() -> AsyncIterator[Any]:
            try:
                async for line in svc.watch():
                    yield line
            finally:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(svc.close(), 1.0)

        return lines()

    async def aclose(self) -> None:
        await self._location.aclose()
        await self.tunnel.aclose()


class Pmd3Lockdown:
    def __init__(self, client: Any, udid: str, transport: str) -> None:
        self.client = client
        self.udid = client.udid
        self.requested = udid
        self.transport = transport
        self.product_version = client.product_version

    async def developer_mode(self) -> bool:
        return bool(await self.client.get_developer_mode_status())

    async def ddi_mounted(self) -> bool:
        from pymobiledevice3.services.mobile_image_mounter import MobileImageMounterService  # noqa: PLC0415

        image_type = "Personalized" if _version_tuple(self.product_version) >= (17,) else "Developer"
        async with MobileImageMounterService(self.client) as mounter:
            return await mounter.is_image_mounted(image_type)

    async def mount_ddi(self, image_dir: Path, progress: ProgressCb) -> None:
        """Personalized image supplied by the host. Contacts Apple's TSS server for the
        personalisation ticket when the device has none."""
        from pymobiledevice3.services.mobile_image_mounter import PersonalizedImageMounter  # noqa: PLC0415

        progress({"phase": "personalise_and_upload"})
        async with PersonalizedImageMounter(self.client) as mounter:
            await mounter.mount(image_dir / "Image.dmg", image_dir / "BuildManifest.plist",
                                image_dir / "Image.dmg.trustcache")
        progress({"phase": "verify"})
        if not await self.ddi_mounted():
            raise HelperError("ddi.mount_failed", "image is not listed as mounted after mounting")

    async def reveal_devmode(self) -> None:
        from pymobiledevice3.services.amfi import AmfiService  # noqa: PLC0415

        await AmfiService(self.client).reveal_developer_mode_option_in_ui()

    async def wifi_status(self) -> dict:
        from pymobiledevice3.pair_records import iter_remote_paired_identifiers  # noqa: PLC0415

        enabled = await self.client.get_enable_wifi_connections()
        records = await asyncio.to_thread(lambda: set(iter_remote_paired_identifiers()))
        return {"wifi_sync": bool(enabled), "remote_pairing_record": self.udid in records}

    async def set_wifi(self, enabled: bool) -> bool:
        before = bool(await self.client.get_enable_wifi_connections())
        if before != enabled:
            await self.client.set_enable_wifi_connections(enabled)
        after = bool(await self.client.get_enable_wifi_connections())
        if after != enabled:
            raise HelperError("internal", "device did not accept the Wi-Fi sync setting")
        return before != after

    async def provision_wifi(self) -> bool:
        """Create the RemotePairing record over USB (only on an explicit host request).

        Public flow: ``RemotePairingLockdownService`` over the trusted lockdown connection performs promptless
        pair-setup and writes the record where pymobiledevice3 keeps its RemotePairing records (the CLI's
        ``lockdown remotepairing --pair``). The device closes the channel when pairing completes. This is the only
        place in the helper that pairs. Returns whether a record was created. VERIFY ON DEVICE (T-WIFI-2).
        """
        from pymobiledevice3.exceptions import RemotePairingCompletedError  # noqa: PLC0415
        from pymobiledevice3.pair_records import iter_remote_paired_identifiers  # noqa: PLC0415
        from pymobiledevice3.remote.tunnel_service import RemotePairingLockdownService  # noqa: PLC0415

        if self.transport != "usb":
            raise HelperError("unsupported", "a wireless pairing can only be created over USB")
        if self.udid in await asyncio.to_thread(lambda: set(iter_remote_paired_identifiers())):
            return False
        service = await RemotePairingLockdownService.create(self.client)
        try:
            with contextlib.suppress(RemotePairingCompletedError):
                await service.connect(autopair=True)  # explicit pairing request (wifi.provision)
        finally:
            await service.close()
        if self.udid not in await asyncio.to_thread(lambda: set(iter_remote_paired_identifiers())):
            raise HelperError("internal", "no wireless pairing record after pairing")
        return True

    async def open_link(self) -> Pmd3Link:
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel  # noqa: PLC0415

        if self.transport == "usb":
            tunnel = UserspaceRsdTunnel(serial=self.udid, autopair=False, remotepairing_fallback=False)
        else:  # Wi-Fi: RemotePairing record required (VERIFY ON DEVICE)
            tunnel = UserspaceRsdTunnel(serial=self.udid, autopair=False, remotepairing=True)
        try:
            rsd = await tunnel.aopen()
        except BaseException:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(tunnel.aclose(), 2.0)
            raise
        return Pmd3Link(tunnel, rsd, self.client)

    async def aclose(self) -> None:
        await self.client.close()


def _import_all() -> None:
    import importlib  # noqa: PLC0415

    for name in _PMD3_MODULES:
        importlib.import_module(name)
    for name in _PMD3_OPTIONAL_MODULES:
        try:
            importlib.import_module(name)
        except ImportError as exc:
            log.info("optional module %s unavailable: %s", name, exc)


def _crash_reports_manager() -> Any:
    try:
        from pymobiledevice3.services.crash_reports import CrashReportsManager  # noqa: PLC0415
    except ImportError as exc:
        raise HelperError("unsupported", f"{CRASH_REPORTS_UNAVAILABLE} ({type(exc).__name__}: {exc})"[:300]) from exc
    return CrashReportsManager


class Pmd3Connector:
    def __init__(self) -> None:
        self._warm: Optional[asyncio.Future[None]] = None

    def map_exception(self, exc: BaseException) -> HelperError:
        return map_pmd3_exception(exc)

    async def warm_up(self) -> None:
        """Import pymobiledevice3 off the event loop (once); every device entry point awaits this first."""
        if self._warm is None:
            self._warm = asyncio.ensure_future(asyncio.to_thread(_import_all))
        await asyncio.shield(self._warm)

    async def lockdown(self, udid: str, transport: str) -> Pmd3Lockdown:
        await self.warm_up()
        from pymobiledevice3 import lockdown, usbmux  # noqa: PLC0415
        from pymobiledevice3.pair_records import iter_remote_paired_identifiers  # noqa: PLC0415

        try:
            devices = await usbmux.list_devices()
        except Exception as exc:  # noqa: BLE001
            if transport == "usb":
                raise DeviceCondition("transport.usbmux_unavailable", f"usbmux: {type(exc).__name__}") from exc
            devices = []
        wanted = "USB" if transport == "usb" else "Network"
        match = [d for d in devices if d.matches_udid(udid) and d.connection_type == wanted]
        client: Any = None
        if transport == "usb":
            if not match:
                # Unverified: whether usbmux keeps listing a phone that is in its screen-capture USB configuration.
                raise DeviceCondition("device.not_found", "device is not listed on USB")
            client = await lockdown.create_using_usbmux(serial=udid, autopair=False, connection_type="USB")
        else:
            records = await asyncio.to_thread(lambda: set(iter_remote_paired_identifiers()))
            if udid not in records:
                raise DeviceCondition("wifi.not_provisioned", "no wireless pairing for this device",
                                      needs_user="wifi_not_provisioned")
            if match:
                client = await lockdown.create_using_usbmux(serial=udid, autopair=False, connection_type="Network")
            else:
                try:
                    client = await lockdown.create_using_mobdev2(udid=udid, timeout=4.0)
                except Exception as exc:  # noqa: BLE001
                    raise DeviceCondition("wifi.not_discoverable", "device not found on the network",
                                          details={"cause": "no_answer"}) from exc
        try:
            if not getattr(client, "paired", False):
                raise DeviceCondition("device.not_trusted", "device does not trust this computer", needs_user="trust")
            if transport == "usb" and _version_tuple(client.product_version) < MIN_USB_TUNNEL_VERSION:
                raise DeviceCondition("device.unsupported_os", "USB control needs iOS 17.4 or later",
                                      permanent=True, details={"min": "17.4"})
            if transport == "wifi":
                enabled = await client.get_enable_wifi_connections()
                if not enabled:
                    raise DeviceCondition("wifi.not_enabled", "Wi-Fi sync is off", needs_user="wifi_not_enabled")
        except BaseException:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(client.close(), 1.0)
            raise
        return Pmd3Lockdown(client, udid, transport)

    async def list_devices(self, *, include_network: bool, per_device_timeout: float,
                           total_timeout: float) -> DeviceListing:
        await self.warm_up()
        from pymobiledevice3 import lockdown, usbmux  # noqa: PLC0415
        from pymobiledevice3.pair_records import iter_remote_paired_identifiers  # noqa: PLC0415

        result = DeviceListing()
        found: dict[str, dict] = {}
        try:
            remote_ids = await asyncio.to_thread(lambda: set(iter_remote_paired_identifiers()))
        except Exception:  # noqa: BLE001
            remote_ids = set()

        async def describe(serial: str, conn: str) -> None:
            entry = found.setdefault(serial, {"udid": serial, "connections": [], "trusted": None,
                                              "developer_mode": "unknown", "wifi_sync": "unknown",
                                              "remote_pairing_record": serial in remote_ids})
            entry["connections"].append(conn.lower())
            client = None
            try:
                async with asyncio.timeout(per_device_timeout):
                    client = await lockdown.create_using_usbmux(serial=serial, autopair=False, connection_type=conn)
                    values = getattr(client, "all_values", {}) or {}
                    entry.update({"name": values.get("DeviceName"), "model": values.get("ProductType"),
                                  "ios_version": values.get("ProductVersion"), "trusted": bool(client.paired),
                                  "wifi_mac": client.wifi_mac_address})
                    if client.paired:
                        entry["developer_mode"] = "on" if await client.get_developer_mode_status() else "off"
                        entry["wifi_sync"] = bool(await client.get_enable_wifi_connections())
            except TimeoutError:
                entry["partial"] = True
                result.partial = True
            except Exception as exc:  # noqa: BLE001
                mapped = map_pmd3_exception(exc)
                entry["error"] = mapped.code
                if mapped.code == "device.locked":
                    entry["locked"] = True
                if mapped.code == "device.not_trusted":
                    entry["trusted"] = False
            finally:
                if client is not None:
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(client.close(), 1.0)

        try:
            async with asyncio.timeout(total_timeout):
                try:
                    devices = await usbmux.list_devices()
                except Exception as exc:  # noqa: BLE001
                    devices = []
                    result.errors.append({"code": "transport.usbmux_unavailable", "message": type(exc).__name__})
                await asyncio.gather(*(describe(d.serial, d.connection_type) for d in devices))
                if include_network:
                    try:
                        async with asyncio.timeout(min(3.0, max(0.5, total_timeout / 2))):
                            async for _addr, client in lockdown.get_mobdev2_lockdowns(only_paired=True):
                                try:
                                    udid = client.udid
                                    entry = found.setdefault(udid, {"udid": udid, "connections": [],
                                                                    "remote_pairing_record": udid in remote_ids})
                                    if "network" not in entry["connections"]:
                                        entry["connections"].append("network")
                                    entry.setdefault("name", client.all_values.get("DeviceName"))
                                    entry["trusted"] = True
                                finally:
                                    with contextlib.suppress(BaseException):
                                        await asyncio.wait_for(client.close(), 1.0)
                    except TimeoutError:
                        pass  # browse window over
                    except OSError as exc:
                        cause = "port_in_use" if getattr(exc, "errno", None) in (98, 10048) else "no_interface"
                        result.errors.append({"code": "wifi.not_discoverable", "details": {"cause": cause}})
        except TimeoutError:
            result.partial = True
        result.devices = list(found.values())
        return result
