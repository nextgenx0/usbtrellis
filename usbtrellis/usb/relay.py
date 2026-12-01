# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""USB device listing, the screen-capture mode switch and the generic bulk relay (PROTOCOL.md "USB bulk relay").

Everything goes through libusb-win32's ``libusb0.dll`` (``libusb0.py``), so it works where the libusb-win32 kernel
driver is attached to the phone (for example as a filter on the composite device) and does not need Apple's
service. The relay carries raw bytes only: it does not look at them.

Threads: enumeration, open, claim, release and close calls run in worker threads under one lock, each with a time
limit (a call that does not return marks the library unusable until the helper restarts). Each relay has a reader
thread that keeps several asynchronous bulk-IN transfers queued and hands every completed transfer to the data-out
writer thread directly, without going through the event loop. Bulk-OUT writes run on a per-relay worker thread with
the library's own timeout. Nothing here resets a device or changes its configuration unless a client asks for
``configure: "if_unconfigured"``.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import ctypes
import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..bulk import FLAG_END, FLAG_ERROR, MAX_PAYLOAD, UNBOUNDED
from ..errors import HelperError, bad_args
from . import libusb0 as L

if TYPE_CHECKING:  # pragma: no cover
    from ..ops import JobContext

log = logging.getLogger(__name__)

LIMIT_SCAN_S = 15.0       # usb_find_busses + usb_find_devices
LIMIT_CALL_S = 5.0        # any other library call made under the lock
CONTROL_TIMEOUT_MS = 1000
REAP_POLL_MS = 100        # a reader wakes at least this often to notice a close request
WRITE_TIMEOUT_MS = 1000
WRITE_LIMIT_S = WRITE_TIMEOUT_MS / 1000 + 4.0
READER_JOIN_S = 2.0
DEFAULT_READ_SIZE = 256 * 1024
DEFAULT_READS = 4
DEFAULT_OUT_WINDOW = 1024 * 1024
FIRST_PACKETS = 8
LATENCY_SAMPLES = 20_000
WAIT_POLL_S = 0.25
MAX_ACTIVATE_WAIT_MS = 30_000


def norm_serial(value: str) -> str:
    """USB serial numbers are the UDID without its dash; compare without separators and case."""
    return "".join(c for c in value if c.isalnum()).upper()


def _int_arg(args: dict, key: str, default: Optional[int], lo: int, hi: int) -> Optional[int]:
    v = args.get(key, default)
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise bad_args(f"{key} must be an integer {lo}..{hi}", field=key)
    return v


def _str_arg(args: dict, key: str) -> Optional[str]:
    v = args.get(key)
    if v is None:
        return None
    if not isinstance(v, str) or not 0 < len(v) <= 512:
        raise bad_args(f"{key} must be a non-empty string", field=key)
    return v


@dataclass
class Match:
    cls: int = L.CAPTURE_CLASS
    subclass: int = L.CAPTURE_SUBCLASS
    protocol: int = L.CAPTURE_PROTOCOL

    @classmethod
    def from_args(cls, args: dict) -> "Match":
        return cls(_int_arg(args, "class", L.CAPTURE_CLASS, 0, 255), _int_arg(args, "subclass", L.CAPTURE_SUBCLASS, 0, 255),
                   _int_arg(args, "protocol", L.CAPTURE_PROTOCOL, 0, 255))


@dataclass
class Target:
    """The interface and endpoints a relay uses."""
    interface: int
    ep_in: int
    ep_out: int
    max_packet_in: Optional[int] = None
    max_packet_out: Optional[int] = None

    def to_wire(self) -> dict:
        return {"interface": self.interface, "ep_in": self.ep_in, "ep_out": self.ep_out,
                "max_packet_in": self.max_packet_in, "max_packet_out": self.max_packet_out}


