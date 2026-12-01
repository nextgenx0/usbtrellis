# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""usb_activate: switch an iPhone's screen-capture USB mode through an existing libusb-win32 filter driver.

    usb_activate --list                   list Apple devices libusb0 can see (read-only)
    usb_activate --enable  [--device F]   send the capture enable request after a 5 s countdown
    usb_activate --disable [--device F]   send the capture disable request after a 5 s countdown
    options: --dll PATH (default: libusb0.dll next to this program)

The request is the one documented by quicktime_video_hack (MIT, github.com/danielpaulus/quicktime_video_hack,
commit d81396e2, screencapture/activator.go): a vendor control transfer to the device, bmRequestType 0x40,
bRequest 0x52, wValue 0, wIndex 2 to enable, wIndex 0 to disable, no data stage. The phone then drops off the bus
and comes back with (or without) its capture configuration.

libusb0.dll (libusb-win32, LGPL-3.0) is loaded at run time with ctypes; nothing of it is compiled in. Only its public
API from lusb0_usb.h (release 1.4.0.2) is used: usb_init, usb_find_busses, usb_find_devices, usb_get_busses, usb_open,
usb_control_msg, usb_close. It works only where the libusb-win32 kernel driver (libusb0.sys) is already attached to
the phone, e.g. as a filter installed by another program; this tool installs nothing, never claims an interface,
never sets a configuration and never resets the device. Every library call runs under a time limit.

Exit codes:
    0  done (--list: at least one Apple device listed; --enable/--disable: the request was accepted)
    2  usage error
    3  no Apple phone visible through libusb0 (filter not present on this PC, or the phone is not connected);
       nothing was sent
    4  libusb0.dll could not be loaded (missing, wrong architecture, or a function is missing)
    5  the phone was found but libusb0 could not open it; nothing was sent
    6  the request returned an error (code printed); after --enable the phone may still switch
    7  several Apple phones are visible; pick one with --device (nothing was sent)
    8  a library call did not return within its time limit
    9  cancelled during the countdown; nothing was sent
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

APPLE_VID = 0x05AC
# iPhone / iPad / iPod touch product IDs are 0x12xx; other Apple USB devices (keyboards, adapters) are never sent
# the vendor request.
PHONE_PID_MASK, PHONE_PID_VALUE = 0xFF00, 0x1200

# quicktime_video_hack, screencapture/activator.go (sendQTConfigControlRequest / sendQTDisableConfigControlRequest).
REQ_TYPE_VENDOR_OUT = 0x40  # host to device, vendor, recipient device
REQ_CAPTURE = 0x52
INDEX_ENABLE, INDEX_DISABLE = 2, 0
# USB 2.0 specification 9.4.2 GET_CONFIGURATION: standard, device to host, one byte.
REQ_TYPE_STD_IN, REQ_GET_CONFIGURATION = 0x80, 0x08

CONTROL_TIMEOUT_MS = 1000
COUNTDOWN_S = 5
LIMIT_SCAN_S = 15.0  # usb_init + usb_find_busses + usb_find_devices
LIMIT_OPEN_S = 5.0
LIMIT_CLOSE_S = 5.0
LIMIT_CONTROL_S = CONTROL_TIMEOUT_MS / 1000 + 4.0
LIMIT_TOTAL_S = 90.0

EXIT_OK, EXIT_USAGE, EXIT_NONE, EXIT_DLL, EXIT_OPEN, EXIT_REQUEST, EXIT_AMBIGUOUS, EXIT_TIME, EXIT_CANCELLED = (
    0, 2, 3, 4, 5, 6, 7, 8, 9)

LIBUSB_PATH_MAX = 512  # lusb0_usb.h


