# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""tools/usb_activate.py against an in-memory stand-in for libusb0.dll (real ctypes structures, fake functions)."""

import ctypes
import importlib.util
import os

import pytest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "usb_activate.py")
_spec = importlib.util.spec_from_file_location("usb_activate", _PATH)
ua = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ua)


class FakeLib:
    """Builds the bus/device lists libusb0 would return and records every call."""

    def __init__(self, devices, open_ok=True, rc=0, config=3):
        self.calls = []
        self.keep = []
        self.open_ok, self.rc, self.config = open_ok, rc, config
        self.bus = ua.UsbBus()
        self.bus.dirname = b"bus-0"
        prev = None
        for i, (vid, pid) in enumerate(devices):
            d = ua.UsbDevice()
            d.filename = f"\\\\.\\libusb0-{i + 1:04d}".encode()
            d.descriptor.idVendor, d.descriptor.idProduct = vid, pid
            d.descriptor.bNumConfigurations = 4
            self.keep.append(d)
            if prev is None:
                self.bus.devices = ctypes.pointer(d)
            else:
                prev.next = ctypes.pointer(d)
            prev = d

    def usb_init(self):
        self.calls.append("init")

    def usb_find_busses(self):
        self.calls.append("find_busses")
        return 1

    def usb_find_devices(self):
        self.calls.append("find_devices")
        return len(self.keep)

    def usb_get_busses(self):
        return ctypes.pointer(self.bus)

    def usb_open(self, dev):
        self.calls.append(("open", dev.contents.filename))
        return 0x1234 if self.open_ok else None

    def usb_close(self, h):
        self.calls.append(("close", h))
        return 0

    def usb_control_msg(self, h, rtype, req, value, index, buf, size, timeout):
        self.calls.append(("control", rtype, req, value, index, size, timeout))
        if rtype == 0x80:
            buf[0] = bytes([self.config])
            return 1
        return self.rc

    def controls(self):
        return [c for c in self.calls if isinstance(c, tuple) and c[0] == "control"]


def no_sleep(_s):
    pass


def test_struct_layout_matches_lusb0_usb_h():
    # pshpack1: next, prev, char[512], then the pointers / descriptor
    assert ctypes.sizeof(ua.UsbDeviceDescriptor) == 18
    assert ua.UsbBus.devices.offset == 528
    assert ua.UsbDevice.bus.offset == 528
    assert ua.UsbDevice.descriptor.offset == 536
    assert ua.UsbDevice.config.offset == 554


def test_list_reports_apple_devices_and_configuration(capsys):
    lib = FakeLib([(0x046D, 0xC52B), (0x05AC, 0x12A8)])
    assert ua.do_list(lib) == ua.EXIT_OK
    out = capsys.readouterr().out
    assert "devices visible through libusb0: 2" in out
    assert "Apple devices visible through libusb0: 1 (phones: 1)" in out
    assert "PID 12A8" in out and "current configuration: 3" in out
    assert lib.controls() == [("control", 0x80, 0x08, 0, 0, 1, 1000)]  # GET_CONFIGURATION only
    assert ("close", 0x1234) in lib.calls


def test_list_without_filter_says_so():
    lib = FakeLib([(0x046D, 0xC52B)])
    assert ua.do_list(lib) == ua.EXIT_NONE
    assert lib.controls() == []


@pytest.mark.parametrize("enable,index", [(True, 2), (False, 0)])
def test_switch_sends_exactly_the_documented_request(enable, index):
    lib = FakeLib([(0x05AC, 0x12A8)])
    assert ua.do_switch(lib, enable, None, sleep=no_sleep) == ua.EXIT_OK
    assert lib.controls() == [("control", 0x40, 0x52, 0, index, 0, 1000)]
    assert lib.calls[-1] == ("close", 0x1234)


def test_switch_refuses_without_a_phone():
    lib = FakeLib([(0x05AC, 0x0250)])  # an Apple keyboard is never sent the request
    assert ua.do_switch(lib, True, None, sleep=no_sleep) == ua.EXIT_NONE
    assert not any(isinstance(c, tuple) and c[0] == "open" for c in lib.calls)


def test_switch_refuses_when_ambiguous_and_honours_device():
    lib = FakeLib([(0x05AC, 0x12A8), (0x05AC, 0x12AB)])
    assert ua.do_switch(lib, True, None, sleep=no_sleep) == ua.EXIT_AMBIGUOUS
    assert lib.controls() == []
    assert ua.do_switch(lib, True, "\\\\.\\libusb0-0002", sleep=no_sleep) == ua.EXIT_OK
    assert ("open", b"\\\\.\\libusb0-0002") in lib.calls


def test_switch_reports_open_failure_and_request_error():
    assert ua.do_switch(FakeLib([(0x05AC, 0x12A8)], open_ok=False), True, None, sleep=no_sleep) == ua.EXIT_OPEN
    lib = FakeLib([(0x05AC, 0x12A8)], rc=-5)
    assert ua.do_switch(lib, True, None, sleep=no_sleep) == ua.EXIT_REQUEST
    assert lib.calls[-1] == ("close", 0x1234)


def test_countdown_cancel_sends_nothing():
    def interrupt(_s):
        raise KeyboardInterrupt

    lib = FakeLib([(0x05AC, 0x12A8)])
    assert ua.do_switch(lib, True, None, sleep=interrupt) == ua.EXIT_CANCELLED
    assert lib.controls() == []


def test_bounded_call_times_out():
    import threading

    stop = threading.Event()
    with pytest.raises(ua.TimeLimit):
        ua.bounded("stuck", 0.2, lambda: stop.wait(5))
    stop.set()


def test_missing_dll_and_usage(tmp_path):
    assert ua.main(["--list", "--dll", str(tmp_path / "libusb0.dll")]) == ua.EXIT_DLL
    assert ua.main(["--enable", "--disable"]) == ua.EXIT_USAGE
    assert ua.main([]) == ua.EXIT_USAGE