@dataclass
class UsbDev:
    dev: Any  # POINTER(UsbDevice); valid until the next scan
    filename: str
    bus: str
    vid: int
    pid: int
    bcd: int
    configurations: int
    serial: Optional[str] = None
    configuration: Optional[int] = None
    configs: Optional[list[L.Config]] = None
    open_failed: bool = False

    @property
    def phone(self) -> bool:
        return self.vid == L.APPLE_VID and (self.pid & L.PHONE_PID_MASK) == L.PHONE_PID_VALUE

    def find(self, m: Match) -> Optional[Target]:
        """The first interface of the current configuration with class/subclass/protocol ``m`` and bulk IN + OUT."""
        if self.configs is None or self.configuration is None:
            return None
        for cfg in self.configs:
            if cfg.value != self.configuration:
                continue
            for itf in sorted(cfg.interfaces, key=lambda i: (i.number, i.alt)):
                if (itf.cls, itf.subclass, itf.protocol) != (m.cls, m.subclass, m.protocol):
                    continue
                ins = [e for e in itf.endpoints if e.bulk and e.is_in]
                outs = [e for e in itf.endpoints if e.bulk and not e.is_in]
                if ins and outs:
                    return Target(itf.number, ins[0].address, outs[0].address, ins[0].max_packet, outs[0].max_packet)
        return None

    def to_wire(self, m: Match, relay: Optional[str]) -> dict:
        t = self.find(m)
        return {"device": self.filename, "bus": self.bus, "vid": self.vid, "pid": self.pid, "bcd_device": self.bcd,
                "phone": self.phone, "serial": self.serial, "configuration": self.configuration,
                "configurations": self.configurations, "descriptors": self.configs is not None,
                "open_failed": self.open_failed, "interface": t.to_wire() if t else None, "relay": relay}


