# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
# PyInstaller spec: TEST-ONLY onedir bundle (fake device; NOT FOR RELEASE). Run from the repository root:
#     pyinstaller --clean --noconfirm --distpath dist-test --workpath build-test packaging/usbtrellis-helper-test.spec
# Same collection as the release spec plus usbtrellis.testing, a fake-device entry point and a runtime hook that
# lets the testing package import in a frozen build. CI runs tests/test_process.py against it.
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

HELPER = os.path.abspath(os.path.join(SPECPATH, ".."))  # noqa: F821
sys.path.insert(0, HELPER)

hiddenimports = collect_submodules("pymobiledevice3") + collect_submodules("usbtrellis")
datas = collect_data_files("pymobiledevice3") + copy_metadata("pymobiledevice3", recursive=True)
datas += [(os.path.join(HELPER, "LICENSE"), "."), (os.path.join(HELPER, "packaging", "NOT-FOR-RELEASE.txt"), ".")]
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
    [os.path.join(HELPER, "packaging", "entry_fake.py")],
    pathex=[HELPER],
    hiddenimports=hiddenimports,
    binaries=binaries,
    datas=datas,
    runtime_hooks=[os.path.join(HELPER, "packaging", "rthook_test_bundle.py")],
    excludes=["pytest", "_pytest", "tkinter"] + LEFT_OUT_MODULES,
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="usbtrellis-helper-TEST-fakes", console=True,  # noqa: F821
          upx=False, debug=False)
coll = COLLECT(exe, a.binaries, a.datas, name="usbtrellis-helper-TEST-fakes", upx=False)  # noqa: F821
