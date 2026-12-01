# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
# PyInstaller spec: Windows onedir RELEASE build of the helper. See BUILD.md. Run from the repository root:
#     pyinstaller --clean --noconfirm packaging/usbtrellis-helper.spec
# The test-flavoured bundle (fake device, never released) is packaging/usbtrellis-helper-test.spec.
import json
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

HELPER = os.path.abspath(os.path.join(SPECPATH, ".."))  # noqa: F821 - SPECPATH is provided by PyInstaller
sys.path.insert(0, HELPER)  # usbtrellis is built from the source tree, not installed

# pymobiledevice3 imports many modules lazily (by name), so collect all of them; its package data (resources/)
# is needed at run time. Distribution metadata of pymobiledevice3 and every dependency is copied because several of
# them call importlib.metadata.version() when imported (found by the frozen smoke test: pyimg4), and the hello event
# reports pymobiledevice3's version.
hiddenimports = collect_submodules("pymobiledevice3") + collect_submodules("usbtrellis",
                                                                          filter=lambda m: ".testing" not in m)
datas = collect_data_files("pymobiledevice3") + copy_metadata("pymobiledevice3", recursive=True)
datas += [(os.path.join(HELPER, "LICENSE"), ".")]
binaries = []
if sys.platform == "win32":
    # pytun_pmd3 (imported by pymobiledevice3's tunnel code) loads wintun.dll from its package folder with ctypes when
    # imported, which PyInstaller cannot see (found by the frozen smoke test). Only the x64 build is needed; its
    # licence file goes along (Wintun prebuilt-binaries licence, see BUILD.md "Licence findings").
    import importlib.util

    _wintun = os.path.join(importlib.util.find_spec("pytun_pmd3").submodule_search_locations[0], "wintun")
    binaries.append((os.path.join(_wintun, "bin", "amd64", "wintun.dll"),
                     os.path.join("pytun_pmd3", "wintun", "bin", "amd64")))
    datas.append((os.path.join(_wintun, "LICENSE.txt"), os.path.join("pytun_pmd3", "wintun")))
    # The Wintun Prebuilt Binaries License travels with the DLL: also right next to wintun.dll.
    datas.append((os.path.join(_wintun, "LICENSE.txt"), os.path.join("pytun_pmd3", "wintun", "bin", "amd64")))

# symbolicator-server declares no licence, so no build may contain it (BUILD.md "Licence findings"). pymobiledevice3
# requires it (through apple-symbols[remote]) only for crash report symbolication; without it the helper answers
# crash report ops with "unsupported". packaging/check_release.py fails if any part of it gets in.
LEFT_OUT_MODULES = ["symbolicator_server"]
datas = [d for d in datas if "symbolicator" not in d[0].lower()]

a = Analysis(  # noqa: F821
    [os.path.join(HELPER, "packaging", "entry.py")],
    pathex=[HELPER],
    hiddenimports=hiddenimports,
    binaries=binaries,
    datas=datas,
    # No test hooks in release builds. usbtrellis.testing also refuses to import when sys.frozen is set.
    excludes=["usbtrellis.testing", "pytest", "_pytest", "tkinter"] + LEFT_OUT_MODULES,
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,  # onedir
    name="usbtrellis-helper",
    console=True,  # stdin/stdout are the control channel; the host starts it with CREATE_NO_WINDOW
    upx=False,
    debug=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="usbtrellis-helper", upx=False)  # noqa: F821

# Source of every bundled file, for the SBOM and licence report (packaging/bundle_report.py). Written next to the
# bundle folder, not inside it.
with open(os.path.join(DISTPATH, "usbtrellis-helper.manifest.json"), "w", encoding="utf-8") as f:  # noqa: F821
    json.dump({"pure": [[n, s] for n, s, _ in a.pure], "binaries": [[n, s] for n, s, _ in a.binaries],
               "datas": [[n, s] for n, s, _ in a.datas], "scripts": [[n, s] for n, s, _ in a.scripts],
               "bootloader": exe._bootloader_file("run", ".exe" if sys.platform == "win32" else "")}, f, indent=0)
