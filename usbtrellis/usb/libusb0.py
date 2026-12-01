# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""ctypes declarations for libusb-win32's ``libusb0.dll`` (release 1.4.0.2, public API of ``lusb0_usb.h``).

The DLL (LGPL) is loaded at run time from an absolute path; nothing of it is compiled in. ``lusb0_usb.h`` wraps its
structures in ``pshpack1.h`` / ``poppack.h``, so every structure here is byte-packed. Only these functions are used:
usb_init, usb_find_busses, usb_find_devices, usb_get_busses, usb_open, usb_close, usb_control_msg,
usb_get_string_simple, usb_set_configuration (only when a client asks for it), usb_claim_interface,
usb_release_interface, usb_clear_halt, usb_bulk_write, usb_bulk_setup_async, usb_submit_async,
usb_reap_async_nocancel, usb_cancel_async, usb_free_async. Nothing here resets a device.

The same functions are offered by the test package's ``fakeusb`` module (a scripted stand-in built from the same
structures), which is how the code that uses them is tested on Linux.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Optional

APPLE_VID = 0x05AC
# iPhone / iPad / iPod touch product IDs are 0x12xx; other Apple USB devices (keyboards, adapters) are never sent
# the vendor request.
PHONE_PID_MASK, PHONE_PID_VALUE = 0xFF00, 0x1200

# quicktime_video_hack (MIT, github.com/danielpaulus/quicktime_video_hack, commit d81396e2,
# screencapture/activator.go): vendor control transfer to the device, bmRequestType 0x40, bRequest 0x52, wValue 0,
# wIndex 2 to enable the screen-capture configuration, wIndex 0 to disable it, no data stage.
REQ_TYPE_VENDOR_OUT = 0x40
REQ_CAPTURE = 0x52
INDEX_ENABLE, INDEX_DISABLE = 2, 0
# USB 2.0 specification 9.4.2 GET_CONFIGURATION: standard, device to host, one byte.
REQ_TYPE_STD_IN, REQ_GET_CONFIGURATION = 0x80, 0x08
# Interface class/subclass/protocol of the screen-capture interface (quicktime_video_hack, usbadapter.go:
# vendor-specific class 0xFF, subclass 0x2A; the protocol byte seen on devices is 0xFF).
CAPTURE_CLASS, CAPTURE_SUBCLASS, CAPTURE_PROTOCOL = 0xFF, 0x2A, 0xFF

# libusb-win32 returns negative error numbers from its own errno list; 116 is its "transfer timed out".
ETIMEDOUT = 116

LIBUSB_PATH_MAX = 512  # lusb0_usb.h


class UsbDeviceDescriptor(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("bLength", ctypes.c_ubyte), ("bDescriptorType", ctypes.c_ubyte), ("bcdUSB", ctypes.c_ushort),
                ("bDeviceClass", ctypes.c_ubyte), ("bDeviceSubClass", ctypes.c_ubyte),
                ("bDeviceProtocol", ctypes.c_ubyte), ("bMaxPacketSize0", ctypes.c_ubyte),
                ("idVendor", ctypes.c_ushort), ("idProduct", ctypes.c_ushort), ("bcdDevice", ctypes.c_ushort),
                ("iManufacturer", ctypes.c_ubyte), ("iProduct", ctypes.c_ubyte), ("iSerialNumber", ctypes.c_ubyte),
                ("bNumConfigurations", ctypes.c_ubyte)]


class UsbEndpointDescriptor(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("bLength", ctypes.c_ubyte), ("bDescriptorType", ctypes.c_ubyte),
                ("bEndpointAddress", ctypes.c_ubyte), ("bmAttributes", ctypes.c_ubyte),
                ("wMaxPacketSize", ctypes.c_ushort), ("bInterval", ctypes.c_ubyte), ("bRefresh", ctypes.c_ubyte),
                ("bSynchAddress", ctypes.c_ubyte), ("extra", ctypes.POINTER(ctypes.c_ubyte)),
                ("extralen", ctypes.c_int)]


