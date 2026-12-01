# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""A scripted stand-in for libusb0.dll: the same functions, the same ctypes structures, fake phones.

Each phone has a normal configuration and a capture configuration; the capture vendor request makes it leave the
bus and come back in the other one after ``reenumerate_ms``. When its bulk interface is claimed, a script plays the
device side of a conversation. A scenario is a dict (or a JSON file for ``fake_main --fake-usb``):

    {"devices": [{"serial": "00008110000A1B2C3D4E5F60", "pid": 4776, "capture": false, "reenumerate_ms": 300,
                  "needs_set_configuration": false, "script": [STEP, ...]}]}

Script steps (run in order from the moment the interface is claimed):

    {"in": BASE64} / {"in_hex": HEX}       one bulk IN transfer with these bytes
    {"stream": {"bytes": N, "chunk": K}}    N bytes of a fixed pattern as transfers of K bytes (as fast as read)
    {"wait_writes": N, "timeout_ms": T}     until the host has made N bulk OUT transfers (default T 5000)
    {"wait_match": HEX, "count": C, "timeout_ms": T}  until C OUT transfers contained these bytes
    {"delay_ms": N} / {"at_ms": N}          sleep / sleep until N ms after the claim
    {"disconnect": true}                    the phone leaves the bus for good
"""

from __future__ import annotations

import base64
import collections
import ctypes
import json
import threading
import time
from typing import Any, Optional

from ..usb import libusb0 as L

EIO, EINVAL, EBUSY, ENOENT = 5, 22, 16, 2
PATTERN = bytes(range(256)) * 4096  # 1 MiB


class FakePhone:
    def __init__(self, spec: dict, index: int) -> None:
        self.serial: str = spec.get("serial", f"0000811000{index:014X}")
        self.pid: int = spec.get("pid", 0x12A8)
        self.capture: bool = bool(spec.get("capture", False))
        self.reenumerate_ms: int = spec.get("reenumerate_ms", 300)
        self.needs_set_configuration: bool = bool(spec.get("needs_set_configuration", False))
        self.request_rc: int = spec.get("request_rc", 0)
        self.script: list[dict] = list(spec.get("script", []))
        self.index = index
        self.present = True
        self.back_at: Optional[float] = None
        self.back_capture = False
        self.generation = 0
        self.libusb_configured = False
        self.claimed_by: Optional[int] = None
        self.in_q: collections.deque[bytes] = collections.deque()
        self.writes: list[bytes] = []
        self.requests: list[int] = []
        self.set_configurations: list[int] = []
        self.clear_halts: list[int] = []
        self.player: Optional[threading.Thread] = None
        self.player_stop = threading.Event()
        self.script_done = threading.Event()
        self.claim_t = 0.0

    @property
    def filename(self) -> str:
        return f"\\\\.\\libusb0-{self.index + 1:04d}--0x05ac-0x{self.pid:04x}"

    @property
    def configuration(self) -> int:
        return 5 if self.capture else 3

    def interfaces(self) -> list[tuple[int, int, int, int, list[tuple[int, int, int]]]]:
        """(number, class, subclass, protocol, [(address, attributes, max packet)]) of the current configuration."""
        itfs = [(0, 0x06, 0x01, 0x01, [(0x81, 2, 512), (0x02, 2, 512), (0x83, 3, 64)]),
                (1, 0xFF, 0xFE, 0x02, [(0x84, 2, 512), (0x04, 2, 512)])]
        if self.capture:
            itfs += [(2, 0xFF, 0x2A, 0xFF, [(0x86, 2, 512), (0x05, 2, 512)]),
                     (3, 0x02, 0x0D, 0x00, [(0x87, 3, 64)])]
        return itfs


class _Ctx:
    def __init__(self, handle: int, ep: int) -> None:
        self.handle = handle
        self.ep = ep
        self.pending: collections.deque[tuple[Any, int]] = collections.deque()
        self.cancelled = 0


class FakeLibusb0:
    def __init__(self, scenario: Optional[dict] = None) -> None:
        scenario = scenario if scenario is not None else {"devices": [{}]}
        self.phones = [FakePhone(s, i) for i, s in enumerate(scenario.get("devices", []))]
        self.cond = threading.Condition()
        self.handles: dict[int, tuple[FakePhone, int]] = {}
        self.ctxs: dict[int, _Ctx] = {}
        self._ids = iter(range(0x1000, 1 << 30))
        self._structs: dict[tuple[int, int, bool], Any] = {}
        self._keep: list[Any] = []
        self.bus = L.UsbBus()
        self.bus.dirname = b"bus-0"
        self.calls: collections.Counter[str] = collections.Counter()
        self.initialised = False

    @classmethod
    def from_file(cls, path: str) -> "FakeLibusb0":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    # -- helpers ----------------------------------------------------------------------------------------------
    def _tick(self) -> None:
        now = time.monotonic()
        for p in self.phones:
            if not p.present and p.back_at is not None and now >= p.back_at:
                p.present, p.capture, p.back_at = True, p.back_capture, None
                p.libusb_configured = False
                self.cond.notify_all()

    def _leave(self, p: FakePhone, back_ms: Optional[int], capture: bool = False) -> None:
        p.present = False
        p.generation += 1
        p.back_at = time.monotonic() + back_ms / 1000 if back_ms is not None else None
        p.back_capture = capture
        p.claimed_by = None
        p.player_stop.set()
        self.cond.notify_all()

    def _handle(self, h: Any) -> Optional[FakePhone]:
        hv = h if isinstance(h, int) else getattr(h, "value", None)
        entry = self.handles.get(hv) if hv is not None else None
        if entry is None:
            return None
        p, gen = entry
        return p if p.present and p.generation == gen else None

    def _device_struct(self, p: FakePhone) -> Any:
        key = (p.index, p.generation, p.capture)
        if key in self._structs:
            return self._structs[key]
        d = L.UsbDevice()
        d.filename = p.filename.encode()
        d.descriptor.bLength, d.descriptor.bDescriptorType = 18, 1
        d.descriptor.idVendor, d.descriptor.idProduct, d.descriptor.bcdDevice = L.APPLE_VID, p.pid, 0x1704
        d.descriptor.iSerialNumber = 3
        nconf = 5 if p.capture else 4
        d.descriptor.bNumConfigurations = nconf
        configs = (L.UsbConfigDescriptor * nconf)()
        current = p.interfaces()
        for ci in range(nconf):
            c = configs[ci]
            c.bLength, c.bDescriptorType, c.bConfigurationValue = 9, 2, ci + 1
            itfs = current if ci + 1 == p.configuration else current[:1]
            arr = (L.UsbInterface * len(itfs))()
            for k, (num, cls, sub, proto, eps) in enumerate(itfs):
                alt = L.UsbInterfaceDescriptor()
                alt.bLength, alt.bDescriptorType, alt.bInterfaceNumber = 9, 4, num
                alt.bInterfaceClass, alt.bInterfaceSubClass, alt.bInterfaceProtocol = cls, sub, proto
                alt.bNumEndpoints = len(eps)
                earr = (L.UsbEndpointDescriptor * len(eps))()
                for j, (addr, attr, mps) in enumerate(eps):
                    earr[j].bLength, earr[j].bDescriptorType = 7, 5
                    earr[j].bEndpointAddress, earr[j].bmAttributes, earr[j].wMaxPacketSize = addr, attr, mps
                alt.endpoint = ctypes.cast(earr, ctypes.POINTER(L.UsbEndpointDescriptor))
                arr[k].altsetting = ctypes.pointer(alt)
                arr[k].num_altsetting = 1
                self._keep += [alt, earr]
            c.bNumInterfaces = len(itfs)
            c.interface = ctypes.cast(arr, ctypes.POINTER(L.UsbInterface))
            self._keep.append(arr)
        d.config = ctypes.cast(configs, ctypes.POINTER(L.UsbConfigDescriptor))
        self._keep += [configs, d]
        self._structs[key] = d
        return d

    # -- the libusb0 API ----------------------------------------------------------------------------------------
    def usb_init(self) -> None:
        self.calls["usb_init"] += 1
        self.initialised = True

    def usb_find_busses(self) -> int:
        return 1

    def usb_find_devices(self) -> int:
        self.calls["usb_find_devices"] += 1
        with self.cond:
            self._tick()
            other = L.UsbDevice()  # a non-Apple device on the same bus
            other.filename = b"\\\\.\\libusb0-0099--0x046d-0xc52b"
            other.descriptor.idVendor, other.descriptor.idProduct = 0x046D, 0xC52B
            devs = [self._device_struct(p) for p in self.phones if p.present] + [other]
            for a, b in zip(devs, devs[1:]):
                a.next = ctypes.pointer(b)
            devs[-1].next = ctypes.POINTER(L.UsbDevice)()
            self.bus.devices = ctypes.pointer(devs[0])
            self._last = devs
            return len(devs)

    def usb_get_busses(self) -> Any:
        return ctypes.pointer(self.bus)

    def usb_open(self, dev: Any) -> Optional[int]:
        self.calls["usb_open"] += 1
        name = dev.contents.filename.decode()
        with self.cond:
            self._tick()
            for p in self.phones:
                if p.present and p.filename == name:
                    h = next(self._ids)
                    self.handles[h] = (p, p.generation)
                    return h
        return None

    def usb_close(self, h: Any) -> int:
        self.calls["usb_close"] += 1
        with self.cond:
            self.handles.pop(h if isinstance(h, int) else h.value, None)
        return 0

    def usb_control_msg(self, h: Any, rtype: int, req: int, value: int, index: int, buf: Any, size: int,
                        timeout: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            if rtype == L.REQ_TYPE_STD_IN and req == L.REQ_GET_CONFIGURATION:
                buf[0] = bytes([p.configuration])
                return 1
            if rtype == L.REQ_TYPE_VENDOR_OUT and req == L.REQ_CAPTURE:
                p.requests.append(index)
                if p.request_rc < 0:
                    return p.request_rc
                want = index == L.INDEX_ENABLE
                if want != p.capture:
                    self._leave(p, p.reenumerate_ms, want)
                return 0
            return -EINVAL

    def usb_get_string_simple(self, h: Any, index: int, buf: Any, buflen: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            data = p.serial.encode()[: buflen - 1]
            ctypes.memmove(buf, data + b"\0", len(data) + 1)
            return len(data)

    def usb_set_configuration(self, h: Any, value: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            p.set_configurations.append(value)
            p.libusb_configured = value == p.configuration
            return 0 if p.libusb_configured else -EINVAL

    def usb_claim_interface(self, h: Any, n: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            if p.needs_set_configuration and not p.libusb_configured:
                return -EINVAL
            if n not in [i[0] for i in p.interfaces()]:
                return -EINVAL
            hv = h if isinstance(h, int) else h.value
            if p.claimed_by not in (None, hv):
                return -EBUSY
            p.claimed_by = hv
            p.writes = []
            p.in_q.clear()
            p.player_stop = threading.Event()
            p.script_done = threading.Event()
            p.claim_t = time.monotonic()
            p.player = threading.Thread(target=self._play, args=(p, p.player_stop), name="fake-usb-script", daemon=True)
            p.player.start()
            return 0

    def usb_release_interface(self, h: Any, n: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            p.claimed_by = None
            p.player_stop.set()
            self.cond.notify_all()
            return 0

    def usb_clear_halt(self, h: Any, ep: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            p.clear_halts.append(ep)
            return 0

    def usb_bulk_write(self, h: Any, ep: int, data: bytes, size: int, timeout: int) -> int:
        with self.cond:
            p = self._handle(h)
            if p is None:
                return -EIO
            p.writes.append(bytes(data[:size]))
            self.cond.notify_all()
            return size

    def usb_bulk_setup_async(self, h: Any, ctx_ptr: Any, ep: int) -> int:
        with self.cond:
            if self._handle(h) is None:
                return -EIO
            cid = next(self._ids)
            self.ctxs[cid] = _Ctx(h if isinstance(h, int) else h.value, ep)
            ctx_ptr[0] = cid
            return 0

    def usb_submit_async(self, ctx: Any, buf: Any, size: int) -> int:
        with self.cond:
            c = self.ctxs.get(ctx.value if hasattr(ctx, "value") else ctx)
            if c is None:
                return -EINVAL
            c.pending.append((buf, size))
            return 0

    def usb_reap_async_nocancel(self, ctx: Any, timeout: int) -> int:
        end = time.monotonic() + timeout / 1000
        with self.cond:
            c = self.ctxs.get(ctx.value if hasattr(ctx, "value") else ctx)
            if c is None or not c.pending:
                return -EINVAL
            while True:
                if c.cancelled:
                    c.cancelled -= 1
                    c.pending.popleft()
                    return -ENOENT
                entry = self.handles.get(c.handle)
                p = entry[0] if entry else None
                if p is None or not p.present or p.generation != entry[1]:
                    return -EIO
                # transfers complete in submission order across all contexts of the endpoint: this one's turn
                # comes when the transfers queued before it have been reaped, which the relay guarantees.
                if p.in_q:
                    buf, size = c.pending.popleft()
                    data = p.in_q.popleft()
                    if len(data) > size:
                        p.in_q.appendleft(data[size:])
                        data = data[:size]
                    ctypes.memmove(buf, data, len(data))
                    self.cond.notify_all()
                    return len(data)
                left = end - time.monotonic()
                if left <= 0:
                    return -L.ETIMEDOUT
                self.cond.wait(left)

    def usb_cancel_async(self, ctx: Any) -> int:
        with self.cond:
            c = self.ctxs.get(ctx.value if hasattr(ctx, "value") else ctx)
            if c is None:
                return -EINVAL
            c.cancelled = len(c.pending)
            self.cond.notify_all()
            return 0

    def usb_free_async(self, ctx_ptr: Any) -> int:
        with self.cond:
            self.ctxs.pop(ctx_ptr[0], None)
            ctx_ptr[0] = None
            return 0

    # -- the device side ----------------------------------------------------------------------------------------
    def _play(self, p: FakePhone, stop: threading.Event) -> None:
        def wait(pred: Any, timeout_s: Optional[float]) -> bool:
            end = None if timeout_s is None else time.monotonic() + timeout_s
            with self.cond:
                while not stop.is_set():
                    if pred():
                        return True
                    left = 0.05 if end is None else min(0.05, end - time.monotonic())
                    if left <= 0:
                        return False
                    self.cond.wait(left)
            return False

        def put(data: bytes) -> None:
            if not data:
                return
            wait(lambda: len(p.in_q) < 64, None)
            with self.cond:
                if not stop.is_set():
                    p.in_q.append(data)
                    self.cond.notify_all()

        try:
            for step in p.script:
                if stop.is_set():
                    return
                if "in" in step:
                    put(base64.b64decode(step["in"]))
                elif "in_hex" in step:
                    put(bytes.fromhex(step["in_hex"]))
                elif "stream" in step:
                    total, chunk = int(step["stream"]["bytes"]), int(step["stream"].get("chunk", 65536))
                    sent = 0
                    while sent < total and not stop.is_set():
                        n = min(chunk, total - sent)
                        put(PATTERN[:n] if n <= len(PATTERN) else bytes(n))
                        sent += n
                elif "wait_writes" in step:
                    n = int(step["wait_writes"])
                    wait(lambda: len(p.writes) >= n, step.get("timeout_ms", 5000) / 1000)
                elif "wait_match" in step:
                    pat, count = bytes.fromhex(step["wait_match"]), int(step.get("count", 1))
                    wait(lambda: sum(pat in w for w in p.writes) >= count, step.get("timeout_ms", 5000) / 1000)
                elif "delay_ms" in step:
                    stop.wait(step["delay_ms"] / 1000)
                elif "at_ms" in step:
                    stop.wait(max(0.0, p.claim_t + step["at_ms"] / 1000 - time.monotonic()))
                elif step.get("disconnect"):
                    with self.cond:
                        self._leave(p, None)
                    return
        finally:
            p.script_done.set()
