<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Copyright (c) 2026 usbtrellis contributors -->
# Windows onedir build

CI builds it: `.github/workflows/helper-exe.yml`, on pull requests, and on every push through
`.github/workflows/test-kit.yml`, which reuses it (so each push builds the bundle once). The steps below are what that
workflow runs, so the same build can be repeated by hand on Windows 11 x64 with CPython 3.13 (the version CI builds
with; 3.12 also works). Run every command from the repository root.

| File | Purpose |
|---|---|
| `build.in` / `build.lock` | runtime dependency (pymobiledevice3 11.67.2) and the build toolchain (PyInstaller 6.22.3), every wheel pinned by SHA-256 |
| `tools.in` / `tools.lock` | CI-only tools that never enter the bundle: pytest, cyclonedx-python-lib (SBOM schema check) |
| `usbtrellis-helper.spec`, `entry.py` | the release bundle; also writes `dist\usbtrellis-helper.manifest.json` (source of every bundled file) |
| `usbtrellis-helper-test.spec`, `entry_fake.py`, `rthook_test_bundle.py`, `NOT-FOR-RELEASE.txt` | TEST-ONLY bundle wired to the fake device; never released |
| `bundle_report.py` | CycloneDX 1.5 SBOM, licence report, `THIRD_PARTY_LICENSES.txt`, `SOURCE.txt`, `LICENSE` into the bundle |
| `validate_sbom.py` | checks the SBOM against the official CycloneDX 1.5 schema |
| `fetch_libusb0.py` | downloads `libusb0.dll` and its LGPL text pinned by `libusb-win32.lock` (helper bundle and test kit) |
| `check_release.py` | reads the built executable's embedded archives and the folder; fails on test/fake/pytest content |
| `smoke_test.py` | start-up, hello, ping latency, no-device state, sockets, shutdown and exit codes of the built exe |

## Steps

1. Environments, installed only from the locks (wheels only, no dependency resolution at install time):
   ```
   py -3.13 -m venv ..\.build-venv
   ..\.build-venv\Scripts\python -m pip install --require-hashes --only-binary :all: --no-deps -r packaging\build.lock
   ..\.build-venv\Scripts\python -m pip check
   py -3.13 -m venv ..\.tools-venv
   ..\.tools-venv\Scripts\python -m pip install --require-hashes --only-binary :all: --no-deps -r packaging\tools.lock
   ```
