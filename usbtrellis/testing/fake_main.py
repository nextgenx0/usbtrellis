# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Test-build entry point: the real helper process wired to the fake device layer.

This is the command-line switch that exists only in test builds: it lives in the testing package,
which release builds exclude, so the release executable has no way to select fakes.
"""

from __future__ import annotations

import asyncio
import sys

from ..cli import EXIT_STARTUP, EXIT_USAGE, _fatal, build_parser, setup_logging
from ..platform_io import fd_from_inherited, make_non_inheritable, set_binary
from ..server import Helper
from ..usb.relay import UsbAccess
from .fakes import FakeConnector, FakeDevice
from .fakeusb import FakeLibusb0


def main() -> int:
    parser = build_parser()
    parser.add_argument("--fake-unresponsive", action="store_true", help="device never answers")
    parser.add_argument("--fake-usb", metavar="SCENARIO.json",
                        help="direct USB access through the scripted libusb0 stand-in (usbtrellis.testing.fakeusb)")
    try:
        ns = parser.parse_args()
    except SystemExit:
        return EXIT_USAGE
    setup_logging()
    set_binary(0)
    set_binary(1)
    try:  # same pipe handling as the release command line (Windows passes HANDLE values)
        data_in = fd_from_inherited(ns.data_in, readable=True) if ns.data_in is not None else None
        data_out = fd_from_inherited(ns.data_out, readable=False) if ns.data_out is not None else None
    except (OSError, ValueError) as exc:
        return _fatal("data.unavailable", f"bad pipe handle: {type(exc).__name__}", EXIT_STARTUP)
    for fd in (data_in, data_out):
        if fd is not None:
            make_non_inheritable(fd)
    device = FakeDevice(ns.udid or "00008110-000A1B2C3D4E5F60")
    if ns.fake_unresponsive:
        device.faults.set("open_link", hang=True)
    helper = Helper(mode="utility" if ns.utility else "session", udid=ns.udid, transport=ns.transport,
                    stdin_fd=0, stdout_fd=1, data_in_fd=data_in, data_out_fd=data_out,
                    connector=FakeConnector(device),
                    usb=UsbAccess((lambda: FakeLibusb0.from_file(ns.fake_usb)) if ns.fake_usb else None,
                                  unavailable="started without --fake-usb"))
    return asyncio.run(helper.run())


if __name__ == "__main__":
    sys.exit(main())