class UsbAccess:
    """One per helper process. ``loader`` returns the library object (libusb0.dll or the test fake)."""

    def __init__(self, loader: Optional[Callable[[], Any]], *, path: Optional[str] = None,
                 unavailable: str = "direct USB access needs libusb0.dll (Windows)") -> None:
        self._loader = loader
        self._lib: Any = None
        self.path = path
        self.sha256: Optional[str] = None
        self.unavailable = unavailable
        self.lock = threading.Lock()
        self.wedged: Optional[str] = None
        self._serials: dict[tuple[str, int, int], str] = {}

    # -- library ----------------------------------------------------------------------------------------------
    def call(self, what: str, limit_s: float, fn: Callable[[], Any]) -> Any:
        try:
            return L.bounded(what, limit_s, fn)
        except L.TimeLimit as exc:
            self.wedged = f"{exc}; restart the helper to use USB again"
            raise HelperError("timeout", str(exc)) from None

    def lib(self) -> Any:
        if self.wedged:
            raise HelperError("usb.unavailable", self.wedged)
        if self._lib is None:
            if self._loader is None:
                raise HelperError("usb.unavailable", self.unavailable)
            try:
                lib = self._loader()
            except (OSError, AttributeError) as exc:
                raise HelperError("usb.unavailable", f"libusb0.dll could not be loaded: {exc}",
                                  details={"path": self.path}) from None
            self.call("usb_init", LIMIT_CALL_S, lib.usb_init)
            if self.path:
                with contextlib.suppress(OSError):
                    self.sha256 = L.sha256_of(self.path)
            self._lib = lib
        return self._lib

    def library_info(self) -> dict:
        return {"path": self.path, "sha256": self.sha256}

    # -- enumeration (worker threads) -------------------------------------------------------------------------
    def scan(self) -> list[UsbDev]:
        """Every Apple device libusb0 sees; phones also get serial number, current configuration and descriptors."""
        with self.lock:
            lib = self.lib()

            def find() -> list[tuple[Any, str]]:
                lib.usb_find_busses()
                lib.usb_find_devices()
                return L.walk(lib)

            out: list[UsbDev] = []
            seen: set[tuple[str, int, int]] = set()
            for dev, bus in self.call("usb_find_devices", LIMIT_SCAN_S, find):
                d = dev.contents
                if d.descriptor.idVendor != L.APPLE_VID:
                    continue
                u = UsbDev(dev, d.filename.decode("ascii", "replace"), bus, d.descriptor.idVendor,
                           d.descriptor.idProduct, d.descriptor.bcdDevice, d.descriptor.bNumConfigurations)
                if u.phone:
                    key = (u.filename, u.pid, u.bcd)
                    seen.add(key)
                    self._probe(lib, u, key, d.descriptor.iSerialNumber)
                    u.configs = L.read_configs(dev)
                out.append(u)
            for key in list(self._serials):
                if key not in seen:
                    del self._serials[key]
            return out

    def _probe(self, lib: Any, u: UsbDev, key: tuple[str, int, int], serial_index: int) -> None:
        h = self.call("usb_open", LIMIT_CALL_S, lambda: lib.usb_open(u.dev))
        if not h:
            u.open_failed = True
            return
        try:
            u.configuration = self._get_configuration(lib, h)
            u.serial = self._serials.get(key)
            if u.serial is None and serial_index:
                buf = ctypes.create_string_buffer(256)
                rc = self.call("usb_get_string_simple", LIMIT_CALL_S,
                               lambda: lib.usb_get_string_simple(h, serial_index, buf, 256))
                if rc > 0:
                    u.serial = buf.value.decode("ascii", "replace")
                    self._serials[key] = u.serial
        finally:
            self.call("usb_close", LIMIT_CALL_S, lambda: lib.usb_close(h))

    def _get_configuration(self, lib: Any, h: Any) -> Optional[int]:
        buf = ctypes.create_string_buffer(1)
        rc = self.call("usb_control_msg(GET_CONFIGURATION)", LIMIT_CALL_S, lambda: lib.usb_control_msg(
            h, L.REQ_TYPE_STD_IN, L.REQ_GET_CONFIGURATION, 0, 0, buf, 1, CONTROL_TIMEOUT_MS))
        return buf.raw[0] if rc == 1 else None

    def find(self, udid: Optional[str], device: Optional[str]) -> UsbDev:
        phones = [u for u in self.scan() if u.phone]
        if device is not None:
            phones = [u for u in phones if u.filename == device]
        if udid is not None:
            want = norm_serial(udid)
            phones = [u for u in phones if u.serial is not None and norm_serial(u.serial) == want]
        if not phones:
            raise HelperError("device.not_found", "no matching phone is visible through libusb0",
                              details={"udid": udid, "device": device})
        if len(phones) > 1:
            raise HelperError("usb.ambiguous", "several phones match; name one with udid or device",
                              details={"devices": [u.filename for u in phones]})
        return phones[0]

    def vendor_request(self, u: UsbDev, index: int) -> tuple[int, int]:
        """The capture mode request (enable: wIndex 2, disable: wIndex 0). Returns (rc, took_ms)."""
        with self.lock:
            lib = self.lib()
            h = self.call("usb_open", LIMIT_CALL_S, lambda: lib.usb_open(u.dev))
            if not h:
                raise HelperError("usb.open_failed", "libusb0 could not open the phone; nothing was sent")
            try:
                t0 = time.monotonic()
                rc = self.call("usb_control_msg(capture)", CONTROL_TIMEOUT_MS / 1000 + 4.0, lambda: lib.usb_control_msg(
                    h, L.REQ_TYPE_VENDOR_OUT, L.REQ_CAPTURE, 0, index, None, 0, CONTROL_TIMEOUT_MS))
                return rc, int((time.monotonic() - t0) * 1000)
            finally:
                self.call("usb_close", LIMIT_CALL_S, lambda: lib.usb_close(h))


