<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Copyright (c) 2026 usbtrellis contributors -->
# usbtrellis

An open-source toolkit for testing iOS device connectivity and control protocols over USB on Windows and Linux.

It contains:

- **The helper** (`usbtrellis/`, `usbtrellis-helper`): one process per phone that a client (any front end: a
  script, a test console, a GUI) starts to control an iPhone or iPad over USB or Wi-Fi: touch, keys, text, hardware
  buttons, display orientation, device information, apps, files and crash logs, system log, Wi-Fi sync and
  developer-disk-image handling. It speaks JSON lines on stdin/stdout and binary frames on two inherited pipes
  ([PROTOCOL.md](PROTOCOL.md)), and uses the public classes of
  [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) 11.67.2 for everything on the device side.
- **The USB bulk relay** (`usbtrellis/usb/`, Windows): ops that list phones through libusb-win32, switch the
  screen-capture USB configuration on and off, and relay the raw bytes of a vendor interface (by default the
  screen-capture interface) between the phone and the client over the data pipes, with flow control and
  throughput/latency counters. It does not interpret the bytes and works without Apple's service.
- **The test console** (`tools/drive.py`): starts the helper, forwards the JSON lines you type (or a script),
  prints everything with millisecond timestamps and saves transcripts.
- **The libusb-win32 activation tool** (`tools/usb_activate.py`, Windows only): lists the Apple devices an existing
  libusb-win32 filter driver can see and sends the vendor control request that switches a phone into (and out of)
  its screen-capture USB configuration, as documented by
  [quicktime_video_hack](https://github.com/danielpaulus/quicktime_video_hack). It loads `libusb0.dll` at run time
  and installs nothing.
- **The device test kit** (`testkit/`): a double-click Windows kit built by CI (frozen helper, console,
  `usb_activate` and `libusb0.dll`) that records the PC's setup, tries the USB mode switch and runs a read-only
  helper session, then zips the results. No Python and no administrator rights needed.
- **The device test checklist** ([DEVICE_TEST_CHECKLIST.md](DEVICE_TEST_CHECKLIST.md)): every acceptance test that
  needs a real phone.

usbtrellis is an independent project. It is **not affiliated with, endorsed or sponsored by Apple Inc.** iPhone,
iPad, iOS, iTunes and Xcode are trademarks of Apple Inc.

## Requirements

- **iOS 17.4 or later** for control sessions (the helper uses the CoreDeviceProxy tunnel over lockdown, which needs
  17.4; older versions are refused with `device.unsupported_os`).
- **Developer Mode** on the phone (Settings > Privacy & Security > Developer Mode, then restart). If the entry is
  missing, the `devmode.reveal` op makes it appear. Many services also need the developer disk image mounted; the
  helper never downloads it (see `ddi.mount` in [PROTOCOL.md](PROTOCOL.md)).
- The phone must be unlocked and trust the computer.
- Windows: Apple's USB driver and usbmux service (installed with Apple Devices or iTunes); Bonjour for Wi-Fi
  discovery. Linux: `usbmuxd`.
- Python 3.12 or 3.13 to run from source.

## Run it

```
python -m venv .venv
.venv/bin/pip install -e ".[test]"                               # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest -q                                    # fake-device suite, no phone needed
.venv/bin/python -m usbtrellis --protocol 1 --utility            # device listing only
.venv/bin/python tools/drive.py --utility                        # the same through the console
.venv/bin/python tools/drive.py --udid <UDID> --transport usb    # interactive console against a real phone
```

`tools/drive.py` starts the helper with both data pipes, sends `session.hello`, forwards the JSON lines you type,
prints everything with millisecond timestamps, saves data-out streams under `out/` and sends files on data-in with
`:put STREAM FILE`. `USBTRELLIS_HELPER_LOG=DEBUG` raises the helper's stderr log level.

Windows builds: CI builds the helper as a onedir program (`.github/workflows/helper-exe.yml`, details in
[packaging/BUILD.md](packaging/BUILD.md)) and the test kit (`.github/workflows/test-kit.yml`); a tag `vX.Y.Z`
creates a draft GitHub release with both, the SBOM, the licence report, the source zip and `SHA256SUMS`
(`.github/workflows/release.yml`). How to download and use them: top of
[DEVICE_TEST_CHECKLIST.md](DEVICE_TEST_CHECKLIST.md) and `testkit/START_HERE.txt`.

## Protocol summary

- Control lines: requests `{"v":1,"id","op","args","epoch"?,"deadline_ms"?}` get exactly one response
  `{"v":1,"re","ok","result"|"error","timing"}`, optionally preceded by progress messages. Inputs
  (`input.touch`, `input.keys`, `input.button`, `input.release_all`) carry `n` instead of `id` and are answered only
  when rejected (`input_rejected`). Events: `hello` (always the first line), `state`, `display`, `log`,
  `input_backlog`, `input_failed`, `proto_error`, `fatal`.
- Handshake: `session.hello {"version":1}`; anything else first gets `proto.handshake_required`.
- Session states: `starting`, `waiting_device`, `needs_user` (unlock, trust, Developer Mode, image, camera, Wi-Fi),
  `preparing`, `ready` (with an epoch), `reconnecting`, `stopped`. Requests and inputs can name the epoch they were
  made for; stale ones are refused.
- Lanes with fixed concurrency and queue sizes keep slow work (an upload, a log stream) away from input, `ping` and
  `cancel`; a full lane answers `busy` at once.
- Bulk bytes (file reads/writes, `.ipa` upload, the USB relay) travel only on the data pipes, framed with a 20-byte
  header and flow-controlled by credit.
- USB bulk relay (`usb.list`, `usb.activate`, `usb.relay`, `usb.relay.close`; also in utility mode): see
  "USB bulk relay" in PROTOCOL.md.
- Shutdown: stdin EOF or `session.close` releases all held input, ends every request with `session.ended`, and exits
  within 3 s.

The full description is [PROTOCOL.md](PROTOCOL.md).

## Layout

| Path | Contents |
|---|---|
| `usbtrellis/cli.py`, `__main__.py` | command line, exit codes, logging |
| `usbtrellis/server.py` | handshake, dispatch, epochs, deadlines, inline ops, input routing, shutdown |
| `usbtrellis/iothreads.py`, `platform_io.py` | stdin reader and stdout writer threads, inherited pipe handles |
| `usbtrellis/bulk.py` | data-pipe frames, credit, stream bookkeeping |
| `usbtrellis/lanes.py` | lanes, jobs, queue/running deadlines, cancel with abort grace |
| `usbtrellis/session.py` | session and recovery state machine |
| `usbtrellis/inputpipe.py` | touch coalescing, keys, button timeline, backlog monitor |
| `usbtrellis/clock.py` | minimum waits checked against the monotonic clock |
| `usbtrellis/fsops.py`, `winnames.py` | file ops, version tokens, Windows-name mapping |
| `usbtrellis/logs.py`, `ops.py` | log streaming; op table and handlers |
| `usbtrellis/usb/` | `libusb0.dll` declarations (shared with `tools/usb_activate.py`), USB listing, mode switch and bulk relay |
| `usbtrellis/device/api.py` | interfaces every capability is written against |
| `usbtrellis/device/pmd3.py` | the only module that touches pymobiledevice3 |
| `usbtrellis/testing/` | fake device, scripted `libusb0` stand-in (`fakeusb.py`), in-process harness, fake entry point (`--fake-usb SCENARIO.json`); refuses to import in frozen builds |
| `tests/` | pytest suite against the fake device (one test also starts the real backend without a device); `test_process.py` drives a separate helper process and also runs against the frozen test bundle (`USBTRELLIS_FAKE_EXE`) |
| `tools/drive.py` | test console (not part of the helper build; saves transcripts under `logs/`) |
| `tools/usb_activate.py` | Windows only: libusb-win32 screen-capture mode switch (`libusb0.dll` pinned in `packaging/libusb-win32.lock`, notices in `tools/THIRD_PARTY_NOTICES.md`); not part of the helper build |
| `packaging/` | locks, PyInstaller specs, SBOM/licence report, release check, smoke test ([BUILD.md](packaging/BUILD.md)) |
| `testkit/` | `run-tests.cmd`, its PowerShell actions and session scripts, `START_HERE.txt`, `LICENCES.txt` |

## Status

CI runs the fake-device suite on Linux and Windows (Python 3.12 and 3.13). The pymobiledevice3 adapter
(`device/pmd3.py`) still needs to be confirmed on real hardware: places that need confirmation are marked
`VERIFY ON DEVICE`, and [DEVICE_TEST_CHECKLIST.md](DEVICE_TEST_CHECKLIST.md) lists the tests.

Not done yet:

- `screen.start`/`screen.stop` answer `unsupported`.
- The USB relay has run only against the scripted `libusb0` stand-in; claiming the capture interface through a
  libusb-win32 filter on a real phone is still to be confirmed (`configure: "if_unconfigured"` exists for the case
  where libusb0 does not know the device's configuration).
- iOS 17.0-17.3 over USB (needs the RemotePairing-over-USB tunnel path); refused with `device.unsupported_os`.
- Wi-Fi sessions go through the public RemotePairing tunnel only; the lockdown-over-network fallback is not wired.
- A soak harness and memory/CPU measurements. The frozen Windows build runs only the process-level conformance
  tests (`tests/test_process.py`) and the smoke test; the in-process suite runs from source.

Notes on pymobiledevice3 use: only public classes and functions are called (`tests/test_security.py` checks that the
ones used still exist). One attribute without documentation is relied on: a `UserspaceRsdTunnel` whose `rsd` becomes
`None` is treated as closed. AFC times have microsecond resolution in practice, so version tokens built from
`mtime_ns` change on any write that AFC reports.

## Licence

GPL-3.0-or-later ([LICENSE](LICENSE)); every source file carries an SPDX header. Third-party components:

- pymobiledevice3 (GPL-3.0-or-later) and its dependencies are bundled into the Windows build; the build lists each
  one with its licence in `THIRD_PARTY_LICENSES.txt`, `licence-report.md` and a CycloneDX SBOM.
- libusb-win32 1.4.0.2 (`libusb0.dll`, LGPL) is shipped unmodified next to the helper and in the test kit and
  loaded at run time; see [tools/THIRD_PARTY_NOTICES.md](tools/THIRD_PARTY_NOTICES.md). The kernel driver is not
  shipped.
- quicktime_video_hack (MIT) is cited as the public documentation of the USB mode-switch request; no code from it is
  included.

Two components pulled in by pymobiledevice3 need care in binary builds (details: "Licence findings" in
[packaging/BUILD.md](packaging/BUILD.md)):

- symbolicator-server declares no licence, so no build contains it. In the Windows bundle and the test kit,
  crash report ops (`crash.collect`, the `crash` file root) therefore answer `unsupported`; running from source
  with the full dependency set keeps them working.
- The prebuilt `wintun.dll` is under WireGuard's Prebuilt Binaries License, whose text ships next to the DLL and in
  `THIRD_PARTY_LICENSES.txt`.

Releases are created as drafts so a maintainer can review them before publishing.