class UsbInterfaceDescriptor(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("bLength", ctypes.c_ubyte), ("bDescriptorType", ctypes.c_ubyte),
                ("bInterfaceNumber", ctypes.c_ubyte), ("bAlternateSetting", ctypes.c_ubyte),
                ("bNumEndpoints", ctypes.c_ubyte), ("bInterfaceClass", ctypes.c_ubyte),
                ("bInterfaceSubClass", ctypes.c_ubyte), ("bInterfaceProtocol", ctypes.c_ubyte),
                ("iInterface", ctypes.c_ubyte), ("endpoint", ctypes.POINTER(UsbEndpointDescriptor)),
                ("extra", ctypes.POINTER(ctypes.c_ubyte)), ("extralen", ctypes.c_int)]


class UsbInterface(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("altsetting", ctypes.POINTER(UsbInterfaceDescriptor)), ("num_altsetting", ctypes.c_int)]


class UsbConfigDescriptor(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("bLength", ctypes.c_ubyte), ("bDescriptorType", ctypes.c_ubyte), ("wTotalLength", ctypes.c_ushort),
                ("bNumInterfaces", ctypes.c_ubyte), ("bConfigurationValue", ctypes.c_ubyte),
                ("iConfiguration", ctypes.c_ubyte), ("bmAttributes", ctypes.c_ubyte), ("MaxPower", ctypes.c_ubyte),
                ("interface", ctypes.POINTER(UsbInterface)), ("extra", ctypes.POINTER(ctypes.c_ubyte)),
                ("extralen", ctypes.c_int)]


class UsbBus(ctypes.Structure):
    pass


class UsbDevice(ctypes.Structure):
    pass


UsbDevice._pack_ = 1
UsbDevice._fields_ = [("next", ctypes.POINTER(UsbDevice)), ("prev", ctypes.POINTER(UsbDevice)),
                      ("filename", ctypes.c_char * LIBUSB_PATH_MAX), ("bus", ctypes.POINTER(UsbBus)),
                      ("descriptor", UsbDeviceDescriptor), ("config", ctypes.POINTER(UsbConfigDescriptor)),
                      ("dev", ctypes.c_void_p), ("devnum", ctypes.c_ubyte), ("num_children", ctypes.c_ubyte),
                      ("children", ctypes.c_void_p)]
UsbBus._pack_ = 1
UsbBus._fields_ = [("next", ctypes.POINTER(UsbBus)), ("prev", ctypes.POINTER(UsbBus)),
                   ("dirname", ctypes.c_char * LIBUSB_PATH_MAX), ("devices", ctypes.POINTER(UsbDevice)),
                   ("location", ctypes.c_ulong), ("root_dev", ctypes.POINTER(UsbDevice))]


class TimeLimit(Exception):
    pass


def bounded(what: str, limit_s: float, fn: Callable[[], Any]) -> Any:
    """Run one library call in a worker thread; raise TimeLimit if it does not return in time (the thread is left)."""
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
    """libusb0.dll next to the frozen program, or in the repository root when running from source."""
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), "libusb0.dll")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "libusb0.dll")


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


_C = ctypes
_SIGNATURES: dict[str, tuple[list[Any], Any]] = {
    "usb_init": ([], None),
    "usb_find_busses": ([], _C.c_int),
    "usb_find_devices": ([], _C.c_int),
    "usb_get_busses": ([], _C.POINTER(UsbBus)),
    "usb_open": ([_C.POINTER(UsbDevice)], _C.c_void_p),
    "usb_close": ([_C.c_void_p], _C.c_int),
    "usb_control_msg": ([_C.c_void_p, _C.c_int, _C.c_int, _C.c_int, _C.c_int, _C.c_char_p, _C.c_int, _C.c_int],
                        _C.c_int),
}
# Used by the helper's relay; usb_activate needs only the ones above.
_RELAY_SIGNATURES: dict[str, tuple[list[Any], Any]] = {
    "usb_get_string_simple": ([_C.c_void_p, _C.c_int, _C.c_char_p, _C.c_size_t], _C.c_int),
    "usb_set_configuration": ([_C.c_void_p, _C.c_int], _C.c_int),
    "usb_claim_interface": ([_C.c_void_p, _C.c_int], _C.c_int),
    "usb_release_interface": ([_C.c_void_p, _C.c_int], _C.c_int),
    "usb_clear_halt": ([_C.c_void_p, _C.c_uint], _C.c_int),
    "usb_bulk_write": ([_C.c_void_p, _C.c_int, _C.c_char_p, _C.c_int, _C.c_int], _C.c_int),
    "usb_bulk_setup_async": ([_C.c_void_p, _C.POINTER(_C.c_void_p), _C.c_ubyte], _C.c_int),
    "usb_submit_async": ([_C.c_void_p, _C.c_char_p, _C.c_int], _C.c_int),
    "usb_reap_async_nocancel": ([_C.c_void_p, _C.c_int], _C.c_int),
    "usb_cancel_async": ([_C.c_void_p], _C.c_int),
    "usb_free_async": ([_C.POINTER(_C.c_void_p)], _C.c_int),
}


