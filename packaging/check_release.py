# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Release-bundle content check: no test, fake-device or pytest code inside the built bundle, and nothing that may
not be redistributed (symbolicator-server, which declares no licence; see BUILD.md "Licence findings").

Run with the BUILD environment's Python (it reads the executable's embedded archives with PyInstaller's reader):

    python packaging/check_release.py dist/usbtrellis-helper
    python packaging/check_release.py --licence-only DIR    # any folder of frozen programs, e.g. the test kit

Looks at the actual artifact, not the build inputs: every entry of the executable's embedded PKG and PYZ archives,
base_library.zip, and every file path in the folder.
"""

from __future__ import annotations

import ast
import os
import re
import sys
import zipfile

from PyInstaller.archive.readers import pkg_archive_contents

FORBIDDEN_MODULE = re.compile(r"^(usbtrellis\.testing(\.|$)|pytest(\.|$)|_pytest(\.|$)|rthook_test_bundle$"
                              r"|entry_fake$)")
# Not redistributable: must not appear as a module, a file or a distribution's metadata in any build.
NOT_REDISTRIBUTABLE = re.compile(r"symbolicator", re.I)
FORBIDDEN_PATH = re.compile(r"(^|[\\/])(usbtrellis[\\/]testing|pytest|_pytest)([\\/]|$)|NOT-FOR-RELEASE"
                            r"|usbtrellis-helper-TEST|[\\/]fakes?\.py|fake_main", re.I)
REQUIRED_MODULES = ("usbtrellis.cli", "usbtrellis.server", "usbtrellis.device.pmd3", "pymobiledevice3.lockdown")
REQUIRED_FILES = ("LICENSE", "THIRD_PARTY_LICENSES.txt", "SOURCE.txt")
if sys.platform == "win32":
    REQUIRED_FILES += (os.path.join("_internal", "pytun_pmd3", "wintun", "bin", "amd64", "wintun.dll"),
                       # the Wintun Prebuilt Binaries License must travel with the DLL
                       os.path.join("_internal", "pytun_pmd3", "wintun", "bin", "amd64", "LICENSE.txt"),
                       os.path.join("_internal", "pytun_pmd3", "wintun", "LICENSE.txt"),
                       # libusb-win32 for the USB relay, with its licence and notices (fetch_libusb0.py)
                       "libusb0.dll", "libusb-win32-COPYING_LGPL.txt", "THIRD_PARTY_NOTICES-libusb-win32.md")


def pmd3_modules() -> list[str]:
    """Every pymobiledevice3 module the adapter imports (its warm-up list) must be inside the executable."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "usbtrellis", "device", "pmd3.py")
    for node in ast.parse(open(path, encoding="utf-8").read()).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "_PMD3_MODULES" for t in node.targets):
            return list(ast.literal_eval(node.value))
    raise SystemExit("_PMD3_MODULES not found in usbtrellis/device/pmd3.py")


def archive_names(exe: str) -> list[str]:
    """Module and data entries of a PyInstaller executable and of the base_library.zip next to it."""
    names = list(pkg_archive_contents(exe, recursive=True))
    base_zip = os.path.join(os.path.dirname(exe), "_internal", "base_library.zip")
    if os.path.exists(base_zip):
        names += [n[:-4].replace("/", ".") for n in zipfile.ZipFile(base_zip).namelist() if n.endswith(".pyc")]
    return names


def not_redistributable(top: str) -> list[str]:
    """Every file path under ``top`` and every archive entry of every PyInstaller executable in it."""
    found = []
    for root, _dirs, fnames in os.walk(top):
        for f in fnames:
            path = os.path.join(root, f)
            rel = os.path.relpath(path, top)
            if NOT_REDISTRIBUTABLE.search(rel):
                found.append(f"file: {rel}")
            if f.lower().endswith(".exe") or f in ("usbtrellis-helper", "usbtrellis-helper-TEST-fakes"):
                try:
                    entries = archive_names(path)
                except Exception:  # noqa: BLE001 - not a PyInstaller executable
                    continue
                found += [f"archive entry of {rel}: {n}" for n in entries if NOT_REDISTRIBUTABLE.search(n)]
    return found


def licence_only(top: str) -> int:
    found = not_redistributable(top)
    for p in found:
        print(f"NOT REDISTRIBUTABLE {p}")
    if found:
        return 1
    print(f"{top}: no symbolicator-server module, file or metadata")
    return 0


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--licence-only":
        return licence_only(sys.argv[2])
    bundle = sys.argv[1]
    exe = os.path.join(bundle, "usbtrellis-helper.exe" if sys.platform == "win32" else "usbtrellis-helper")
    names = pkg_archive_contents(exe, recursive=True)
    base_zip = os.path.join(bundle, "_internal", "base_library.zip")
    if os.path.exists(base_zip):
        names += [n[:-4].replace("/", ".") for n in zipfile.ZipFile(base_zip).namelist() if n.endswith(".pyc")]
    problems = [f"archive entry: {n}" for n in names if FORBIDDEN_MODULE.search(n)]
    files = []
    for root, _dirs, fnames in os.walk(bundle):
        for f in fnames:
            files.append(os.path.relpath(os.path.join(root, f), bundle))
    problems += [f"file: {f}" for f in files if FORBIDDEN_PATH.search(f)]
    problems += [f"not redistributable: {p}" for p in not_redistributable(bundle)]
    required = list(REQUIRED_MODULES) + pmd3_modules()
    missing = [m for m in required if m not in names]
    missing += [f for f in REQUIRED_FILES if not os.path.isfile(os.path.join(bundle, f))]
    tpl = os.path.join(bundle, "THIRD_PARTY_LICENSES.txt")
    if sys.platform == "win32" and os.path.isfile(tpl) and \
            "Prebuilt Binaries License" not in open(tpl, encoding="utf-8", errors="replace").read():
        missing.append("Wintun Prebuilt Binaries License text in THIRD_PARTY_LICENSES.txt")
    print(f"checked {len(names)} archive entries ({len(required)} required modules) and {len(files)} files in {bundle}")
    for p in problems:
        print(f"FORBIDDEN {p}")
    for m in missing:
        print(f"MISSING {m}")
    if problems or missing:
        return 1
    print("release bundle OK: no usbtrellis.testing, fakes, pytest, test runtime hook or symbolicator-server; "
          "licences present")
    return 0


if __name__ == "__main__":
    sys.exit(main())
