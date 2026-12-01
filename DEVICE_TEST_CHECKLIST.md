<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Copyright (c) 2026 usbtrellis contributors -->
# Device test checklist (real iPhone + Windows PC)

One item per acceptance test that needs real hardware. The fake-device test suite
already covers the rest. Record every number and every failure; for a failure, keep the console transcript and the
helper's stderr (`set USBTRELLIS_HELPER_LOG=DEBUG`). The pymobiledevice3 adapter has never run against a phone, so expect
the first runs to find adapter bugs; report them rather than working around them.

## Start here: test the Windows build (no Python packaging needed)

CI builds the helper as a Windows program on every push (workflow `test-kit`, which runs `helper-exe`); tagged releases attach the same
build to the GitHub release. You download that build, install Apple's driver, connect a phone and drive the helper from the console `drive.py`. Commands below are
for **Command Prompt** (`cmd.exe`), not PowerShell (PowerShell strips the quotes inside `--options`).

### A. Prerequisites (once per PC and phone)

1. Windows 10 22H2 or Windows 11, x64. No administrator rights needed to run the helper.
2. Apple's USB driver and device service: install **Apple Devices** (Microsoft Store) or **iTunes** (Microsoft
   Store, or the 64-bit installer from apple.com). Connect the phone once and check that Apple Devices / iTunes
   shows it. Wi-Fi tests also need **Bonjour** (installed with iTunes from apple.com).
3. Python 3.12 or 3.13, only for the console (the helper itself contains its own Python):
   `winget install Python.Python.3.13`, or the installer from python.org with "Add python.exe to PATH" ticked.
   Check: `py --version`.
4. The phone: iOS 17.4 or later, unlocked, connected by cable. When it asks "Trust This Computer?", tap **Trust** and
   enter the passcode.
5. Developer Mode: Settings > Privacy & Security > Developer Mode > on, restart, unlock, confirm **Turn On**. If the
   Developer Mode entry is missing, start the console (section C) and send `{"op":"devmode.reveal","args":{}}`;
   the entry then appears (this is also test T-DDI-1).
6. Developer disk image: the helper never downloads or ships it. Until one is mounted, a session stops at
   `needs_user` / `ddi_required`, which is itself a valid first result. If Xcode or another tool has
   mounted the image since the phone last restarted, the helper goes straight to `ready`. To mount it from the
   helper, prepare the image folder described in section 0 step 4 and use the **Mount** item of section 2.

### B. Download and unpack the build

1. From the project's GitHub page: **Releases** > newest release > `usbtrellis-helper-<version>-win64.zip` and
   `SHA256SUMS`; or **Actions** > `test-kit` > newest green run > **Artifacts** > **`usbtrellis-helper-win64-<commit>`**.
   Do **not** use `usbtrellis-helper-TEST-ONLY-fakes-NOT-FOR-RELEASE-...`: it talks to a simulated phone only.
   With the GitHub CLI instead: `gh run download -R <owner>/usbtrellis -p "usbtrellis-helper-win64-*" -D C:\usbtrellis-test`.