class Relay:
    """One claimed interface: a reader thread for bulk IN, synchronous bulk OUT writes, counters."""

    def __init__(self, access: UsbAccess, dev: UsbDev, target: Target, *, rid: str, read_size: int, reads: int,
                 configure: str, clear_halt: bool, data_out: Any, stream_id: int) -> None:
        self.access = access
        self.dev = dev
        self.target = target
        self.rid = rid
        self.read_size = read_size
        self.reads = reads
        self.configure = configure
        self.clear_halt = clear_halt
        self.data_out = data_out
        self.stream_id = stream_id
        self.h: Any = None
        self.claimed = False
        self.ctxs: list[ctypes.c_void_p] = []
        self.bufs: list[Any] = []
        self.thread: Optional[threading.Thread] = None
        self.stop = threading.Event()
        self.done = threading.Event()
        self.closed = threading.Event()  # released and handle closed (or given up)
        self.on_done: Optional[Callable[[], None]] = None
        self.error: Optional[HelperError] = None
        self.notes: dict[str, Any] = {}
        self.t_open = time.monotonic()
        # counters (written by the reader / writer threads, read by status)
        self.offset = 0
        self.in_transfers = 0
        self.zero_length = 0
        self.first_in: list[dict] = []
        self.t_first: Optional[float] = None
        self.t_last: Optional[float] = None
        self.window: collections.deque[tuple[float, int]] = collections.deque()
        self.window_bytes = 0
        self.blocked_s = 0.0
        self.latency: collections.deque[float] = collections.deque(maxlen=LATENCY_SAMPLES)
        self.lat_max = 0.0
        self.out_bytes = 0
        self.out_transfers = 0
        self.out_errors = 0

    # -- open / close (worker threads) ------------------------------------------------------------------------
    def open(self) -> None:
        a = self.access
        with a.lock:
            lib = a.lib()
            self.lib = lib
            h = a.call("usb_open", LIMIT_CALL_S, lambda: lib.usb_open(self.dev.dev))
            if not h:
                raise HelperError("usb.open_failed", "libusb0 could not open the phone")
            self.h = h
            try:
                n = self.target.interface
                rc = a.call("usb_claim_interface", LIMIT_CALL_S, lambda: lib.usb_claim_interface(h, n))
                if rc < 0 and self.configure == "if_unconfigured" and self.dev.configuration:
                    # libusb0 has no configuration for this device yet (it did not see it being configured):
                    # select the one the device already reports, then claim again. Never another value.
                    value = self.dev.configuration
                    self.notes["first_claim_rc"] = rc
                    self.notes["set_configuration"] = value
                    self.notes["set_configuration_rc"] = a.call(
                        "usb_set_configuration", LIMIT_CALL_S, lambda: lib.usb_set_configuration(h, value))
                    rc = a.call("usb_claim_interface", LIMIT_CALL_S, lambda: lib.usb_claim_interface(h, n))
                if rc < 0:
                    raise HelperError("usb.claim_failed", f"usb_claim_interface({n}) returned {rc}",
                                      details={"rc": rc, **self.notes})
                self.claimed = True
                if self.clear_halt:
                    self.notes["clear_halt_rc"] = [
                        a.call("usb_clear_halt", LIMIT_CALL_S, lambda ep=ep: lib.usb_clear_halt(h, ep))
                        for ep in (self.target.ep_in, self.target.ep_out)]
                for _ in range(self.reads):
                    ctx = ctypes.c_void_p()
                    rc = a.call("usb_bulk_setup_async", LIMIT_CALL_S,
                                lambda ctx=ctx: lib.usb_bulk_setup_async(h, ctypes.pointer(ctx), self.target.ep_in))
                    if rc < 0 or not ctx.value:
                        raise HelperError("usb.io", f"usb_bulk_setup_async returned {rc}", details={"rc": rc})
                    self.ctxs.append(ctx)
                    self.bufs.append(ctypes.create_string_buffer(self.read_size))
            except BaseException:
                self._release_locked()
                raise

    def start(self) -> None:
        self.thread = threading.Thread(target=self._reader, name=f"relay-in-{self.rid}", daemon=True)
        self.thread.start()

    def close(self) -> None:
        """Stop the reader, cancel queued transfers, release the interface and close the handle (bounded)."""
        self.stop.set()
        try:
            if self.thread is not None:
                self.thread.join(READER_JOIN_S)
                if self.thread.is_alive():
                    log.warning("relay %s: reader did not stop; leaving its handle open", self.rid)
                    self.access.wedged = "a relay reader did not stop; restart the helper to use USB again"
                    return
            with self.access.lock:
                self._release_locked()
        finally:
            self.closed.set()

    def _release_locked(self) -> None:
        a, lib, h = self.access, getattr(self, "lib", None), self.h
        if lib is None or h is None:
            return
        try:
            for ctx in self.ctxs:
                a.call("usb_cancel_async", LIMIT_CALL_S, lambda ctx=ctx: lib.usb_cancel_async(ctx))
            for ctx in self.ctxs:
                a.call("usb_reap_async_nocancel", LIMIT_CALL_S, lambda ctx=ctx: lib.usb_reap_async_nocancel(ctx, 100))
                a.call("usb_free_async", LIMIT_CALL_S, lambda ctx=ctx: lib.usb_free_async(ctypes.pointer(ctx)))
            self.ctxs = []
            if self.claimed:
                self.claimed = False
                n = self.target.interface
                a.call("usb_release_interface", LIMIT_CALL_S, lambda: lib.usb_release_interface(h, n))
        except HelperError as exc:
            log.warning("relay %s: release: %s", self.rid, exc.message)
        finally:
            with contextlib.suppress(HelperError):
                a.call("usb_close", LIMIT_CALL_S, lambda: lib.usb_close(h))
            self.h = None

    # -- bulk IN (reader thread) ------------------------------------------------------------------------------
    def _fail(self, code: str, message: str, **details: Any) -> None:
        if self.error is None and not self.stop.is_set():
            self.error = HelperError(code, message, details=details or None)

    def _reader(self) -> None:
        lib, ctxs, bufs, size = self.lib, self.ctxs, self.bufs, self.read_size
        try:
            for ctx, buf in zip(ctxs, bufs):
                rc = lib.usb_submit_async(ctx, buf, size)
                if rc < 0:
                    self._fail("usb.io", f"usb_submit_async returned {rc}", rc=rc)
                    return
            i, n = 0, len(ctxs)
            while not self.stop.is_set():
                rc = lib.usb_reap_async_nocancel(ctxs[i], REAP_POLL_MS)
                if rc == -L.ETIMEDOUT:
                    continue
                if rc < 0:
                    self._fail("transport.lost", f"bulk IN transfer failed ({rc}): the phone left the bus or the "
                               "interface was lost", rc=rc)
                    return
                t = time.perf_counter()
                data = ctypes.string_at(bufs[i], rc) if rc else b""
                rc2 = lib.usb_submit_async(ctxs[i], bufs[i], size)  # keep the queue full before handing on
                if rc:
                    self._push(data, t)
                else:
                    self.zero_length += 1
                if rc2 < 0:
                    self._fail("transport.lost", f"usb_submit_async returned {rc2}", rc=rc2)
                    return
                i = (i + 1) % n
        except Exception as exc:  # noqa: BLE001 - reported as the relay's result
            log.exception("relay %s reader", self.rid)
            self._fail("internal", f"relay reader: {type(exc).__name__}")
        finally:
            self.done.set()
            if self.on_done is not None:
                self.on_done()

    def _push(self, data: bytes, t: float) -> None:
        n = len(data)
        if len(self.first_in) < FIRST_PACKETS:
            self.first_in.append({"len": n, "hex": data[:16].hex(), "t_ms": int((time.monotonic() - self.t_open) * 1000)})
        if self.t_first is None:
            self.t_first = t
        self.t_last = t
        self.window.append((t, n))
        self.window_bytes += n
        while self.window and self.window[0][0] < t - 1.0:
            self.window_bytes -= self.window.popleft()[1]
        offset = self.offset
        self.offset += n
        self.in_transfers += 1

        def written() -> None:
            dt = time.perf_counter() - t
            self.latency.append(dt)
            if dt > self.lat_max:
                self.lat_max = dt

        b0 = time.perf_counter()
        ok = self.data_out.send_blocking(self.stream_id, offset, data, stop=self.stop.is_set, on_written=written)
        b = time.perf_counter() - b0
        if b > 0.001:
            self.blocked_s += b
        if not ok and not self.stop.is_set():
            self._fail("data.unavailable", "the data-out pipe is closed")
            self.stop.set()

    # -- bulk OUT (relay worker thread) -----------------------------------------------------------------------
    def write(self, payload: bytes) -> int:
        rc = self.lib.usb_bulk_write(self.h, self.target.ep_out, payload, len(payload), WRITE_TIMEOUT_MS)
        if rc < 0:
            self.out_errors += 1
        else:
            self.out_bytes += rc
            self.out_transfers += 1
        return rc

    # -- counters ---------------------------------------------------------------------------------------------
    def stats(self) -> dict:
        lat = sorted(self.latency)

        def q(f: float) -> Optional[float]:
            return round(lat[min(len(lat) - 1, int(f * len(lat)))] * 1000, 3) if lat else None

        span = (self.t_last - self.t_first) if self.t_first is not None and self.t_last is not None else 0.0
        now = time.perf_counter()
        recent = self.window_bytes if self.t_last is not None and now - self.t_last < 1.0 else 0
        return {
            "relay": self.rid, "device": self.dev.filename, "serial": self.dev.serial, **self.target.to_wire(),
            "read_size": self.read_size, "reads": self.reads, "uptime_ms": int((time.monotonic() - self.t_open) * 1000),
            "in": {"bytes": self.offset, "transfers": self.in_transfers, "zero_length": self.zero_length,
                   "mb_per_s": round(self.offset / span / 1e6, 3) if span > 0 else None,
                   "mb_per_s_last_1s": round(recent / 1e6, 3), "blocked_ms": int(self.blocked_s * 1000)},
            "out": {"bytes": self.out_bytes, "transfers": self.out_transfers, "errors": self.out_errors},
            "latency_ms": {"count": len(lat), "p50": q(0.5), "p99": q(0.99),
                           "max": round(self.lat_max * 1000, 3) if lat else None},
            "first_in": list(self.first_in),
            **({"notes": dict(self.notes)} if self.notes else {}),
        }


