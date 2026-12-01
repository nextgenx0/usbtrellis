# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Fetch libusb0.dll (x64) and its LGPL text from the official libusb-win32 release, pinned by packaging/libusb-win32.lock.

    python packaging/fetch_libusb0.py DEST_DIR

Writes DEST_DIR/libusb0.dll and DEST_DIR/libusb-win32-COPYING_LGPL.txt after checking the zip's, the DLL's and the
licence text's SHA-256 against the lock. Used by helper-exe.yml (the helper bundle) and test-kit.yml (usb_activate).
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import time
import urllib.request
import zipfile

LOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "libusb-win32.lock")


def lock_values() -> dict[str, str]:
    out = {}
    with open(LOCK, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


def fetch(url: str) -> bytes:
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        except OSError as exc:
            if attempt == 3:
                raise
            print(f"download failed ({exc}); retrying in 5 s", flush=True)
            time.sleep(5)
    raise AssertionError("unreachable")


def check(what: str, data: bytes, want: str) -> None:
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise SystemExit(f"{what}: sha256 {got}, expected {want}")
    print(f"{what}: sha256 {got} OK")


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    dest = sys.argv[1]
    v = lock_values()
    blob = fetch(v["url"])
    check("release zip", blob, v["zip_sha256"])
    z = zipfile.ZipFile(io.BytesIO(blob))
    dll, lic = z.read(v["member"]), z.read(v["licence_member"])
    check("libusb0.dll", dll, v["dll_sha256"])
    check("COPYING_LGPL.txt", lic, v["licence_sha256"])
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "libusb0.dll"), "wb") as f:
        f.write(dll)
    with open(os.path.join(dest, "libusb-win32-COPYING_LGPL.txt"), "wb") as f:
        f.write(lic)
    print(f"libusb-win32 {v['version']}: libusb0.dll and its licence text written to {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