2. Build: `..\.build-venv\Scripts\pyinstaller --clean --noconfirm packaging\usbtrellis-helper.spec`. Output:
   `dist\usbtrellis-helper\usbtrellis-helper.exe` plus `_internal\` (about 270 MB; pymobiledevice3 is collected whole because
   it imports most of its modules by name).
3. Licences and SBOM:
   ```
   ..\.build-venv\Scripts\python packaging\bundle_report.py --manifest dist\usbtrellis-helper.manifest.json ^
       --bundle dist\usbtrellis-helper --sbom out\usbtrellis-helper-sbom.cdx.json --report out\licence-report.md --commit <sha>
   ..\.tools-venv\Scripts\python packaging\validate_sbom.py out\usbtrellis-helper-sbom.cdx.json
   ```
   Every bundled file is traced to the installed distribution that owns it, to CPython, to the Microsoft C++
   runtime, to Wintun or to the PyInstaller bootloader/run-time hooks; only components with files in the bundle are listed.
   The script exits 1 when a licence is known to be GPL-incompatible or a file cannot be attributed. Licences it
   cannot classify are listed under "manual review" (see "Licence findings" below).
4. libusb-win32 for the USB relay: `..\.build-venv\Scripts\python packaging\fetch_libusb0.py dist\usbtrellis-helper`
   and `copy tools\THIRD_PARTY_NOTICES.md dist\usbtrellis-helper\THIRD_PARTY_NOTICES-libusb-win32.md`.
   Release check: `..\.build-venv\Scripts\python packaging\check_release.py dist\usbtrellis-helper`.
5. Smoke test: `..\.build-venv\Scripts\python packaging\smoke_test.py dist\usbtrellis-helper\usbtrellis-helper.exe --json out\smoke-test.json`.
   On a PC without Apple's service it expects `waiting_device` with `transport.usbmux_unavailable`; with Apple
   Devices installed and no phone attached, `device.not_found`.
6. Corresponding source: `git archive --format=zip --prefix=usbtrellis-source/ -o out\usbtrellis-helper-source-<sha>.zip HEAD`.
7. Code signing is not done in CI; sign `usbtrellis-helper.exe` yourself if your distribution needs it.

The TEST-ONLY bundle: `pyinstaller --clean --noconfirm --distpath dist-test --workpath build-test
packaging\usbtrellis-helper-test.spec`, then `set USBTRELLIS_FAKE_EXE=<full path>\usbtrellis-helper-TEST-fakes.exe` and
`..\.tools-venv\Scripts\python -m pytest -q tests\test_process.py`. Without the variable the same tests start
`python -m usbtrellis.testing.fake_main` (the normal CI suite does that).

## CI artifacts

- `usbtrellis-helper-win64-<sha10>` (release job): `usbtrellis-helper-<version>-win64.zip` (the bundle folder, with `LICENSE`,
  `THIRD_PARTY_LICENSES.txt` and `SOURCE.txt` next to the exe), `usbtrellis-helper-sbom.cdx.json`, `licence-report.md`,
  `smoke-test.json`, `usbtrellis-helper-source-<sha10>.zip`, `bundle-files.sha256` (every file inside the bundle),
  `drive.py`, `DEVICE_TEST_CHECKLIST.md`, `SHA256SUMS` (every other file in the artifact; `sha256sum -c SHA256SUMS`).
- `usbtrellis-helper-TEST-ONLY-fakes-NOT-FOR-RELEASE-<sha>` (test-bundle job, kept 7 days): the fake-device bundle.
  It never talks to a phone. Do not ship or hand it out.

## Updating the locks

Review every change to a lock. pymobiledevice3 stays at exactly 11.67.2 until the adapters are re-verified.
With [uv](https://github.com/astral-sh/uv) (resolves for every platform and Python 3.12+ at once):

```
uv pip compile packaging/build.in --universal --python-version 3.12 --only-binary :all: --generate-hashes --no-annotate -o packaging/build.lock
uv pip compile packaging/tools.in --universal --python-version 3.12 --only-binary :all: --generate-hashes --no-annotate -o packaging/tools.lock
```

Then rebuild and read the new licence report: `bundle_report.py` keeps hand-checked licence overrides per exact
version, so a version bump of such a package puts it back under manual review.

## Licence findings (pymobiledevice3 11.67.2 dependency tree, lock of 2026-12-01)

- Nothing known to be incompatible with GPL-3.0-or-later. Several bundled packages are GPL-3.0-or-later
  (pymobiledevice3, pmd-pytcp, pmd-net-*, pytun-pmd3, opack2, ipsw-parser, pygnuutils, pyiosbackup), one is
  LGPL-3.0-only (pylzss); PyInstaller's bootloader is GPL-2.0-or-later with its bootloader exception and its
  run-time hooks are Apache-2.0. PyInstaller itself (GPL-2.0) is only a build tool and is not in the bundle.
- **symbolicator-server 0.7.0 has no licence at all** (none in its metadata, its wheel or its GitHub repository),
  so nobody may redistribute it, and **no build contains it**. pymobiledevice3 requires it (through
  `apple-symbols[remote]`), so it stays in `build.lock` (pip would otherwise refuse the environment), but both
  PyInstaller specs exclude the `symbolicator_server` module and its metadata, the test kit freezes `drive.py` and
  `usb_activate.py` with `--exclude-module symbolicator_server`, and `check_release.py` (release bundle) and
  `check_release.py --licence-only` (whole test kit) fail if any symbolicator module, file or metadata is present.
  Effect: `pymobiledevice3.services.crash_reports` cannot be imported in the frozen builds (it imports
  `pycrashreport`, which imports `apple_symbols.remote`, which imports symbolicator-server), so `crash.collect` and
  every file op on the `crash` root answer `unsupported` with a message saying why. Everything else, including
  the `media` root, is unaffected. Running from source with the full dependency set keeps crash reports working.
- **wintun.dll** (inside pytun-pmd3, loaded with ctypes as soon as pymobiledevice3's tunnel code is imported) is
  under WireGuard LLC's proprietary "Prebuilt Binaries License": redistribution is allowed only alongside software
  that uses it through `wintun.h`, and it is not free software. pytun-pmd3 and pymobiledevice3 (both
  GPL-3.0-or-later) ship it the same way. The helper itself never creates a TUN adapter (it uses the userspace
  tunnel), but the import needs the DLL. The licence text ships with the DLL, as that licence requires:
  `_internal/pytun_pmd3/wintun/LICENSE.txt` and a copy right next to the DLL in `.../wintun/bin/amd64/LICENSE.txt`,
  and its full text is in `THIRD_PARTY_LICENSES.txt`; `check_release.py` and `bundle_report.py` fail without them.
  Whether a GPL-3.0 section 7 additional permission for Wintun should be added to the helper's licence notice is
  still open. The report lists it under "manual review".
- remotezip2 0.0.2 declares GPL-3.0 in its metadata but ships an MIT licence file; either is compatible.
- ASGIMiddlewareStaticFile and ASGIWebDAV declare no licence in metadata; their licence files are MIT.