class RelayEntry:
    def __init__(self, relay: Relay) -> None:
        self.relay = relay
        self.close_requested = asyncio.Event()
        self.reason = "closed"


# -- op handlers ------------------------------------------------------------------------------------------------
def _target(args: dict) -> tuple[Optional[str], Optional[str]]:
    return _str_arg(args, "udid"), _str_arg(args, "device")


async def op_usb_list(ctx: "JobContext", args: dict) -> dict:
    access = ctx.helper.usb
    m = Match.from_args(args)
    devs = await asyncio.to_thread(access.scan)
    busy = {e.relay.dev.filename: rid for rid, e in ctx.helper.relays.items()}
    return {"devices": [u.to_wire(m, busy.get(u.filename)) for u in devs], "library": access.library_info()}


async def op_usb_activate(ctx: "JobContext", args: dict) -> dict:
    access = ctx.helper.usb
    enable = args.get("enable")
    if not isinstance(enable, bool):
        raise bad_args("enable must be a boolean", field="enable")
    wait_ms = _int_arg(args, "wait_ms", 15_000, 0, MAX_ACTIVATE_WAIT_MS)
    m = Match.from_args(args)
    udid, device = _target(args)
    u = await asyncio.to_thread(access.find, udid, device)
    if any(e.relay.dev.filename == u.filename for e in ctx.helper.relays.values()):
        raise HelperError("usb.busy", "a relay is open on this phone; close it first")
    rc, took = await asyncio.to_thread(access.vendor_request, u, L.INDEX_ENABLE if enable else L.INDEX_DISABLE)
    result: dict[str, Any] = {"device": u.filename, "serial": u.serial, "enable": enable, "rc": rc,
                              "accepted": rc >= 0, "took_ms": took, "reappeared": None}
    if not wait_ms:
        return result
    t0 = time.monotonic()
    end = min(t0 + wait_ms / 1000, t0 + ctx.job.time_left() - 0.5)
    key = norm_serial(u.serial) if u.serial else None
    result["reappeared"] = False
    while time.monotonic() < end:
        await asyncio.sleep(WAIT_POLL_S)
        with contextlib.suppress(HelperError):
            for d in await asyncio.to_thread(access.scan):
                same = (key is not None and d.serial is not None and norm_serial(d.serial) == key) or \
                       (key is None and d.filename == u.filename)
                if same and d.phone and (d.find(m) is not None) == enable:
                    result.update(reappeared=True, after_ms=int((time.monotonic() - t0) * 1000), device=d.filename,
                                  configuration=d.configuration, interface=(t.to_wire() if (t := d.find(m)) else None))
                    return result
    result["after_ms"] = int((time.monotonic() - t0) * 1000)
    return result


