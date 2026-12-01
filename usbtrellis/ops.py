# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Op table and the handlers that are not file operations.

Final default deadlines are listed in PROTOCOL.md. ``kind = "progress"`` means the deadline is a no-progress
interval (an absolute cap may be given with ``cap_ms``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import plistlib
import stat as stat_module
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from . import fsops, logs
from .bulk import FLAG_END, FLAG_ERROR
from .clock import sleep_at_least
from .errors import HelperError, bad_args
from .inputpipe import KEY_LEFT_GUI, KEY_LEFT_SHIFT, KEY_V, InputRejected
from .usb.relay import norm_serial, op_usb_activate, op_usb_list, op_usb_relay

if TYPE_CHECKING:  # pragma: no cover
    from .lanes import Job
    from .server import Helper

MAX_TEXT_BYTES = 64 * 1024
TYPE_AUTO_MAX = 32
TYPE_REPORT_GAP_S = 0.008  # pause between typed key reports (verify on device)
PASTE_RESTORE_DELAY_S = 0.3  # time for the paste to land before the clipboard is restored (verify on device)
MAX_IPA = 4 * 1024 ** 3
IPA_WINDOW = 8 * 1024 * 1024
DDI_FILES = ("Image.dmg", "Image.dmg.trustcache", "BuildManifest.plist")


@dataclass
class OpSpec:
    name: str
    lane: str
    deadline_ms: int
    handler: Callable[["JobContext", dict], Awaitable[dict]]
    kind: str = "fixed"  # or "progress"
    requires: str = "ready"  # "none" | "lockdown" | "ready"
    utility: bool = False  # available in utility mode


class JobContext:
    def __init__(self, helper: "Helper", job: "Job") -> None:
        self.helper = helper
        self.job = job

    def link(self) -> Any:
        link = self.helper.current_link()
        if link is None:
            raise HelperError("session.not_ready", "device session is not ready")
        self.job.uses_device = True
        return link

    def progress(self, data: dict) -> None:
        self.job.touch()
        self.helper.send_progress(self.job.rid, data)

    def files_state(self) -> fsops.FilesState:
        return self.helper.files_state(self.link())

    def data_out(self) -> Any:
        if self.helper.data_out is None:
            raise HelperError("data.unavailable", "no data-out pipe")
        return self.helper.data_out

    def data_in(self) -> Any:
        if self.helper.data_in is None:
            raise HelperError("data.unavailable", "no data-in pipe")
        return self.helper.data_in


def _bool(args: dict, key: str, default: bool) -> bool:
    v = args.get(key, default)
    if not isinstance(v, bool):
        raise bad_args(f"{key} must be a boolean")
    return v


def _bundle(args: dict) -> str:
    v = args.get("bundle_id")
    if not isinstance(v, str) or not 0 < len(v) <= 255 or any(c in v for c in "/\\\x00"):
        raise bad_args("bundle_id must be a bundle identifier")
    return v


# -- text ------------------------------------------------------------------------------------------------------
def _ascii_table() -> dict[str, tuple[int, bool]]:
    # Public US-layout table from pymobiledevice3.
    from pymobiledevice3.remote.core_device.hid_service import ASCII_TO_HID  # noqa: PLC0415

    return ASCII_TO_HID


async def op_text_enter(ctx: JobContext, args: dict) -> dict:
    text = args.get("text")
    if not isinstance(text, str) or not text:
        raise bad_args("text must be a non-empty string")
    try:
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise bad_args("text is longer than 64 KiB")
    except UnicodeEncodeError as exc:
        raise bad_args("text is not valid Unicode") from exc
    method = args.get("method", "auto")
    if method not in ("auto", "type", "paste"):
        raise bad_args("method must be auto, type or paste")
    restore = _bool(args, "restore_clipboard", False)
    table = _ascii_table()
    if method == "auto":
        method = "type" if len(text) <= TYPE_AUTO_MAX and all(c in table for c in text) else "paste"
    if method == "type":
        bad = next((i for i, c in enumerate(text) if c not in table), None)
        if bad is not None:
            raise bad_args("character cannot be typed on a US layout", index=bad)
    link = ctx.link()
    pipe = ctx.helper.pipeline
    pipe.note("text", "accepted")
    applied = False
    try:
        if method == "type":
            for ch in text:
                usage, shift = table[ch]
                seq = [(KEY_LEFT_SHIFT,), (KEY_LEFT_SHIFT, usage), (KEY_LEFT_SHIFT,), ()] if shift else [(usage,), ()]
                for report in seq:
                    await pipe.send_keys_and_wait(tuple(sorted(report)))
                    await sleep_at_least(TYPE_REPORT_GAP_S)
            applied = True
            return {"method_used": "type", "chars": len(text), "focused": None}
        clip = link.clipboard()
        previous: Optional[str] = None
        if restore:
            previous = await clip.get_text()
        await clip.set_text(text)
        try:
            for report in [(KEY_LEFT_GUI,), (KEY_LEFT_GUI, KEY_V), (KEY_LEFT_GUI,), ()]:
                await pipe.send_keys_and_wait(tuple(sorted(report)))
                await sleep_at_least(TYPE_REPORT_GAP_S)
        finally:
            restored: Optional[bool] = None
            if restore:
                restored = False
                if previous is not None:
                    with contextlib.suppress(Exception):
                        await sleep_at_least(PASTE_RESTORE_DELAY_S)
                        await clip.set_text(previous)
                        restored = True
        applied = True
        return {"method_used": "paste", "chars": len(text), "restored": restored, "focused": None}
    except InputRejected as exc:
        raise HelperError(exc.code, exc.message) from exc
    finally:
        pipe.note("text", "applied" if applied else "failed")
        if pipe.keys_queued:  # never leave a typed key held (e.g. after a cancel)
            with contextlib.suppress(InputRejected):
                pipe.keys({"down": []}, None, None, count=False)


# -- info ------------------------------------------------------------------------------------------------------
async def _section(coro: Awaitable[dict], timeout: float, map_exc: Callable[[BaseException], HelperError]) -> dict:
    try:
        async with asyncio.timeout(timeout):
            return {"available": True, "values": await coro}
    except TimeoutError:
        return {"available": False, "error": HelperError("timeout", "section timed out").to_wire()}
    except HelperError as exc:
        return {"available": False, "error": exc.to_wire()}
    except Exception as exc:  # noqa: BLE001 - one section failing never fails the others
        return {"available": False, "error": map_exc(exc).to_wire()}


async def op_device_info(ctx: JobContext, args: dict) -> dict:
    info = ctx.link().info()
    m = ctx.helper.map_exception
    per = max(1.0, ctx.job.deadline_s / 2)
    identity, battery, storage, lock = await asyncio.gather(
        _section(info.identity(), per, m), _section(info.battery(), per, m),
        _section(info.storage(), per, m), _section(info.lock_state(), per, m))
    return {"identity": identity, "battery": battery, "storage": storage, "lock": lock}


async def op_display_info(ctx: JobContext, args: dict) -> dict:
    subscribe = args.get("subscribe")
    if subscribe is not None and not isinstance(subscribe, bool):
        raise bad_args("subscribe must be a boolean")
    info = ctx.link().info()
    displays = await info.display_info()
    try:
        orientation: Optional[int] = await info.interface_orientation()
        ctx.helper.pipeline.orientation = orientation or 1
    except Exception:  # noqa: BLE001 - optional
        orientation = None
    if subscribe is True:
        ctx.helper.display_watch(True)
    elif subscribe is False:
        ctx.helper.display_watch(False)
    return {"displays": displays.get("displays", []), "active": displays.get("active"),
            "interface_orientation": orientation, "subscribed": ctx.helper.display_subscribed}


async def op_device_power(ctx: JobContext, args: dict) -> dict:
    action = args.get("action")
    if action not in ("restart", "shutdown"):
        raise bad_args("action must be restart or shutdown")
    await ctx.link().info().power(action)
    return {"requested": action}


async def op_location_set(ctx: JobContext, args: dict) -> dict:
    lat, lon = args.get("latitude"), args.get("longitude")
    for v, lim, name in ((lat, 90.0, "latitude"), (lon, 180.0, "longitude")):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not -lim <= v <= lim:
            raise bad_args(f"{name} out of range")
    await ctx.link().location().set(float(lat), float(lon))
    return {"set": True}


async def op_location_clear(ctx: JobContext, args: dict) -> dict:
    await ctx.link().location().clear()
    return {"cleared": True}


async def op_unsupported(ctx: JobContext, args: dict) -> dict:
    raise HelperError("unsupported", f"{ctx.job.spec.name} is not implemented in this helper version")


# -- apps ------------------------------------------------------------------------------------------------------
async def op_apps_list(ctx: JobContext, args: dict) -> dict:
    apps = await ctx.link().apps().list(include_system=_bool(args, "system", False),
                                        include_hidden=_bool(args, "hidden", False),
                                        include_app_clips=_bool(args, "app_clips", False))
    return {"apps": apps, "count": len(apps)}


async def op_apps_launch(ctx: JobContext, args: dict) -> dict:
    return await ctx.link().apps().launch(_bundle(args), kill_existing=_bool(args, "kill_existing", False))


async def op_apps_close(ctx: JobContext, args: dict) -> dict:
    closed = await ctx.link().apps().close(_bundle(args))
    return {"closed": closed}


async def op_apps_uninstall(ctx: JobContext, args: dict) -> dict:
    await ctx.link().apps().uninstall(_bundle(args))
    return {"uninstalled": True}


def validate_ipa(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as z:
            ok = any(n.startswith("Payload/") and ".app/" in n[len("Payload/"):] for n in z.namelist())
    except (zipfile.BadZipFile, OSError) as exc:
        raise HelperError("app.install_failed", "package is not a valid zip archive") from exc
    if not ok:
        raise HelperError("app.install_failed", "package has no Payload/*.app")


def spool_path(helper: "Helper", value: Any) -> Path:
    """A host path is accepted only inside the declared spool directory, resolved (no reparse escapes)."""
    if helper.spool_dir is None:
        raise bad_args("no spool directory was declared in session.hello")
    if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
        raise bad_args("path must be an absolute path")
    real = Path(os.path.realpath(value))
    spool = Path(os.path.realpath(helper.spool_dir))
    if os.path.commonpath([str(real), str(spool)]) != str(spool) or real == spool:
        raise bad_args("path is outside the spool directory")
    if real.suffix.lower() != ".ipa":
        raise bad_args("path must name a .ipa file")
    try:
        st = os.stat(real)
    except OSError as exc:
        raise bad_args("path does not exist") from exc
    if not stat_module.S_ISREG(st.st_mode):
        raise bad_args("path is not a regular file")
    return real


async def receive_to_file(ctx: JobContext, sid: int, total: int, want_sha: Optional[str], dest: Path) -> str:
    data_in = ctx.data_in()
    stream = data_in.open_stream(sid, total)
    sha = hashlib.sha256()
    received = 0
    try:
        with open(dest, "wb") as out:
            ctx.progress({"stream": sid, "credit": stream.grant(IPA_WINDOW), "phase": "receive"})
            while True:
                flags, _off, payload = await stream.read()
                if flags & FLAG_ERROR:
                    code = payload.decode("utf-8", "replace")[:64]
                    if code in ("data.flow_violation", "data.unavailable"):
                        raise HelperError(code, "bulk stream failed")
                    raise HelperError("cancelled", "host aborted the stream")
                if payload:
                    if received + len(payload) > total:
                        raise HelperError("data.length_mismatch", "more bytes than declared")
                    out.write(payload)
                    sha.update(payload)
                    received += len(payload)
                    if stream.granted < total and stream.granted - received < IPA_WINDOW // 2:
                        ctx.progress({"stream": sid, "credit": stream.grant(IPA_WINDOW), "bytes": received,
                                      "phase": "receive"})
                if flags & FLAG_END:
                    break
    finally:
        data_in.close_stream(sid)
    if received != total:
        raise HelperError("data.length_mismatch", "fewer bytes than declared")
    digest = sha.hexdigest()
    if want_sha is not None and digest != want_sha.lower():
        raise HelperError("data.hash_mismatch", "SHA-256 of the package does not match")
    return digest


async def op_apps_install(ctx: JobContext, args: dict) -> dict:
    link = ctx.link()
    local: Optional[Path] = None
    owned = False
    try:
        if args.get("path") is not None:
            local = spool_path(ctx.helper, args.get("path"))
        else:
            sid = args.get("stream")
            total = args.get("length")
            if not isinstance(sid, int) or isinstance(sid, bool) or not 0 < sid <= 0xFFFFFFFF:
                raise bad_args("stream is required (or a spool path)")
            if not isinstance(total, int) or isinstance(total, bool) or not 0 < total <= MAX_IPA:
                raise bad_args("length must be 1..4 GiB")
            want = args.get("sha256")
            if want is not None and (not isinstance(want, str) or len(want) != 64):
                raise bad_args("sha256 must be 64 hex characters")
            fd, name = tempfile.mkstemp(prefix="usbtrellis-", suffix=".ipa")
            os.close(fd)
            local, owned = Path(name), True
            await receive_to_file(ctx, sid, total, want, local)
        await asyncio.to_thread(validate_ipa, local)
        last = [0.0]

        def progress(data: dict) -> None:
            now = time.monotonic()
            ctx.job.touch()
            if now - last[0] >= 0.25 or data.get("percent") == 100:
                last[0] = now
                ctx.progress(data)

        await link.apps().install(local, progress)
        return {"installed": True}
    finally:
        if owned and local is not None:
            with contextlib.suppress(OSError):
                local.unlink()


# -- logs -------------------------------------------------------------------------------------------------------
async def op_logs_start(ctx: JobContext, args: dict) -> dict:
    filters = logs.parse_filters(args)
    sid = await ctx.helper.logs.start(ctx.link(), filters)
    return {"stream": sid}


async def op_logs_stop(ctx: JobContext, args: dict) -> dict:
    await ctx.helper.logs.stop()
    return {"stopped": True}


# -- control lane (queued) --------------------------------------------------------------------------------------
async def op_devices_list(ctx: JobContext, args: dict) -> dict:
    include_network = _bool(args, "network", True)
    wait_for = args.get("wait_for")
    if wait_for is not None and (not isinstance(wait_for, str) or not 0 < len(wait_for) <= 64):
        raise bad_args("wait_for must be a UDID or *", field="wait_for")
    wait_ms = args.get("wait_ms", 0)
    if not isinstance(wait_ms, int) or isinstance(wait_ms, bool) or not 0 <= wait_ms <= 60_000:
        raise bad_args("wait_ms must be an integer 0..60000", field="wait_ms")
    t0 = time.monotonic()
    end = t0 + wait_ms / 1000
    while True:
        total = max(1.0, ctx.job.time_left() - 0.5)
        listing = await ctx.helper.connector.list_devices(include_network=include_network,
                                                          per_device_timeout=min(2.5, total), total_timeout=total)
        result = {"devices": listing.devices, "partial": listing.partial, "errors": listing.errors}
        if wait_for is None:
            return result
        found = any(wait_for == "*" or norm_serial(str(d.get("udid", ""))) == norm_serial(wait_for)
                    for d in listing.devices)
        if found or time.monotonic() + 1.0 > end or ctx.job.time_left() < 3.0:
            return {**result, "found": found, "waited_ms": int((time.monotonic() - t0) * 1000)}
        await asyncio.sleep(1.0)


async def op_wifi_status(ctx: JobContext, args: dict) -> dict:
    async with ctx.helper.session.lockdown_use() as lk:
        return await lk.wifi_status()


async def op_wifi_enable(ctx: JobContext, args: dict) -> dict:
    enabled = _bool(args, "enabled", True)
    async with ctx.helper.session.lockdown_use() as lk:
        changed = await lk.set_wifi(enabled)
    return {"enabled": enabled, "changed": changed}


async def op_wifi_provision(ctx: JobContext, args: dict) -> dict:
    async with ctx.helper.session.lockdown_use() as lk:
        created = await lk.provision_wifi()
    return {"created": created}


async def op_devmode_reveal(ctx: JobContext, args: dict) -> dict:
    async with ctx.helper.session.lockdown_use() as lk:
        await lk.reveal_devmode()
    return {"revealed": True}


async def op_ddi_status(ctx: JobContext, args: dict) -> dict:
    async with ctx.helper.session.lockdown_use() as lk:
        mounted, devmode = await asyncio.gather(lk.ddi_mounted(), lk.developer_mode())
    return {"mounted": mounted, "developer_mode": devmode}


def validate_ddi_dir(value: Any) -> Path:
    """T-DDI-3: check the host-named image folder before any device call."""
    if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
        raise HelperError("ddi.invalid", "image directory must be an absolute path")
    base = Path(value)
    if not base.is_dir():
        raise HelperError("ddi.invalid", "image directory does not exist")
    for name in DDI_FILES:
        p = base / name
        try:
            st = os.lstat(p)
        except OSError as exc:
            raise HelperError("ddi.invalid", f"missing {name}") from exc
        if not stat_module.S_ISREG(st.st_mode) or st.st_size == 0:
            raise HelperError("ddi.invalid", f"{name} is not a non-empty regular file")
    try:
        manifest = plistlib.loads((base / "BuildManifest.plist").read_bytes())
    except Exception as exc:  # noqa: BLE001
        raise HelperError("ddi.invalid", "BuildManifest.plist is not a property list") from exc
    if not isinstance(manifest, dict) or not manifest.get("BuildIdentities"):
        raise HelperError("ddi.invalid", "BuildManifest.plist has no BuildIdentities")
    return base


async def op_ddi_mount(ctx: JobContext, args: dict) -> dict:
    base = validate_ddi_dir(args.get("dir"))
    ctx.progress({"phase": "verify"})
    async with ctx.helper.session.lockdown_use() as lk:
        try:
            await lk.mount_ddi(base, ctx.progress)
        except HelperError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HelperError("ddi.mount_failed", f"mount failed: {type(exc).__name__}: {exc}") from exc
    ctx.helper.session.wake()
    return {"mounted": True}


OPS: dict[str, OpSpec] = {}


def _add(*specs: OpSpec) -> None:
    for s in specs:
        OPS[s.name] = s


_add(
    OpSpec("text.enter", "text", 15_000, op_text_enter),
    OpSpec("display.info", "info", 5_000, op_display_info),
    OpSpec("device.info", "info", 10_000, op_device_info),
    OpSpec("device.power", "info", 10_000, op_device_power),
    OpSpec("location.set", "info", 10_000, op_location_set),
    OpSpec("location.clear", "info", 10_000, op_location_clear),
    OpSpec("screen.start", "info", 15_000, op_unsupported),
    OpSpec("screen.stop", "info", 15_000, op_unsupported),
    OpSpec("apps.list", "apps", 30_000, op_apps_list),
    OpSpec("apps.launch", "apps", 30_000, op_apps_launch),
    OpSpec("apps.close", "apps", 30_000, op_apps_close),
    OpSpec("apps.uninstall", "apps", 30_000, op_apps_uninstall),
    OpSpec("apps.install", "apps", 60_000, op_apps_install, kind="progress"),
    OpSpec("fs.list", "files", 30_000, fsops.op_list),
    OpSpec("fs.stat", "files", 30_000, fsops.op_stat),
    OpSpec("fs.mkdir", "files", 30_000, fsops.op_mkdir),
    OpSpec("fs.move", "files", 30_000, fsops.op_move),
    OpSpec("fs.delete", "files", 30_000, fsops.op_delete, kind="progress"),
    OpSpec("fs.read", "files", 30_000, fsops.op_read, kind="progress"),
    OpSpec("fs.write", "files", 30_000, fsops.op_write, kind="progress"),
    OpSpec("crash.collect", "files", 30_000, fsops.op_crash_collect),
    OpSpec("logs.start", "logs", 10_000, op_logs_start),
    OpSpec("logs.stop", "logs", 10_000, op_logs_stop, requires="none"),
    OpSpec("wifi.status", "control", 30_000, op_wifi_status, requires="lockdown"),
    OpSpec("wifi.enable", "control", 30_000, op_wifi_enable, requires="lockdown"),
    OpSpec("wifi.provision", "control", 30_000, op_wifi_provision, requires="lockdown"),
    OpSpec("devmode.reveal", "control", 10_000, op_devmode_reveal, requires="lockdown"),
    OpSpec("ddi.status", "control", 60_000, op_ddi_status, kind="progress", requires="lockdown"),
    OpSpec("ddi.mount", "control", 60_000, op_ddi_mount, kind="progress", requires="lockdown"),
    OpSpec("devices.list", "control", 10_000, op_devices_list, requires="none", utility=True),
    OpSpec("usb.list", "usb", 20_000, op_usb_list, requires="none", utility=True),
    OpSpec("usb.activate", "usb", 45_000, op_usb_activate, requires="none", utility=True),
    OpSpec("usb.relay", "relay", 6 * 3600 * 1000, op_usb_relay, requires="none", utility=True),
)

# Answered on the reader path itself (never queued): see server.Helper.
INLINE_OPS = {"session.hello": 2_000, "session.status": 2_000, "ping": 2_000, "cancel": 2_000, "usb.relay.close": 2_000}
CLOSE_OP = "session.close"
