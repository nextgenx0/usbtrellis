# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Command line.

Session mode:  usbtrellis-helper --udid UDID --transport usb|wifi --protocol 1 --data-in H --data-out H
Utility mode:  usbtrellis-helper --utility --protocol 1

``H`` is an inherited anonymous-pipe HANDLE value on Windows (a file descriptor on POSIX). Release builds have no
other switches: there is no test or fault-injection option.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from typing import Optional, Sequence

from . import HELPER_VERSION, SUPPORTED_PROTOCOLS
from .platform_io import fd_from_inherited, make_non_inheritable, set_binary

EXIT_OK, EXIT_USAGE, EXIT_HANDSHAKE, EXIT_STARTUP, EXIT_INTERNAL = 0, 2, 3, 4, 70
LOG_LEVEL_VARIABLE = "USBTRELLIS_HELPER_LOG"  # the one behaviour-neutral variable the helper reads
UDID_RE = re.compile(r"^[A-Za-z0-9\-]{8,64}$")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="usbtrellis-helper", description=f"usbtrellis helper {HELPER_VERSION}")
    p.add_argument("--utility", action="store_true", help="no device: device listing only")
    p.add_argument("--udid")
    p.add_argument("--transport", choices=("usb", "wifi"))
    p.add_argument("--protocol", type=int, required=True)
    p.add_argument("--data-in", type=int, dest="data_in")
    p.add_argument("--data-out", type=int, dest="data_out")
    return p


def _fatal(code: str, message: str, exit_code: int) -> int:
    line = json.dumps({"v": 1, "ev": "fatal", "t": 0, "data": {"code": code, "message": message}}) + "\n"
    try:
        os.write(1, line.encode())
    except OSError:
        pass
    return exit_code


def setup_logging() -> None:
    level = os.environ.get(LOG_LEVEL_VARIABLE, "INFO").upper()
    logging.basicConfig(stream=sys.stderr, level=getattr(logging, level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # pymobiledevice3 logs device names and UDIDs at INFO; keep them at debug level only
    if level != "DEBUG":
        logging.getLogger("pymobiledevice3").setLevel(logging.WARNING)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        ns = parser.parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    if not ns.utility and (not ns.udid or not ns.transport or not UDID_RE.match(ns.udid)):
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    setup_logging()
    set_binary(0)
    set_binary(1)
    if ns.protocol not in SUPPORTED_PROTOCOLS:
        return _fatal("proto.version_unsupported", f"supported: {list(SUPPORTED_PROTOCOLS)}", EXIT_HANDSHAKE)
    try:
        data_in = fd_from_inherited(ns.data_in, readable=True) if ns.data_in is not None else None
        data_out = fd_from_inherited(ns.data_out, readable=False) if ns.data_out is not None else None
    except (OSError, ValueError) as exc:
        return _fatal("data.unavailable", f"bad pipe handle: {type(exc).__name__}", EXIT_STARTUP)
    for fd in (data_in, data_out):
        if fd is not None:
            make_non_inheritable(fd)

    from .device.pmd3 import Pmd3Connector  # noqa: PLC0415 - heavy import after argument checks
    from .server import Helper  # noqa: PLC0415

    from .usb import libusb0  # noqa: PLC0415
    from .usb.relay import UsbAccess  # noqa: PLC0415

    if sys.platform == "win32":  # libusb0.dll next to the program (frozen) or in the repository root (from source)
        dll = libusb0.default_dll_path()
        usb = UsbAccess(lambda: libusb0.load_library(dll, relay=True), path=dll)
    else:
        usb = UsbAccess(None, unavailable="direct USB access uses libusb0.dll and exists on Windows only")
    helper = Helper(mode="utility" if ns.utility else "session", udid=ns.udid, transport=ns.transport,
                    stdin_fd=0, stdout_fd=1, data_in_fd=data_in, data_out_fd=data_out, connector=Pmd3Connector(),
                    usb=usb)
    try:
        return asyncio.run(helper.run())
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("internal error")
        return EXIT_INTERNAL