# lusb0_usb.h wraps these in pshpack1.h / poppack.h, so they are byte-packed.
class UsbDeviceDescriptor(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("bLength", ctypes.c_ubyte), ("bDescriptorType", ctypes.c_ubyte), ("bcdUSB", ctypes.c_ushort),
                ("bDeviceClass", ctypes.c_ubyte), ("bDeviceSubClass", ctypes.c_ubyte),
                ("bDeviceProtocol", ctypes.c_ubyte), ("bMaxPacketSize0", ctypes.c_ubyte),
                ("idVendor", ctypes.c_ushort), ("idProduct", ctypes.c_ushort), ("bcdDevice", ctypes.c_ushort),
                ("iManufacturer", ctypes.c_ubyte), ("iProduct", ctypes.c_ubyte), ("iSerialNumber", ctypes.c_ubyte),
                ("bNumConfigurations", ctypes.c_ubyte)]


class UsbBus(ctypes.Structure):
    pass


class UsbDevice(ctypes.Structure):
    pass


UsbDevice._pack_ = 1
UsbDevice._fields_ = [("next", ctypes.POINTER(UsbDevice)), ("prev", ctypes.POINTER(UsbDevice)),
                      ("filename", ctypes.c_char * LIBUSB_PATH_MAX), ("bus", ctypes.POINTER(UsbBus)),
                      ("descriptor", UsbDeviceDescriptor), ("config", ctypes.c_void_p), ("dev", ctypes.c_void_p),
                      ("devnum", ctypes.c_ubyte), ("num_children", ctypes.c_ubyte), ("children", ctypes.c_void_p)]
UsbBus._pack_ = 1
UsbBus._fields_ = [("next", ctypes.POINTER(UsbBus)), ("prev", ctypes.POINTER(UsbBus)),
                   ("dirname", ctypes.c_char * LIBUSB_PATH_MAX), ("devices", ctypes.POINTER(UsbDevice)),
                   ("location", ctypes.c_ulong), ("root_dev", ctypes.POINTER(UsbDevice))]


class TimeLimit(Exception):
    pass


def say(text: str = "") -> None:
    print(text, flush=True)