def load_library(path: str, *, relay: bool = False) -> Any:
    """Load libusb0.dll from an absolute path and declare the functions used (AttributeError if one is missing)."""
    lib = ctypes.CDLL(os.path.abspath(path))
    sigs = dict(_SIGNATURES)
    if relay:
        sigs.update(_RELAY_SIGNATURES)
    for name, (argtypes, restype) in sigs.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = argtypes, restype
    return lib


# -- descriptors ------------------------------------------------------------------------------------------------
@dataclass
class Endpoint:
    address: int
    attributes: int
    max_packet: int

    @property
    def bulk(self) -> bool:
        return self.attributes & 0x3 == 0x2

    @property
    def is_in(self) -> bool:
        return bool(self.address & 0x80)


@dataclass
class Interface:
    number: int
    alt: int
    cls: int
    subclass: int
    protocol: int
    endpoints: list[Endpoint] = field(default_factory=list)


@dataclass
class Config:
    value: int
    interfaces: list[Interface] = field(default_factory=list)


def read_configs(dev: Any) -> Optional[list[Config]]:
    """Every configuration descriptor libusb0 read for ``dev`` (a POINTER(UsbDevice)); None if they look wrong."""
    d = dev.contents
    n = d.descriptor.bNumConfigurations
    if not d.config or not 0 < n <= 16:
        return None
    out: list[Config] = []
    for ci in range(n):
        c = d.config[ci]
        if c.bLength < 9 or c.bDescriptorType != 2 or c.bNumInterfaces > 32 or (c.bNumInterfaces and not c.interface):
            return None
        cfg = Config(c.bConfigurationValue)
        for ii in range(c.bNumInterfaces):
            itf = c.interface[ii]
            if not 0 < itf.num_altsetting <= 16 or not itf.altsetting:
                return None
            for ai in range(itf.num_altsetting):
                a = itf.altsetting[ai]
                if a.bLength < 9 or a.bDescriptorType != 4 or a.bNumEndpoints > 30 or (a.bNumEndpoints and not a.endpoint):
                    return None
                eps = []
                for ei in range(a.bNumEndpoints):
                    e = a.endpoint[ei]
                    if e.bLength < 7 or e.bDescriptorType != 5:
                        return None
                    eps.append(Endpoint(e.bEndpointAddress, e.bmAttributes, e.wMaxPacketSize))
                cfg.interfaces.append(Interface(a.bInterfaceNumber, a.bAlternateSetting, a.bInterfaceClass,
                                                a.bInterfaceSubClass, a.bInterfaceProtocol, eps))
        out.append(cfg)
    return out


def walk(lib: Any) -> list[tuple[Any, str]]:
    """(POINTER(UsbDevice), bus name) for every device in libusb0's current lists (after usb_find_devices)."""
    out = []
    bus = lib.usb_get_busses()
    guard = 0
    while bus and guard < 1024:
        dev = bus.contents.devices
        while dev and guard < 1024:
            guard += 1
            out.append((dev, bus.contents.dirname.decode("ascii", "replace")))
            dev = dev.contents.next
        bus = bus.contents.next
    return out