async def op_usb_relay(ctx: "JobContext", args: dict) -> dict:
    helper = ctx.helper
    access = helper.usb
    dout = ctx.data_out()
    m = Match.from_args(args)
    udid, device = _target(args)
    itf = _int_arg(args, "interface", None, 0, 255)
    ep_in = _int_arg(args, "ep_in", None, 0x81, 0x8F)
    ep_out = _int_arg(args, "ep_out", None, 0x01, 0x0F)
    if (itf is None) != (ep_in is None) or (itf is None) != (ep_out is None):
        raise bad_args("interface, ep_in and ep_out go together", field="interface")
    read_size = _int_arg(args, "read_size", DEFAULT_READ_SIZE, 512, MAX_PAYLOAD)
    reads = _int_arg(args, "reads", DEFAULT_READS, 1, 16)
    window = _int_arg(args, "out_window", DEFAULT_OUT_WINDOW, 4096, 64 * 1024 * 1024)
    out_sid = _int_arg(args, "out_stream", None, 1, 0xFFFFFFFF)
    configure = args.get("configure", "never")
    if configure not in ("never", "if_unconfigured"):
        raise bad_args("configure must be never or if_unconfigured", field="configure")
    clear_halt = args.get("clear_halt", False)
    if not isinstance(clear_halt, bool):
        raise bad_args("clear_halt must be a boolean", field="clear_halt")
    din = ctx.data_in() if out_sid is not None else None

    u = await asyncio.to_thread(access.find, udid, device)
    if any(e.relay.dev.filename == u.filename for e in helper.relays.values()):
        raise HelperError("usb.busy", "a relay is already open on this phone")
    if itf is not None:
        target = Target(itf, ep_in, ep_out)  # type: ignore[arg-type]
    else:
        found = u.find(m)
        if found is None:
            raise HelperError("usb.no_interface", "the phone's current configuration has no interface with that "
                              "class/subclass/protocol and a bulk IN + OUT pair (is the capture mode on?)",
                              details={"configuration": u.configuration, "descriptors": u.configs is not None})
        target = found
    sid = dout.new_stream_id()
    relay = Relay(access, u, target, rid=ctx.job.rid, read_size=read_size, reads=reads, configure=configure,
                  clear_halt=clear_halt, data_out=dout, stream_id=sid)
    opening = loop_open = asyncio.get_running_loop().run_in_executor(None, relay.open)
    try:
        await asyncio.shield(opening)
    except asyncio.CancelledError:
        def cleanup(f: "asyncio.Future[None]") -> None:  # the open finished after the request ended: undo it
            if not f.cancelled() and f.exception() is None:
                threading.Thread(target=relay.close, name="relay-undo", daemon=True).start()

        loop_open.add_done_callback(cleanup)
        raise
    entry = RelayEntry(relay)
    helper.relays[ctx.job.rid] = entry
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def reader_done() -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(lambda: done.done() or done.set_result(None))

    relay.on_done = reader_done
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"relay-out-{ctx.job.rid}")
    stream = None
    reason = "closed"
    error: Optional[HelperError] = None
    tasks: list[asyncio.Future[Any]] = []
    try:
        if din is not None:
            stream = din.open_stream(out_sid, UNBOUNDED)
            stream.grant(window)
        first: dict[str, Any] = {"relay": ctx.job.rid, "stream": sid, "device": u.filename, "serial": u.serial,
                                 "configuration": u.configuration, **target.to_wire(), "notes": dict(relay.notes)}
        if stream is not None:
            first.update(out_stream=out_sid, credit=stream.granted)
        ctx.progress(first)
        relay.start()

        async def pump_out() -> str:
            assert stream is not None
            while True:
                flags, _offset, payload = await stream.read()
                if flags & FLAG_ERROR:
                    raise HelperError(payload.decode("utf-8", "replace") or "data.flow_violation",
                                      "the bulk OUT stream failed")
                if payload:
                    rc = await asyncio.wait_for(loop.run_in_executor(executor, relay.write, payload), WRITE_LIMIT_S)
                    if rc < 0:
                        code = "usb.io" if rc == -L.ETIMEDOUT else "transport.lost"
                        raise HelperError(code, f"bulk OUT transfer failed ({rc})", details={"rc": rc})
                    if stream.granted - stream.arrived < window // 2:
                        ctx.progress({"stream": out_sid, "credit": stream.grant(window)})
                if flags & FLAG_END:
                    return "host_end"

        tasks = [done, loop.create_task(entry.close_requested.wait())]
        if stream is not None:
            tasks.append(loop.create_task(pump_out()))
        finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if done in finished:
            error = relay.error or HelperError("internal", "relay reader stopped")
        elif tasks[1] in finished:
            reason = entry.reason
        else:
            try:
                reason = tasks[2].result()
            except asyncio.TimeoutError:
                error = HelperError("timeout", "a bulk OUT write did not return in time")
            except HelperError as exc:
                error = exc
    finally:
        for t in tasks[1:]:
            t.cancel()
        helper.relays.pop(ctx.job.rid, None)
        if stream is not None and din is not None:
            din.close_stream(out_sid)
        closing = loop.run_in_executor(None, relay.close)
        with contextlib.suppress(BaseException):
            await asyncio.shield(closing)
        executor.shutdown(wait=False)
        end_code = error.code if error is not None else None
        task = asyncio.current_task()
        if end_code is None and task is not None and task.cancelling():
            end_code = "cancelled"
        if end_code is None:
            with contextlib.suppress(HelperError):
                await dout.end(sid, relay.offset)
        else:
            dout.end_nowait(sid, relay.offset, end_code)
    stats = relay.stats()
    if error is not None:
        error.details = {**(error.details or {}), "stats": stats}
        raise error
    return {"reason": reason, **stats}


def relay_close(helper: Any, args: dict) -> dict:
    target = args.get("relay")
    if not isinstance(target, str):
        raise bad_args("relay must be the id of a usb.relay request", field="relay")
    entry = helper.relays.get(target)
    if entry is None:
        return {"found": False}
    entry.close_requested.set()
    return {"found": True}


async def close_all(helper: Any, reason: str, limit_s: float = 2.5) -> None:
    """Ask every relay to close and wait (bounded) until each has released its interface."""
    entries = list(helper.relays.values())
    for e in entries:
        e.reason = reason
        e.close_requested.set()
    end = time.monotonic() + limit_s
    while any(not e.relay.closed.is_set() or e.relay.rid in helper.inflight for e in entries) and \
            time.monotonic() < end:
        await asyncio.sleep(0.02)


def relay_status(helper: Any) -> dict:
    return {"relays": [e.relay.stats() for e in helper.relays.values()]}