2. Unpack (the browser download is a zip of the artifact):
   ```
   mkdir C:\usbtrellis-test
   cd /d C:\usbtrellis-test
   tar -xf "%USERPROFILE%\Downloads\usbtrellis-helper-win64-<commit>.zip"
   certutil -hashfile usbtrellis-helper-0.1.0-win64.zip SHA256
   ```
   The hash must equal the `usbtrellis-helper-0.1.0-win64.zip` line in `SHA256SUMS`. Then
   `tar -xf usbtrellis-helper-0.1.0-win64.zip`. You now have `C:\usbtrellis-test\usbtrellis-helper\usbtrellis-helper.exe` (plus
   `_internal\`, `LICENSE`, `THIRD_PARTY_LICENSES.txt`, `SOURCE.txt`), `drive.py`, `licence-report.md`,
   `smoke-test.json` (CI's numbers for this build) and the source zip.
3. The exe is not code-signed. If antivirus quarantines a file under `_internal\`, restore it and allow the folder;
   report which file it was.

### C. Run

All from `C:\usbtrellis-test`. Every run writes `logs\console-<time>.txt` (the whole transcript) and
`logs\helper-stderr-<time>.txt` (the helper's own log). Type one JSON line per request; `:quit` ends the run.

1. **Installation check (no phone needed):**
   ```
   py drive.py --utility --exe usbtrellis-helper\usbtrellis-helper.exe
   {"op":"devices.list","args":{"network":false}}
   :quit
   ```
   Expect within a few seconds a `hello` line naming `"helper_version":"0.1.0"`, `"pymobiledevice3":"11.67.2"` and
   `"mode":"utility"`, then `{"re":"hello","ok":true,...}`; the `devices.list` answer has `"ok":true` and one
   entry per connected phone with `udid`, `name`, `ios_version`, `trusted`, `connections`. Note the `udid`.
   `"errors":[{"code":"transport.usbmux_unavailable",...}]` means Apple's service is not running (step A2). Last
   line: `helper exited with 0 after N ms` (N under 3000).
2. **Session with the phone over USB:**
   ```
   py drive.py --udid <UDID> --transport usb --exe usbtrellis-helper\usbtrellis-helper.exe --debug --options "{\"spool_dir\":\"C:/usbtrellis-spool\"}"
   ```
   (create `C:\usbtrellis-spool` first; it is the only folder the helper reads images and `.ipa` files from.) Expect
   `hello` with `"mode":"session"` and `"data_pipes":true`, then `state` events: `starting`, `preparing` with
   `phase` `lockdown`, `developer`, `image`, `tunnel`, `services`, `input`, and finally
   `{"state":"ready","epoch":1,...}`. Note the epoch (E in the sections below). Instead of `ready` you may see
   `needs_user` with a `reason`; fix it on the phone and the helper continues by itself within about 2 s:

   | reason | do this |
   |---|---|
   | `unlock` | unlock the phone |
   | `trust` | tap Trust on the phone and enter the passcode |
   | `devmode_off` | step A5 |
   | `ddi_required` | step A6 / section 2 "Mount" |

   `waiting_device` with `device.not_found` means the UDID is wrong or the cable is out; with
   `transport.usbmux_unavailable`, Apple's service is not running.
3. **First checks once `ready`:** `{"op":"ping","args":{}}` (answer within a few ms), `{"op":"device.info","args":{}}`
   (identity, battery, storage), then a tap in the middle of the screen (E = your epoch):
   ```
   {"op":"input.touch","n":1,"epoch":E,"args":{"contacts":[{"finger":0,"phase":"down","x":0.5,"y":0.5}]}}
   {"op":"input.touch","n":2,"epoch":E,"args":{"contacts":[{"finger":0,"phase":"up","x":0.5,"y":0.5}]}}
   ```
   Successful inputs print nothing back; a rejected one prints an `input_rejected` event.
4. **End:** `:quit`. Expect a `state` `stopped` event and `helper exited with 0 after N ms`, N under 3000.
5. Then work through sections 1-12 below the same way (`--transport wifi` for the Wi-Fi items).

### D. What to include in a report

For every run that fails or looks wrong, and once for a good run of steps C1-C4 (attach logs privately or redact
the UDID and phone name before posting them in a public issue):

- `logs\console-<time>.txt` and `logs\helper-stderr-<time>.txt` of that run (`--debug` logs contain the phone's
  name and UDID; nothing else personal);
- the artifact name (`usbtrellis-helper-win64-<commit>`), Windows version (`winver`), phone model and iOS version,
  and whether Apple Devices or iTunes is installed (and its version);
- which checklist item it was and what the phone did (screenshot or short video if it is about input).

## 0. Running from source instead (optional)

1. Windows 11 x64, Python 3.12, Apple Devices (or iTunes) installed so Apple's usbmux service runs; Bonjour installed
   for Wi-Fi tests.
2. In the repository folder: `py -3.12 -m venv .venv`, `.venv\Scripts\pip install pymobiledevice3==11.67.2`.
3. Devices: one Face ID iPhone on the newest public iOS; one Home-button iPhone on iOS 17.4 or later; one iPad.
   Each is trusted by this PC, unlocked, Developer Mode on. Run each section for each device, over USB, then over
   Wi-Fi where it says so.
4. Image folder for `ddi.mount`: a folder from Xcode's `DeveloperDiskImages` for the personalised image,
   containing `Image.dmg`, `Image.dmg.trustcache` and `BuildManifest.plist`. Put it under a spool folder, for
   example `C:\usbtrellis-spool\ddi`.
5. Start the console:
   `.venv\Scripts\python tools\drive.py --udid <UDID> --transport usb --options "{\"spool_dir\":\"C:/usbtrellis-spool\"}"`.
   Lines below in `monospace` are typed into it. Options (`spool_dir`, `auth_gate`, `hide_keyboard`,
   `touch_keepalive_ms`) only take effect through `--options`, because the console sends `session.hello` itself.
   Wait for a `state` event with `"state":"ready"` and note its `epoch` (E below).
6. To use the downloaded build instead of source, add `--exe C:\usbtrellis-test\usbtrellis-helper\usbtrellis-helper.exe` (section C).

Input messages need `n` (any increasing number) and the current `epoch`, for example
`{"op":"input.touch","n":1,"epoch":1,"args":{"contacts":[{"finger":0,"phase":"down","x":0.5,"y":0.5}]}}`.
A tap is a `down` then an `up` line. Coordinates are 0..1 of the panel in its native portrait orientation unless
`"space":"ui"` is added.

## 1. Discovery and connection

- [ ] **T-DISC-1** Two phones on USB, one locked, one never trusted on this PC. Utility console
      (`tools\drive.py --utility`), `{"op":"devices.list","args":{"network":false}}`. Pass: both listed with
      correct `locked`/`trusted` flags, response `running_ms` ≤ 3000.
- [ ] **T-DISC-2** Same, while one phone shows the Trust dialog untouched (its lockdown hangs). Pass: the response
      arrives before the 10 s deadline with the other phone and `"partial":true`.
- [ ] **T-DISC-3** Wi-Fi phone with Wi-Fi sync on, cable unplugged, Bonjour running:
      `{"op":"devices.list","args":{}}` three times. Pass: listed with `network` in `connections` within 5 s, 3/3.
- [ ] **Wi-Fi MAC and name** In T-DISC-1 output, each device has `name` and `wifi_mac`; compare with
      Settings > General > About (useful for matching the phone to AirPlay receivers).
- [ ] **T-CONN-1** USB, phone ready (trusted, Developer Mode on, image mounted). Start the console 20 times;
      record the `took_ms` sums from `starting` to `ready` (or the console timestamps). Pass: p50 ≤ 3 s, p95 ≤ 6 s.
- [ ] **T-CONN-2** Same over Wi-Fi (`--transport wifi`). Pass: p50 ≤ 5 s, p95 ≤ 12 s.
- [ ] **Identity** With two phones on USB, start with the UDID of phone A. Pass: `device.info` identity shows
      phone A's UDID.
- [ ] **iOS 17.0-17.3 phone (if available)** Start over USB. Pass: `stopped` with `device.unsupported_os` (known
      gap), no crash.

## 2. Developer Mode and image

- [ ] **T-DDI-1** Turn Developer Mode off (Settings > Privacy & Security), restart, unlock, start the console.
      Pass: `needs_user` with reason `devmode_off` within 3 s. `{"op":"devmode.reveal","args":{}}` makes the
      Developer Mode switch visible. Turn it on, restart the phone: the helper reaches `ready` with no input from you.
- [ ] **T-DDI-2** Phone restarted (image not mounted), no image supplied, network capture running (Wireshark on the
      PC's network adapter). Pass: `needs_user` with `ddi_required`; capture shows no traffic from the helper to any
      internet host.
- [ ] **Mount** `{"op":"ddi.mount","args":{"dir":"C:\\usbtrellis-spool\\ddi"}}`. Pass: progress messages, then
      `{"mounted":true}`, then `ready`. The capture shows traffic only to the device and Apple's personalisation
      server.
- [ ] **Bad image folder** Copy the folder and delete `Image.dmg.trustcache`; mount it. Pass: `ddi.invalid`, no
      device traffic.

## 3. Touch

- [ ] **T-TOUCH-1** Open a drawing app with a grid. Tap the 9 points (x,y in {0.02, 0.5, 0.98}) in portrait,
      both landscapes and (iPad) upside-down, sending `"space":"ui"` for the rotated cases. Pass: every touch lands
      within 1 % of the panel width/height of the target. This confirms the landscape mapping in `ui_to_panel`
      (VERIFY ON DEVICE). Record the worst error per orientation.
- [ ] **T-TOUCH-2** Multitouch test app: 5 fingers down, 20 moves, all up, using `tools\drive.py --script`. Pass:
      5 separate tracks, no ghost lift, nothing held afterwards.
- [ ] **T-TOUCH-3** Drag for 10 s at 120 Hz over Wi-Fi (scripted moves, `:sleep 8` between them). Pass: the finger
      follows without growing lag; no `input_backlog` event.
- [ ] **T-TOUCH-4** Hold one finger still for 30 s on an app icon (long-press menu). Pass: the menu stays open.
      If it closes, repeat with `--options "{\"touch_keepalive_ms\":1000}"` and record which value works.
- [ ] **T-TOUCH-5** Send a touch with `"x":2`. Pass: `input_rejected`, session stays `ready`, next valid tap works.
- [ ] **Auth gate** For each iOS version available, start with `--options "{\"auth_gate\":\"never\"}"`,
      then `auto`, then `always`. Record which ones accept touches and what the `ready` state event reports in
      `capabilities.auth_gate`. Note any iOS where input works only with the media session open.
- [ ] **Panel switch** Foldable or multi-panel device only: drag on one panel while the client switches panels.
      Pass: the old panel's finger is lifted first; no stuck touch.

## 4. Keyboard and text

- [ ] **T-KEY-1** Notes open with the cursor in a note:
      `{"op":"text.enter","args":{"text":"Hello, World! 123","method":"type"}}`. Pass: exact text, Shift not latched.
      Repeat with a 2000-character ASCII text and record the time (keyboard pacing, VERIFY ON DEVICE).
- [ ] **T-KEY-2** Copy "previous" into the phone clipboard, then
      `{"op":"text.enter","args":{"text":"naïve – 日本語 – emoji 👍 – עברית","method":"paste","restore_clipboard":true}}`.
      Pass: exact text inserted; pasting again on the phone gives "previous" (paste restore delay, VERIFY ON DEVICE).
- [ ] **T-KEY-3** `{"op":"input.keys","n":1,"epoch":E,"args":{"down":[225,4]}}` (Left Shift + A), wait 2 s,
      `{"op":"input.keys","n":2,"epoch":E,"args":{"down":[]}}`. Pass: repeated capital A, nothing stuck. Repeat and
      send `{"op":"input.release_all","n":3,"args":{}}` instead of the empty set: same result.
- [ ] **Keyboard visibility** With `--options "{\"hide_keyboard\":false}"`, note whether typed keys still
      arrive and whether the phone's on-screen keyboard stays visible. Record the answer per iOS version.
- [ ] **Command+Space / Globe** If the client maps them: keys `[227,44]` open Spotlight.

## 5. Buttons

- [ ] **T-BTN-1** `{"op":"input.button","n":1,"epoch":E,"args":{"button":"home","action":"press"}}` goes home 10/10.
      `"action":"double"` opens the App Switcher 10/10, over USB and over Wi-Fi. Two separate `press` lines
      sent back-to-back must give two single presses, never the App Switcher.
- [ ] **T-BTN-2** `"button":"power"` press locks the phone 10/10; `volume_up` and `volume_down` change the volume by
      one step each. Record any press the phone missed (minimum holds, VERIFY ON DEVICE).
- [ ] **T-BTN-3** During a scripted 3 s drag, send a `volume_up` press. Pass: volume changes and the drag continues.
- [ ] **Siri** `"button":"siri"` press (usage 0xCF, VERIFY ON DEVICE). Pass: Siri opens. If it does not, record it.

## 6. Display, information, power

- [ ] **T-DISP-1** `{"op":"display.info","args":{"subscribe":true}}`, then rotate the phone. Pass: a `display`
      event within 500 ms of the rotation finishing, with the new `interface_orientation`. Check `displays[]`
      field values (`native_size` etc.) against the device's real resolution (VERIFY ON DEVICE).
- [ ] **T-INFO-1** `{"op":"device.info","args":{}}` unlocked: identity, battery and storage all filled. Locked:
      identity returns; battery/storage either return or carry `device.locked`.
- [ ] **Power** `{"op":"device.power","args":{"action":"restart"}}`. Pass: `{"requested":"restart"}`, phone
      restarts, session goes `reconnecting` then `ready` with a new epoch after unlock.

## 7. Apps

- [ ] **apps.list** With and without `"system":true`. Check names, bundle ids and versions against the phone
      (AppService field names, VERIFY ON DEVICE).
- [ ] **apps.launch / apps.close** Launch and close Notes. Pass: Notes opens; close returns `closed` ≥ 1.
- [ ] **T-APP-1** Put a 300 MB developer-signed `.ipa` in the spool folder;
      `{"op":"apps.install","args":{"path":"C:\\usbtrellis-spool\\app.ipa"}}`. Pass: progress at least every second,
      done within 60 s. Repeat and `{"op":"cancel","args":{"target":"<that id>"}}` at about 50 %: `cancelled`, the app
      is not installed, and `device.info` storage is back to the figure before the install (the staging folder is
      outside the media root, so it cannot be listed directly).
- [ ] **T-APP-2** Install an unsigned `.ipa`. Pass: `app.install_failed` with the device's reason in `message`.
- [ ] **apps.uninstall** Remove the app installed in T-APP-1. Pass: it disappears from the Home Screen.

## 8. Files

Read results land in `out\stream-<id>.bin`.

- [ ] **T-FS-1** Pick a 1 GB video under `DCIM`;
      `{"op":"fs.read","args":{"path":"DCIM/100APPLE/IMG_0001.MOV"}}`. Pass: ≥ 20 MB/s
      (bytes / `running_ms`); the response `sha256` and the saved file's SHA-256
      (`certutil -hashfile out\stream-1.bin SHA256`) both match a copy taken with Windows Photos. Range read
      (`"offset":500000000,"length":1048576`) first data within 150 ms p95 over 20 tries.
- [ ] **T-FS-2** `{"op":"fs.write","args":{"path":"Downloads/big.bin","stream":7,"length":<size>,"mode":"create"}}`
      then `:put 7 C:\path\big.bin`. Pass: ≥ 15 MB/s. Repeat, cancel at 50 %: neither the destination nor any
      `.usbtrellis-` temporary file exists (`fs.list` on `Downloads`).
- [ ] **T-FS-3** `fs.stat` a file, change it on the phone (or with a second `fs.write` `replace`), then `fs.write`
      `replace` with the old `version` in `expect`. Pass: `fs.precondition_failed`, file unchanged.
- [ ] **T-FS-4** A folder with 5,000 photos: `fs.list` with `"limit":1000`, following `cursor` until absent. Pass:
      all pages in ≤ 3 s total.
- [ ] **T-FS-5** Create `a:b.txt`, `CON`, `trail.`, `Ä.txt`, `ä.txt` in one folder (with `fs.write`
      `"names":"device"`), then `fs.list` with `"names":"windows"`. Pass: five distinct valid Windows names; read,
      rename and delete each through its listed name. Also confirms how iOS handles `Ä.txt` vs `ä.txt` (APFS case
      and normalisation behaviour on the media partition).
- [ ] **T-FS-6** A tree of 2,000 small files: `{"op":"fs.delete","args":{"path":"Downloads/tree","recursive":true}}`.
      Pass: progress at least every second; on a second run, cancel half-way: the `cancelled` error's
      `details.deleted` matches exactly what is gone.
- [ ] **T-FS-7** Read a large file while the phone records a video into the same file path (or while a second
      console writes to it). Pass: `fs.changed_during_read`.
- [ ] **Rename overwrite** `fs.move` onto an existing file with `expect_dest` set. Pass: the destination is replaced
      atomically and no copy of the source remains (AFC rename semantics, VERIFY ON DEVICE).
- [ ] **Links** If the media area shows symbolic links (`fs.stat` `type: link`), check their targets resolve below
      `/var/mobile/Media` (link prefixes, VERIFY ON DEVICE); a link elsewhere gives `fs.link_outside_root`.
- [ ] **Wi-Fi read speed** Read a 200 MB file over Wi-Fi. Pass: ≥ 4 MB/s.
- [ ] **Crash logs** `{"op":"crash.collect","args":{}}`, then `fs.list` with `"root":"crash"` and read one report.
      Running from source only: the Windows build leaves out symbolicator-server, so there both answer
      `unsupported` with a message naming it (Pass for the build: exactly that, and the session stays `ready`).

## 9. Logs

- [ ] **T-LOG-1** `{"op":"logs.start","args":{"level":"info"}}` for 30 min while T-FS-1 runs. Pass: `log` events
      throughout; `dropped` stays 0 unless the console was paused. Filters: `"process":"SpringBoard"` and
      `"contains":"..."` reduce the stream accordingly. `logs.stop` ends it.

## 10. Wi-Fi enablement (consent flow)

- [ ] **T-WIFI-1** Over USB: `{"op":"wifi.status","args":{}}`, then `{"op":"wifi.enable","args":{"enabled":true}}`.
      Pass: `changed:true`, then `wifi.status` shows `wifi_sync:true`. `enabled:false` turns it off again.
- [ ] **T-WIFI-2** Over USB with no wireless pairing yet: `{"op":"wifi.provision","args":{}}`. Pass:
      `{"created":true}`, no Trust prompt on the phone, `wifi.status` then shows `remote_pairing_record:true`, and a
      new console with `--transport wifi` (cable unplugged) reaches `ready`. A second provision returns
      `created:false`. Over Wi-Fi it answers `unsupported`.

## 11. Resilience

- [ ] **USB unplug** Unplug USB mid-drag, wait 10 s, replug. Pass: `reconnecting`, then `ready` (new epoch) within 5 s of
      the phone re-enumerating; no finger stays down.
- [ ] **Loss detection** Pull the cable while idle and while sending moves: `reconnecting` within 2 s idle and 500 ms while
      sending.
- [ ] **Wi-Fi loss** Turn the phone's Wi-Fi off for 1 min during a Wi-Fi session, then on. Pass: `ready` within 10 s
      of the network returning. Repeat: unplug for 2 min then replug.
- [ ] **Release on reconnect** Hold a finger, Shift (`[225]`) and volume down (`"action":"down"`), then unplug and replug.
      Pass: after `ready`, nothing is held on the phone (no Shift latched, volume HUD gone, no stuck touch).
- [ ] **Lock** Lock the phone for 1 min during a session. Pass: `needs_user`/`unlock` (or the session continues);
      after unlocking, `ready` within 3 s.
- [ ] **Reboot** Restart the phone during a session. Pass: `reconnecting`, then `ready` after unlock.
- [ ] **Shutdown** Close the console window (stdin EOF) while a finger is down and a file copy runs. Pass: the
      finger lifts within 200 ms on the phone; the helper exits within 3 s (Task Manager). Repeat with the phone
      unplugged at the same moment.
- [ ] **Two phones** Two phones, two consoles, each dragging and copying a file at the same time. Pass: neither affects the
      other; both copies hash correctly.

## 12. Load and soak

- [ ] **Memory and CPU** During T-FS-1 with a 120 Hz scripted drag and a log stream: Task Manager working set ≤ 150 MB
      steady, ≤ 250 MB peak; CPU ≤ 10 % of one core for the drag, ≤ 1 % idle.
- [ ] **Soak** 8 hours: scripted mix of touch, keys, text, buttons, file reads/writes, listings, logs; unplug once an
      hour; Wi-Fi off/on once an hour. Pass: no crash, no stuck contact or key, every request answered, memory growth
      ≤ 10 MB. (The automated soak harness is not built yet; this is the manual version.)

## 13. Security spot checks

- [ ] **No listening sockets** During a ready session: `Get-NetTCPConnection -State Listen -OwningProcess <helper pid>` and
      `Get-NetUDPEndpoint -OwningProcess <pid>` show nothing (mDNS during `devices.list` is the only allowed UDP).
- [ ] **Network destinations** Network capture over the whole checklist: only the phone, Apple's personalisation server during
      `ddi.mount`, and mDNS. No other hosts.
- [ ] **No typed text in logs** Search the stderr logs of the whole run for the T-KEY-2 text and the clipboard text "previous": not
      present.

## 13a. USB bulk relay (Windows, libusb-win32 filter present)

- [ ] **T-USB-1 Listing** `usb.list` in utility mode shows the phone with its serial number and current configuration;
      `interface` is null in the normal configuration. Nothing changes on the phone.
- [ ] **T-USB-2 Switch** `usb.activate {"enable":true}` answers `reappeared: true` within 15 s with `interface`
      2 / IN 0x86 / OUT 0x05; `{"enable":false}` brings back the normal configuration (`interface` null).
- [ ] **T-USB-3 Passive read** With the capture mode on, `usb.relay` (`clear_halt: true`) for 3 s without sending:
      record whether the claim needed `configure: "if_unconfigured"` (`notes`), bytes received and the first
      transfers (`first_in`). Test kit step 1b1 does exactly this.
- [ ] **T-USB-4 Throughput** With a client that answers the phone's protocol, `session.status` → `usb.relays[0]`
      shows `in.mb_per_s_last_1s` as the stream rate and `latency_ms.p99` < 1 ms while `in.blocked_ms` stays 0.
- [ ] **T-USB-5 Loss** Unplug during a relay: it ends with `transport.lost` within 1 s and the data-out stream gets
      END + ERROR. Plug back in: `usb.list` shows the phone; nothing is left claimed (a new relay opens).
- [ ] **T-USB-6 End** Closing stdin during a relay ends it (`reason: "session_end"`) and the helper exits within 3 s.

## 14. Open questions to answer from these runs

- [ ] **Screen-capture USB mode** While the phone is in its screen-capture USB configuration (test kit step 1,
      `usb_activate.py --enable`), does `devices.list` still show the phone over USB, and does a helper session stay
      `ready`? Record yes/no per iOS.
- [ ] **Auth gate** Matrix from section 3.
- [ ] **Touch keep-alive** Whether it is needed, from T-TOUCH-4.
- [ ] **Double Home** Reliability over Wi-Fi from T-BTN-1.
