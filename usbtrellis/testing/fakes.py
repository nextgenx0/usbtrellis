# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Fake device layer implementing the interfaces in ``device/api.py``.

Every fake records what it was asked to do and supports fault injection: delay, never answer, error, disconnect.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Optional, Sequence

from ..device.api import BUTTON_DOWN, Contact, DeviceCondition, DeviceListing, ProgressCb, RawStat
from ..errors import HelperError


class Faults:
    """Per-method fault injection: ``delay`` seconds, ``hang`` forever, ``error`` code, ``disconnect``."""

    def __init__(self) -> None:
        self.rules: dict[str, dict[str, Any]] = {}

    def set(self, method: str, **rule: Any) -> None:
        self.rules[method] = rule

    def clear(self, method: Optional[str] = None) -> None:
        if method is None:
            self.rules.clear()
        else:
            self.rules.pop(method, None)

    async def apply(self, method: str, link: Optional["FakeLink"] = None) -> None:
        rule = self.rules.get(method) or self.rules.get("*")
        if not rule:
            return
        if rule.get("delay"):
            await asyncio.sleep(rule["delay"])
        if rule.get("hang"):
            await asyncio.Event().wait()
        if rule.get("disconnect") and link is not None:
            link.drop()
            raise ConnectionResetError("fake disconnect")
        if rule.get("error"):
            raise HelperError(rule["error"], f"injected {rule['error']}")


# -- HID ---------------------------------------------------------------------------------------------------------
@dataclass
class Report:
    t_ns: int
    kind: str
    payload: Any


class FakeHid:
    def __init__(self, device: "FakeDevice", link: "FakeLink") -> None:
        self.device = device
        self.link = link
        self.touch_service_id = 257
        self.keyboard_available = device.keyboard
        self.auth_gate = "open"
        self.closed = False

    async def _gate(self, kind: str) -> None:
        d = self.device
        if d.hid_latency:
            await asyncio.sleep(d.hid_latency)
        while d.hid_stalled:  # transport not accepting reports
            await asyncio.sleep(0.005)
        if d.hid_revoked or self.closed or self.link.closed:
            raise ConnectionResetError("HID connection revoked")
        await d.faults.apply(f"hid.{kind}", self.link)

    async def send_touch(self, contacts: Sequence[Contact]) -> None:
        await self._gate("touch")
        self.device.reports.append(Report(time.perf_counter_ns(), "touch", tuple(contacts)))

    async def send_keys(self, usages: Sequence[int]) -> None:
        await self._gate("keys")
        self.device.reports.append(Report(time.perf_counter_ns(), "keys", tuple(usages)))

    async def send_button(self, page: int, usage: int, state: int) -> None:
        await self._gate("button")
        self.device.reports.append(Report(time.perf_counter_ns(), "button", (page, usage, state)))

    async def retarget_touch(self, display_unique_id: Optional[str]) -> int:
        self.touch_service_id = 258 if display_unique_id == "inner" else 257
        self.device.reports.append(Report(time.perf_counter_ns(), "retarget", self.touch_service_id))
        return self.touch_service_id

    async def aclose(self) -> None:
        self.closed = True