def bounded(what: str, limit_s: float, fn: Callable[[], Any]) -> Any:
    """Run one library call in a worker thread; a call that does not return in time ends the program (exit 8)."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=run, name=what, daemon=True)
    t.start()
    t.join(limit_s)
    if t.is_alive():
        raise TimeLimit(f"{what} did not return within {limit_s:g} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def default_dll_path() -> str:
    base = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    return os.path.join(base, "libusb0.dll")


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def load_library(path: str) -> Any:
    """Load libusb0.dll from an absolute path and declare the seven functions used."""
    lib = ctypes.CDLL(os.path.abspath(path))
    lib.usb_init.argtypes, lib.usb_init.restype = [], None
    lib.usb_find_busses.argtypes, lib.usb_find_busses.restype = [], ctypes.c_int
    lib.usb_find_devices.argtypes, lib.usb_find_devices.restype = [], ctypes.c_int
    lib.usb_get_busses.argtypes, lib.usb_get_busses.restype = [], ctypes.POINTER(UsbBus)
    lib.usb_open.argtypes, lib.usb_open.restype = [ctypes.POINTER(UsbDevice)], ctypes.c_void_p
    lib.usb_close.argtypes, lib.usb_close.restype = [ctypes.c_void_p], ctypes.c_int
    lib.usb_control_msg.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
    lib.usb_control_msg.restype = ctypes.c_int
    return lib


class Found:
    def __init__(self, dev: Any, bus_name: str) -> None:
        self.dev = dev  # POINTER(UsbDevice), valid until the next usb_find_devices
        d = dev.contents
        self.filename = d.filename.decode("ascii", "replace")
        self.bus = bus_name
        self.vid = d.descriptor.idVendor
        self.pid = d.descriptor.idProduct
        self.bcd = d.descriptor.bcdDevice
        self.configurations = d.descriptor.bNumConfigurations

    @property
    def phone(self) -> bool:
        return self.vid == APPLE_VID and (self.pid & PHONE_PID_MASK) == PHONE_PID_VALUE

    def label(self) -> str:
        return f"{self.filename}  VID {self.vid:04X} PID {self.pid:04X} bcdDevice {self.bcd:04X}"


def scan(lib: Any) -> tuple[int, list[Found]]:
    """usb_init, usb_find_busses, usb_find_devices, then walk usb_get_busses(). Returns (all devices, Apple ones)."""
    def run() -> tuple[int, int, int, list[Found]]:
        lib.usb_init()
        nb = lib.usb_find_busses()
        nd = lib.usb_find_devices()
        total, apple = 0, []
        bus = lib.usb_get_busses()
        guard = 0
        while bus and guard < 1024:
            dev = bus.contents.devices
            while dev and guard < 1024:
                guard += 1
                total += 1
                f = Found(dev, bus.contents.dirname.decode("ascii", "replace"))
                if f.vid == APPLE_VID:
                    apple.append(f)
                dev = dev.contents.next
            bus = bus.contents.next
        return nb, nd, total, apple

    nb, nd, total, apple = bounded("usb_init/usb_find_busses/usb_find_devices", LIMIT_SCAN_S, run)
    say(f"usb_find_busses: {nb}, usb_find_devices: {nd}; devices visible through libusb0: {total}")
    return total, apple


def open_device(lib: Any, f: Found) -> int | None:
    h = bounded("usb_open", LIMIT_OPEN_S, lambda: lib.usb_open(f.dev))
    return h or None


def close_device(lib: Any, h: int) -> None:
    rc = bounded("usb_close", LIMIT_CLOSE_S, lambda: lib.usb_close(h))
    say(f"usb_close: {rc}")


def current_configuration(lib: Any, h: int) -> str:
    buf = ctypes.create_string_buffer(1)
    rc = bounded("usb_control_msg(GET_CONFIGURATION)", LIMIT_CONTROL_S, lambda: lib.usb_control_msg(
        h, REQ_TYPE_STD_IN, REQ_GET_CONFIGURATION, 0, 0, buf, 1, CONTROL_TIMEOUT_MS))
    return str(buf.raw[0]) if rc == 1 else f"unreadable (usb_control_msg returned {rc})"


def do_list(lib: Any) -> int:
    _total, apple = scan(lib)
    phones = [f for f in apple if f.phone]
    say(f"Apple devices visible through libusb0: {len(apple)} (phones: {len(phones)})")
    for f in apple:
        say(f"  {f.label()}  bus {f.bus}  phone={'yes' if f.phone else 'no'}  configurations {f.configurations}")
        h = open_device(lib, f)
        if h is None:
            say("    usb_open failed: current configuration unknown")
            continue
        try:
            say(f"    current configuration: {current_configuration(lib, h)}")
        finally:
            close_device(lib, h)
    if not apple:
        say("libusb-win32 filter not present on this PC (or the phone is not connected): libusb0 sees no Apple device.")
        return EXIT_NONE
    return EXIT_OK


def pick_phone(apple: list[Found], want: str | None) -> tuple[Found | None, int]:
    phones = [f for f in apple if f.phone]
    if want:
        phones = [f for f in phones if f.filename == want]
    if not phones:
        say("No Apple phone visible through libusb0" + (f" with --device {want}" if want else "") +
            ": libusb-win32 filter not present on this PC, or the phone is not connected. Nothing was sent.")
        return None, EXIT_NONE
    if len(phones) > 1:
        say("Several Apple phones are visible; choose one with --device:")
        for f in phones:
            say(f"  {f.label()}")
        say("Nothing was sent.")
        return None, EXIT_AMBIGUOUS
    return phones[0], EXIT_OK


def countdown(what: str, sleep: Callable[[float], None]) -> bool:
    say(f"Sending the {what} request in {COUNTDOWN_S} s. Press Ctrl+C to cancel.")
    try:
        for n in range(COUNTDOWN_S, 0, -1):
            say(f"  {n}")
            sleep(1.0)
    except KeyboardInterrupt:
        say("Cancelled; nothing was sent.")
        return False
    return True


def do_switch(lib: Any, enable: bool, want: str | None, sleep: Callable[[float], None] = time.sleep) -> int:
    what = "enable" if enable else "disable"
    _total, apple = scan(lib)
    f, code = pick_phone(apple, want)
    if f is None:
        return code
    say(f"Phone: {f.label()}, configurations {f.configurations}")
    if not countdown(what, sleep):
        return EXIT_CANCELLED
    h = open_device(lib, f)
    if h is None:
        say("usb_open failed; nothing was sent.")
        return EXIT_OPEN
    index = INDEX_ENABLE if enable else INDEX_DISABLE
    try:
        say(f"usb_control_msg(0x{REQ_TYPE_VENDOR_OUT:02X}, 0x{REQ_CAPTURE:02X}, wValue 0, wIndex {index}, no data, "
            f"timeout {CONTROL_TIMEOUT_MS} ms) at {time.strftime('%H:%M:%S')}")
        t0 = time.monotonic()
        rc = bounded(f"usb_control_msg({what})", LIMIT_CONTROL_S, lambda: lib.usb_control_msg(
            h, REQ_TYPE_VENDOR_OUT, REQ_CAPTURE, 0, index, None, 0, CONTROL_TIMEOUT_MS))
        say(f"result: {rc} after {int((time.monotonic() - t0) * 1000)} ms")
    finally:
        close_device(lib, h)
    if rc < 0:
        say(f"The {what} request returned error {rc}." + (
            " quicktime_video_hack notes that the enable request sometimes reports an error and the phone still"
            " switches; check whether it re-appears in capture mode." if enable else ""))
        return EXIT_REQUEST
    say(f"The {what} request was accepted. The phone now drops off the bus and comes back in "
        f"{'its screen-capture' if enable else 'its normal'} configuration.")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="usb_activate", description="Screen-capture USB mode through libusb-win32 "
                                 "(GPL-3.0-or-later; loads the LGPL libusb0.dll).")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true", help="list Apple devices libusb0 can see (read-only)")
    g.add_argument("--enable", action="store_true", help="send the capture enable request (wIndex 2)")
    g.add_argument("--disable", action="store_true", help="send the capture disable request (wIndex 0)")
    ap.add_argument("--device", help="libusb0 device name from --list, when several phones are connected")
    ap.add_argument("--dll", help="libusb0.dll to load (default: the copy next to this program)")
    try:
        a = ap.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK

    # Whole-run limit on top of the per-call limits.
    watchdog = threading.Timer(LIMIT_TOTAL_S, lambda: (say(f"time limit: the run took over {LIMIT_TOTAL_S:g} s"),
                                                     os._exit(EXIT_TIME)))
    watchdog.daemon = True
    watchdog.start()

    say(f"usb_activate {time.strftime('%Y-%m-%d %H:%M:%S')}, Python {sys.version.split()[0]}, "
        f"{'64' if sys.maxsize > 2**32 else '32'}-bit")
    path = os.path.abspath(a.dll or default_dll_path())
    if not os.path.isfile(path):
        say(f"libusb0.dll not found: {path}")
        return EXIT_DLL
    say(f"libusb0.dll: {path}, sha256 {sha256_of(path)}")
    system_copy = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "libusb0.dll")
    if os.path.isfile(system_copy) and os.path.normcase(system_copy) != os.path.normcase(path):
        say(f"also present (installed by another program, not used): {system_copy}, sha256 {sha256_of(system_copy)}")
    try:
        lib = load_library(path)
    except (OSError, AttributeError) as exc:
        say(f"libusb0.dll could not be loaded: {exc}")
        return EXIT_DLL
    say("libusb0.dll loaded")
    try:
        if a.list:
            return do_list(lib)
        return do_switch(lib, a.enable, a.device)
    except TimeLimit as exc:
        say(f"time limit: {exc}")
        sys.stdout.flush()
        os._exit(EXIT_TIME)  # the stuck call keeps its thread; do not wait for it


if __name__ == "__main__":
    sys.exit(main())