# -- file system --------------------------------------------------------------------------------------------------
@dataclass
class Node:
    kind: str  # file | dir | link
    data: bytearray = field(default_factory=bytearray)
    children: dict[str, "Node"] = field(default_factory=dict)
    target: Optional[str] = None
    read_only: bool = False
    mtime_ns: int = field(default_factory=lambda: time.time_ns() // 1000 * 1000)


class FakeFS:
    """In-memory file system with POSIX-like semantics and throttling."""

    def __init__(self) -> None:
        self.root = Node("dir")
        self.handles: dict[int, tuple[str, str]] = {}
        self._ids = itertools.count(1)
        self.bytes_per_second: Optional[float] = None
        self.faults = Faults()
        self.op_counts: dict[str, int] = {}

    # helpers for tests (synchronous, call on the helper loop or before start)
    def _parts(self, path: str) -> list[str]:
        return [p for p in path.split("/") if p]

    def lookup(self, path: str) -> Optional[Node]:
        node = self.root
        for p in self._parts(path):
            if node.kind != "dir" or p not in node.children:
                return None
            node = node.children[p]
        return node

    def _parent(self, path: str) -> tuple[Node, str]:
        parts = self._parts(path)
        if not parts:
            raise HelperError("fs.exists", "root")
        node = self.lookup("/" + "/".join(parts[:-1]))
        if node is None:
            raise HelperError("fs.not_found", "parent missing")
        if node.kind != "dir":
            raise HelperError("fs.not_dir", "parent not a directory")
        return node, parts[-1]

    def add_file(self, path: str, data: bytes = b"", *, read_only: bool = False) -> Node:
        parts = self._parts(path)
        node = self.root
        for p in parts[:-1]:
            node = node.children.setdefault(p, Node("dir"))
        f = Node("file", bytearray(data), read_only=read_only)
        node.children[parts[-1]] = f
        return f

    def add_dir(self, path: str, *, read_only: bool = False) -> Node:
        node = self.root
        for p in self._parts(path):
            node = node.children.setdefault(p, Node("dir"))
        node.read_only = read_only
        return node

    def add_link(self, path: str, target: str) -> None:
        parent, name = self._parent(path)
        parent.children[name] = Node("link", target=target)

    def all_paths(self) -> list[str]:
        out: list[str] = []

        def walk(node: Node, prefix: str) -> None:
            for name, child in node.children.items():
                p = f"{prefix}/{name}"
                out.append(p)
                if child.kind == "dir":
                    walk(child, p)

        walk(self.root, "")
        return out

    async def _io(self, method: str, nbytes: int = 0) -> None:
        self.op_counts[method] = self.op_counts.get(method, 0) + 1
        await self.faults.apply(method)
        if self.bytes_per_second and nbytes:
            await asyncio.sleep(nbytes / self.bytes_per_second)

    def _get(self, path: str) -> Node:
        node = self.lookup(path)
        if node is None:
            raise HelperError("fs.not_found", "no such file")
        return node


class FakeFileBackend:
    def __init__(self, fs: FakeFS, *, read_only: bool) -> None:
        self.fs = fs
        self.read_only = read_only
        self.root_prefixes = ("/var/mobile/Media",)
        self.closed = False

    async def stat(self, path: str) -> RawStat:
        await self.fs._io("stat")
        n = self.fs._get(path)
        size = len(n.data) if n.kind == "file" else 0
        return RawStat(type=n.kind, size=size, mtime_ns=n.mtime_ns, link_target=n.target, read_only=n.read_only)

    async def listdir(self, path: str) -> list[str]:
        await self.fs._io("listdir")
        n = self.fs._get(path)
        if n.kind != "dir":
            raise HelperError("fs.not_dir", "not a directory")
        return list(n.children)

    async def open(self, path: str, mode: str) -> int:
        await self.fs._io("open")
        if mode == "w":
            parent, name = self.fs._parent(path)
            existing = parent.children.get(name)
            if existing is not None and existing.kind != "file":
                raise HelperError("fs.is_dir", "is a directory")
            parent.children[name] = Node("file")
        else:
            n = self.fs._get(path)
            if n.kind != "file":
                raise HelperError("fs.is_dir", "not a file")
        h = next(self.fs._ids)
        self.fs.handles[h] = (path, mode)
        return h

    async def pread(self, handle: int, size: int, offset: int) -> bytes:
        await self.fs._io("pread", size)
        path, _ = self.fs.handles[handle]
        return bytes(self.fs._get(path).data[offset: offset + size])

    async def pwrite(self, handle: int, data: bytes, offset: int) -> None:
        await self.fs._io("pwrite", len(data))
        path, mode = self.fs.handles[handle]
        n = self.fs._get(path)
        if len(n.data) < offset:
            n.data.extend(b"\0" * (offset - len(n.data)))
        n.data[offset: offset + len(data)] = data
        n.mtime_ns = time.time_ns() // 1000 * 1000

    async def close(self, handle: int) -> None:
        await self.fs._io("close")
        self.fs.handles.pop(handle, None)

    async def rename(self, src: str, dst: str) -> None:
        await self.fs._io("rename")
        sp, sn = self.fs._parent(src)
        if sn not in sp.children:
            raise HelperError("fs.not_found", "no such source")
        node = sp.children[sn]
        dp, dn = self.fs._parent(dst)
        existing = dp.children.get(dn)
        if existing is not None and existing is not node:
            if existing.kind == "dir" and (node.kind != "dir" or existing.children):
                raise HelperError("fs.not_empty" if existing.children else "fs.is_dir", "cannot replace")
            if existing.kind != "dir" and node.kind == "dir":
                raise HelperError("fs.not_dir", "cannot replace a file with a directory")
        del sp.children[sn]
        dp.children[dn] = node

    async def remove(self, path: str) -> None:
        await self.fs._io("remove")
        parent, name = self.fs._parent(path)
        node = parent.children.get(name)
        if node is None:
            raise HelperError("fs.not_found", "no such entry")
        if node.read_only:
            raise HelperError("fs.read_only", "read-only")
        if node.kind == "dir" and node.children:
            raise HelperError("fs.not_empty", "directory not empty")
        del parent.children[name]

    async def mkdir(self, path: str) -> None:
        await self.fs._io("mkdir")
        parent, name = self.fs._parent(path)
        if name in parent.children:
            raise HelperError("fs.exists", "exists")
        parent.children[name] = Node("dir")

    async def set_mtime(self, path: str, mtime_ns: int) -> None:
        await self.fs._io("set_mtime")
        self.fs._get(path).mtime_ns = mtime_ns

    async def aclose(self) -> None:
        self.closed = True


# -- other services ------------------------------------------------------------------------------------------
class FakeApps:
    def __init__(self, device: "FakeDevice") -> None:
        self.d = device

    async def list(self, *, include_system: bool, include_hidden: bool, include_app_clips: bool) -> list[dict]:
        await self.d.faults.apply("apps.list")
        return [dict(a) for a in self.d.apps if include_system or not a["is_system"]]

    async def launch(self, bundle_id: str, *, kill_existing: bool) -> dict:
        await self.d.faults.apply("apps.launch")
        if not any(a["bundle_id"] == bundle_id for a in self.d.apps):
            raise HelperError("app.not_found", "no such app")
        self.d.calls.append(("launch", bundle_id))
        return {"launched": True, "pid": 1234}

    async def close(self, bundle_id: str) -> bool:
        self.d.calls.append(("signal", bundle_id))
        return True

    async def uninstall(self, bundle_id: str) -> None:
        await self.d.faults.apply("apps.uninstall")
        self.d.apps = [a for a in self.d.apps if a["bundle_id"] != bundle_id]

    async def install(self, local_ipa: Path, progress: ProgressCb) -> None:
        await self.d.faults.apply("apps.install")
        size = local_ipa.stat().st_size
        staged = f"/PublicStaging/fake-{time.time_ns()}.ipa"
        self.d.staged.add(staged)
        try:
            sent = 0
            while sent < size:
                await asyncio.sleep(self.d.install_step_s)
                sent = min(size, sent + max(1, size // 10))
                progress({"phase": "upload", "bytes": sent, "total": size})
            if self.d.install_fail:
                raise HelperError("app.install_failed", self.d.install_fail)
            progress({"phase": "install", "percent": 100})
            self.d.apps.append({"bundle_id": "com.example.installed", "name": "Installed", "version": "1",
                                "is_system": False, "is_developer_signed": True})
        finally:
            self.d.staged.discard(staged)


class FakeInfo:
    def __init__(self, device: "FakeDevice") -> None:
        self.d = device

    async def identity(self) -> dict:
        await self.d.faults.apply("info.identity")
        return {"name": "Fake iPhone", "udid": self.d.udid, "ios_version": self.d.version}

    async def battery(self) -> dict:
        await self.d.faults.apply("info.battery")
        if self.d.locked_values:
            raise HelperError("device.locked", "locked")
        return {"current_capacity": 80, "charging": False, "external_power": False}

    async def storage(self) -> dict:
        await self.d.faults.apply("info.storage")
        if self.d.locked_values:
            raise HelperError("device.locked", "locked")
        return {"total_bytes": 128 * 10**9, "available_bytes": 64 * 10**9}

    async def lock_state(self) -> dict:
        return {"isLocked": self.d.locked_values}

    async def display_info(self) -> dict:
        await self.d.faults.apply("info.display")
        return {"displays": [{"id": 1, "unique_id": "main", "active": self.d.active_display == 1},
                             {"id": 2, "unique_id": "inner", "active": self.d.active_display == 2}],
                "active": self.d.active_display}

    async def interface_orientation(self) -> int:
        await self.d.faults.apply("info.orientation")
        return self.d.orientation

    async def display_updates(self) -> AsyncIterator[dict]:
        last = None
        while True:
            if self.d.active_display != last:
                last = self.d.active_display
                yield await self.display_info()
            await asyncio.sleep(0.02)

    async def power(self, action: str) -> None:
        self.d.calls.append(("power", action))


class FakeClipboard:
    def __init__(self, device: "FakeDevice") -> None:
        self.d = device

    async def get_text(self) -> Optional[str]:
        await self.d.faults.apply("clipboard.get")
        self.d.calls.append(("clipboard.get", None))
        return self.d.clipboard

    async def set_text(self, text: str) -> None:
        await self.d.faults.apply("clipboard.set")
        self.d.calls.append(("clipboard.set", None))
        self.d.clipboard = text


class FakeLocation:
    def __init__(self, device: "FakeDevice") -> None:
        self.d = device

    async def set(self, latitude: float, longitude: float) -> None:
        self.d.location = (latitude, longitude)

    async def clear(self) -> None:
        self.d.location = None


# -- link / lockdown / connector ---------------------------------------------------------------------------------
class FakeLink:
    def __init__(self, device: "FakeDevice") -> None:
        self.device = device
        self.udid = device.link_udid or device.udid
        self.product_version = device.version
        self._closed = asyncio.Event()
        self.closed = False
        self.hid: Optional[FakeHid] = None

    def drop(self) -> None:
        self.closed = True
        self._closed.set()

    async def wait_closed(self) -> str:
        await self._closed.wait()
        return "transport.lost"

    async def open_input(self, options: dict) -> FakeHid:
        d = self.device
        d.calls.append(("open_input", options.get("auth_gate")))
        if d.camera_in_use:
            raise DeviceCondition("media.camera_in_use", "camera in use", needs_user="camera_in_use")
        await d.faults.apply("open_input", self)
        self.hid = FakeHid(d, self)
        return self.hid

    async def open_files(self, root: str) -> FakeFileBackend:
        await self.device.faults.apply("open_files", self)
        if self.closed:
            raise ConnectionResetError("link closed")
        be = FakeFileBackend(self.device.crash_fs if root == "crash" else self.device.fs, read_only=root == "crash")
        self.device.file_connections += 1
        return be

    async def crash_flush(self) -> None:
        self.device.calls.append(("crash.flush", None))
        self.device.crash_fs.add_file("/new-report.ips", b"crash")

    def apps(self) -> FakeApps:
        return FakeApps(self.device)

    def info(self) -> FakeInfo:
        return FakeInfo(self.device)

    def clipboard(self) -> FakeClipboard:
        return FakeClipboard(self.device)

    def location(self) -> FakeLocation:
        return FakeLocation(self.device)

    async def open_logs(self) -> AsyncIterator[Any]:
        d = self.device
        await d.faults.apply("logs.open", self)

        async def gen() -> AsyncIterator[Any]:
            n = 0
            while not self.closed:
                n += 1
                yield f"Jan  1 00:00:00 Fake proc{n % 3}[{n}] <Notice>: line {n}"
                if n % d.log_burst == 0:
                    await asyncio.sleep(d.log_interval)
            raise ConnectionResetError("link closed")

        return gen()

    async def aclose(self) -> None:
        self.drop()
        if self.hid is not None:
            self.hid.closed = True


class FakeLockdown:
    def __init__(self, device: "FakeDevice") -> None:
        self.device = device
        self.udid = device.identity or device.udid
        self.product_version = device.version

    async def developer_mode(self) -> bool:
        await self.device.faults.apply("lockdown.devmode")
        return self.device.devmode

    async def ddi_mounted(self) -> bool:
        await self.device.faults.apply("lockdown.ddi")
        return self.device.ddi

    async def mount_ddi(self, image_dir: Path, progress: ProgressCb) -> None:
        self.device.calls.append(("ddi.mount", str(image_dir)))
        progress({"phase": "upload"})
        self.device.ddi = True

    async def reveal_devmode(self) -> None:
        self.device.calls.append(("devmode.reveal", None))

    async def wifi_status(self) -> dict:
        return {"wifi_sync": self.device.wifi_sync, "remote_pairing_record": self.device.remote_pairing}

    async def provision_wifi(self) -> bool:
        self.device.calls.append(("wifi.provision", None))
        if self.device.transport != "usb":
            raise HelperError("unsupported", "a wireless pairing can only be created over USB")
        created = not self.device.remote_pairing
        self.device.remote_pairing = True
        return created

    async def set_wifi(self, enabled: bool) -> bool:
        self.device.calls.append(("wifi.set", enabled))
        changed = self.device.wifi_sync != enabled
        self.device.wifi_sync = enabled
        return changed

    async def open_link(self) -> FakeLink:
        d = self.device
        await d.faults.apply("open_link")
        if d.tunnel_delay:
            await asyncio.sleep(d.tunnel_delay)
        link = FakeLink(d)
        d.links.append(link)
        return link

    async def aclose(self) -> None:
        pass


class FakeDevice:
    """Scriptable device state. Plain attribute writes from the test thread are fine for flags."""

    def __init__(self, udid: str = "00008110-000A1B2C3D4E5F60") -> None:
        self.udid = udid
        self.identity: Optional[str] = None  # lockdown answers with another UDID when set
        self.link_udid: Optional[str] = None  # tunnel answers with another UDID when set
        self.version = "18.1"
        self.present = True
        self.locked = False
        self.trusted = True
        self.devmode = True
        self.ddi = True
        self.camera_in_use = False
        self.keyboard = True
        self.wifi_sync = False
        self.remote_pairing = False
        self.transport = "usb"
        self.locked_values = False
        self.orientation = 1
        self.active_display = 1
        self.hid_latency = 0.0
        self.hid_stalled = False
        self.hid_revoked = False
        self.tunnel_delay = 0.0
        self.log_burst = 50
        self.log_interval = 0.05
        self.install_step_s = 0.05
        self.install_fail: Optional[str] = None
        self.reports: list[Report] = []
        self.calls: list[tuple[str, Any]] = []
        self.links: list[FakeLink] = []
        self.staged: set[str] = set()
        self.apps = [
            {"bundle_id": "com.apple.mobilenotes", "name": "Notes", "version": "1", "is_system": True,
             "is_developer_signed": False},
            {"bundle_id": "com.example.app", "name": "Example", "version": "2.0", "is_system": False,
             "is_developer_signed": True},
        ]
        self.clipboard: Optional[str] = "previous clipboard"
        self.location: Optional[tuple[float, float]] = None
        self.fs = FakeFS()
        self.fs.add_dir("/DCIM")
        self.crash_fs = FakeFS()
        self.crash_fs.add_file("/app.ips", b"report")
        self.faults = Faults()
        self.file_connections = 0
        self.lockdown_calls = 0

    def drop_link(self) -> None:
        """Simulate tunnel loss (call on the helper loop, e.g. via harness.call)."""
        if self.links:
            self.links[-1].drop()


class FakeConnector:
    def __init__(self, device: Optional[FakeDevice] = None, others: Optional[list[dict]] = None) -> None:
        self.device = device or FakeDevice()
        self.others = others or []  # extra devices for devices.list: {"udid", "hang": bool, ...}

    def map_exception(self, exc: BaseException) -> HelperError:
        if isinstance(exc, HelperError):
            return exc
        if isinstance(exc, (ConnectionError, EOFError)):
            return DeviceCondition("transport.lost", str(exc))
        return HelperError("internal", f"{type(exc).__name__}: {exc}")

    async def lockdown(self, udid: str, transport: str) -> FakeLockdown:
        d = self.device
        d.lockdown_calls += 1
        await d.faults.apply("lockdown")
        if not d.present or udid != d.udid:
            raise DeviceCondition("device.not_found", "not connected")
        if not d.trusted:
            raise DeviceCondition("device.not_trusted", "untrusted", needs_user="trust")
        if d.locked:
            raise DeviceCondition("device.locked", "locked", needs_user="unlock")
        return FakeLockdown(d)

    async def list_devices(self, *, include_network: bool, per_device_timeout: float,
                           total_timeout: float) -> DeviceListing:
        result = DeviceListing()

        async def one(spec: dict) -> None:
            try:
                async with asyncio.timeout(per_device_timeout):
                    if spec.get("hang"):
                        await asyncio.Event().wait()
                    result.devices.append({k: v for k, v in spec.items() if k != "hang"})
            except TimeoutError:
                result.partial = True
                result.devices.append({"udid": spec["udid"], "partial": True})

        d = self.device
        base = {"udid": d.udid, "connections": ["usb"], "trusted": d.trusted, "locked": d.locked,
                "developer_mode": "on" if d.devmode else "off", "wifi_sync": d.wifi_sync}
        async with asyncio.timeout(total_timeout):
            await asyncio.gather(one(base), *(one(o) for o in self.others))
        return result


def button_events(reports: list[Report]) -> list[tuple[int, int, int]]:
    return [r.payload for r in reports if r.kind == "button"]


def pressed(reports: list[Report]) -> set[tuple[int, int]]:
    held: set[tuple[int, int]] = set()
    for page, usage, state in button_events(reports):
        if state == BUTTON_DOWN:
            held.add((page, usage))
        else:
            held.discard((page, usage))
    return held
