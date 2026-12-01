<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Copyright (c) 2026 usbtrellis contributors -->
# usbtrellis helper protocol, version 1

This file describes what the helper implements: process model, framing, handshake, ops with their arguments and
results, events, bulk frames and error codes. A client (any front end that starts the helper) needs nothing else.
If the helper's behaviour and this file disagree, please report it.

## Process and command line

```
usbtrellis-helper --protocol 1 --udid UDID --transport usb|wifi --data-in H --data-out H   (session mode)
usbtrellis-helper --protocol 1 --utility                                                     (utility mode)
```

`H` is an inherited anonymous-pipe HANDLE value on Windows and a file descriptor on POSIX. `--data-in` is the pipe
the helper reads, `--data-out` the one it writes. Exit codes: 0 normal, 2 bad command line, 3 handshake failed
(`proto.version_unsupported`), 4 fatal start-up error (a `fatal` event was written first), 70 internal error.
The only environment variable read is `USBTRELLIS_HELPER_LOG` (DEBUG, INFO, WARNING or ERROR; stderr log level).

## Framing

- One JSON object per line, UTF-8, `\n`-terminated, at most 1 MiB (1,048,576 bytes) without the newline.
- Longer line: `proto.too_large` response if a valid `id` can be read from the first part of the line, otherwise a
  `proto_error` event. The reader drops bytes until the next newline and carries on.
- Invalid UTF-8, invalid JSON, a non-object, or a request whose `id` is not valid: `proto_error` event with
  `{"reason": "invalid_utf8"|"invalid_json"|"not_object"|"bad_id"|"too_large"|..., ...}`; for `bad_id` the data
  also quotes `id` and `op`, truncated to 80 characters.
- `id`: `^[A-Za-z0-9_.-]{1,64}$`. A second request with an id that is still in flight gets `proto.duplicate_id`; the
  first one continues.

## Message shapes

- Requests: `{"v":1,"id":ID,"op":OP,"args":{...},"epoch"?:E,"deadline_ms"?:N}`. Responses:
  `{"v":1,"re":ID,"ok":true,"result":{...}}` or `{"v":1,"re":ID,"ok":false,"error":ERR}`, exactly one per request.
  Events: `{"v":1,"ev":NAME,"t":MS,"data":{...}}`.
- `ERR` is `{"code","message","retryable","phase"?,"details"?}`.
- Every response carries `"timing": {"queued_ms": N, "running_ms": N}`.
- Error objects carry `"phase": "queued"|"running"` on `timeout` and `cancelled`, and on errors raised while running.
- Progress messages: `{"v":1,"re":ID,"progress":{...}}`. For streamed ops they carry `stream` and either `bytes`
  (transferred so far), `credit` (data-in: cumulative bytes the host may send), or op-specific fields listed below.

## Handshake

The first stdout line is always the `hello` event:

```
{"v":1,"ev":"hello","t":0,"data":{"protocols":[1],"helper_version":"0.1.0","pymobiledevice3":"11.67.2",
 "python":"3.12.x","mode":"session"|"utility","transport":"usb"|"wifi"|null,"capabilities":[...],
 "limits":{"max_line":1048576,"lanes":{...},"frame_header":"<IIQI","frame_payload_max":1048576,
           "data_pipes":true,"max_fingers":5,"max_text_bytes":65536}}}
```

Every request before `session.hello` gets `proto.handshake_required` (inputs get an `input_rejected` event).
`session.hello` args: `{"version":1,"options":{...}?}`. Options:

| Option | Values | Meaning |
|---|---|---|
| `spool_dir` | absolute existing directory | the only place `apps.install`/`ddi.mount` may read host files from |
| `auth_gate` | `auto` (default), `always`, `never` | whether input opens the public `touch_session` media gate first |
| `hide_keyboard` | bool, default true | use the public virtual keyboard (hides the phone keyboard) |
| `touch_keepalive_ms` | 0-10000, 0 = off | re-send held contacts after this idle time |

A version other than 1 gets `proto.version_unsupported` with `details.supported`, then the helper exits with code 3.
Result: `{"version":1,"mode":...,"session":{state, epoch, ...}?}`.

## Epochs

`state` events carry `epoch` when `ready`. Requests that name an `epoch` and device-dependent inputs must match the
current epoch, otherwise `session.stale_epoch` (inputs: `input_rejected`). Requests without `epoch` run in whatever
epoch is current; if the epoch changes while a device-dependent request runs it ends with `session.changed`.

## Deadlines

`deadline_ms` (1-600000) replaces the op default. Fixed deadlines count from submission (queue time included).
Progress-kind ops (`fs.read`, `fs.write`, `fs.delete`, `apps.install`, `ddi.status`, `ddi.mount`) restart their
deadline on every progress message; `cap_ms` in args (optional) bounds the total. A request that times out gets
`timeout` with `phase`; a running job that ignores cancellation is abandoned after 0.7 s and answered anyway.

## Cancel

`{"op":"cancel","args":{"target":ID}}` runs inline (not queued). Result `{"found":bool}`. The cancelled request ends with
`cancelled` within 1 s; streamed writes leave no temporary file and no destination change.

## Lanes

| Lane | Concurrency | Queue | Ops |
|---|---|---|---|
| inline | - | - | `ping`, `cancel`, `session.hello`, `session.status`, `usb.relay.close` (answered on the reader path) |
| control | 2 | 8 | `devices.list`, `wifi.*`, `devmode.reveal`, `ddi.*` |
| text | 1 | 4 | `text.enter` |
| files | 3 | 32 | `fs.*`, `crash.collect` |
| apps | 2 | 8 | `apps.*` |
| logs | 1 | 4 | `logs.start`, `logs.stop` |
| usb | 2 | 8 | `usb.list`, `usb.activate` |
| relay | 4 | 0 | `usb.relay` (no queue: a fifth relay gets `busy` at once) |
| info | 2 | 16 | `device.*`, `display.info`, `location.*`, `screen.*` |
| close | 1 | 1 | `session.close` (own lane so a full control lane cannot block shutdown) |

A full queue answers `busy` (retryable) at once. Input messages bypass the lanes (next section).

## Op table (final deadlines)

| Op | Lane | Deadline | Needs | Args | Result |
|---|---|---|---|---|---|
| `ping` | inline | 2 s | - | - | `{"t"}` |
| `session.status` | inline | 2 s | - | - | `{"mode","lanes","inflight","log_dropped","input","usb","session"?}`; `input` see "Input counters", `usb` see "USB bulk relay" |
| `session.close` | close | 2 s | - | - | `{}`; then all input released and exit 0 |
| `text.enter` | text | 15 s | ready | `text` (<= 64 KiB UTF-8), `method` `type`/`paste`/`auto`, `restore_clipboard` bool | `{"method_used","chars","restored"?,"focused":null}` |
| `display.info` | info | 5 s | ready | `subscribe` bool? | `{"displays":[...],"active","interface_orientation"}` |
| `device.info` | info | 10 s | ready | - | `{"identity","battery","storage","lock"}`; a failed section is `{"error":ERR}` |
| `device.power` | info | 10 s | ready | `action` `restart`/`shutdown` | `{"requested":action}` |
| `apps.list` | apps | 30 s | ready | `system`, `hidden`, `app_clips` bools | `{"apps":[...]}` |
| `apps.launch` | apps | 30 s | ready | `bundle_id`, `kill_existing` | `{"launched":true,"pid"}` |
| `apps.close` | apps | 30 s | ready | `bundle_id` | `{"closed":N}` |
| `apps.uninstall` | apps | 30 s | ready | `bundle_id` | `{"uninstalled":true}` |
| `apps.install` | apps | progress 60 s | ready | `path` (in spool dir) or `stream`+`length` | `{"installed":true,"bundle_id"?}` |
| `fs.list` | files | 30 s | ready | `root`, `names`, `path`, `cursor`, `limit` (1-5000) | `{"entries","cursor"?,"skipped","vanished"}` |
| `fs.stat` | files | 30 s | ready | `root`, `names`, `path` | entry with `version` token |
| `fs.mkdir` | files | 30 s | ready | `root`, `names`, `path` | entry |
| `fs.move` | files | 30 s | ready | `root`, `names`, `from`, `to`, `expect`?, `expect_dest`? | entry |
| `fs.delete` | files | progress 30 s | ready | `root`, `names`, `path`, `recursive`, `expect`? | `{"deleted_count"}`; progress `{"deleted","recent"}` |
| `fs.read` | files | progress 30 s | ready, data pipes | `root`, `names`, `path`, `offset`, `length`?, `expect`? | `{"stream","bytes","sha256","version"}` |
| `fs.write` | files | progress 30 s | ready, data pipes | `root`, `names`, `path`, `stream`, `length`, `mode` `create`/`replace`, `expect`?, `mtime_ns`?, `sha256`? | `{"bytes","version", ...}` |
| `crash.collect` | files | 30 s | ready | - | `{"collected":true}` |
| `logs.start` | logs | 10 s | ready | `level`, `process`, `contains` | `{"stream":"log"}`; lines arrive as `log` events |
| `logs.stop` | logs | 10 s | - | - | `{"stopped":true}` |
| `wifi.status` | control | 30 s | lockdown | - | `{"wifi_sync","remote_pairing_record"}` |
| `wifi.enable` | control | 30 s | lockdown | `enabled` bool (default true) | `{"enabled","changed"}` |
| `wifi.provision` | control | 30 s | lockdown, USB | - | `{"created":bool}` (false = record already existed) |
| `devmode.reveal` | control | 10 s | lockdown | - | `{"revealed":true}` |
| `ddi.status` | control | progress 60 s | lockdown | - | `{"mounted","developer_mode"}` |
| `ddi.mount` | control | progress 60 s | lockdown | `dir` (in spool dir) | `{"mounted":true}` |
| `location.set` | info | 10 s | ready | `latitude`, `longitude` | `{"set":true}` |
| `location.clear` | info | 10 s | ready | - | `{"cleared":true}` |
| `screen.start`, `screen.stop` | info | 15 s | ready | - | always `unsupported` in this version |
| `devices.list` | control | 10 s | - (also utility mode) | `network` bool (default true: adds a <= 3 s Bonjour browse); `wait_for` UDID?, `wait_ms` 0-60000 (default 0) | `{"devices","partial","errors"}`; with `wait_for` also `"found"`, `"waited_ms"` |
| `usb.list` | usb | 20 s | - (also utility mode) | `class`, `subclass`, `protocol` (0-255, default 255/42/255) | see "USB bulk relay" |
| `usb.activate` | usb | 45 s | - (also utility mode) | `enable` bool, `udid`?, `device`?, `wait_ms` 0-30000 (default 15000), `class`/`subclass`/`protocol` | see "USB bulk relay" |
| `usb.relay` | relay | 6 h | - (also utility mode), data pipes | see "USB bulk relay" | `{"reason", counters}` when it ends |
| `usb.relay.close` | inline | 2 s | - | `relay` (the `usb.relay` request id) | `{"found":bool}` |

"Needs": `ready` = session state `ready` (else `session.not_ready`); `lockdown` = a lockdown connection exists (states
`needs_user`, `preparing`, `ready`). In utility mode only `devices.list`, the `usb.*` ops and the inline ops exist.

`devices.list` with `wait_for`: lists again every second until a device with that UDID (compared without dashes and
case; `"*"`: any device) is listed or `wait_ms` has passed; give a `deadline_ms` larger than `wait_ms`.

`root` is `media` (default) or `crash`. Builds without symbolicator-server (the Windows bundle and the test kit;
see the README) cannot load pymobiledevice3's crash report module: there `crash.collect` and every op on the
`crash` root answer `unsupported` with a message saying why. `names` is `device` (default) or `windows` (section "Windows names").
`expect` / `expect_dest` are version tokens from `fs.stat`/`fs.list` (`"v1-" + sha256(type|size|mtime_ns)`);
a mismatch is `fs.precondition_failed`.

## Input messages

`{"v":1,"op":"input.*","n":SEQ,"epoch":E,"args":{...}}`. No reply on success; a rejection produces
`input_rejected {"n","op","code","message","count"}`, rate-limited to one event per 250 ms per (op, code) with
`count`. Inputs are applied on the event loop as soon as they are read; they never wait behind a lane.

| Op | Args |
|---|---|
| `input.touch` | `contacts`: 1-5 of `{"finger":0-4,"phase":"down"|"move"|"up"|"cancel","x":0..1,"y":0..1}`; `space` `panel` (default) or `ui` |
| `input.keys` | `down`: list of HID keyboard usages (0-239) that are held now (full state); `[]` releases all |
| `input.button` | `button`: `home`, `power`, `lock`, `volume_up`, `volume_down`, `siri` or `{"page","usage"}`; `action` `press`/`down`/`up`/`double`; `hold_ms` 0-10000 |
| `input.release_all` | - (accepted in any state and epoch) |

A message that is accepted but whose reports are later dropped (transport lost, epoch change, or queued button actions
cancelled by `input.release_all`) produces an `input_failed` event (see Input counters).

Every touch report sent to the device carries all fingers that are down. Move-only reports that are still waiting
for the transport are replaced by newer ones (at most one pending position per finger); down/up/cancel, keys and
buttons are never dropped and keep their order.

Buttons: all button actions run in request order on one timeline shared by every
button. Each report is planned from the moment the previous button report was actually handed to the transport
(measured with `time.perf_counter`), and the next report is queued only after that, so late or early timers can only
make holds and gaps longer, and a button never goes down before the previous one's release was sent. While a button
is held by `"action":"down"`, an action for any other button (or `press`/`double` of the held one) is rejected with
`input_rejected` code `busy`; send its `up` first. A `down` for the button already held is ignored. Button timing
never holds up touch or key reports.

| Value | ms |
|---|---|
| minimum hold: home 60, power/lock 500, volume 50, siri 1000, other usages 50 | |
| separate Home presses: Home down no sooner than this after the previous Home up | 450 |
| `double`: gap between the two presses | 80 |
| any other action: first down no sooner than this after the previous button report (a release) | 80 |
| `up`: no sooner than the button's minimum hold after its `down` | |

### Input counters

Input messages are fire-and-forget, so `session.status` reports what happened to them in `input` (added fields; the
existing ones keep their meaning):

```json
"input": {"count": 12, "p50": 0.4, "p95": 1.1, "p99": 2.0,
          "ops": {"touch":  {"accepted": 2, "applied": 2, "failed": 0},
                  "keys":   {"accepted": 3, "applied": 3, "failed": 0},
                  "button": {"accepted": 1, "applied": 1, "failed": 0},
                  "text":   {"accepted": 0, "applied": 0, "failed": 0}},
          "reports": {"touch": 2, "keys": 2, "button": 2}}
```

- `count`, `p50`, `p95`, `p99` (unchanged): latency in ms from reading a touch/key line to handing its report to the
  transport, over the last 20,000 reports that carry a read time. Button reports are paced by the button timeline and
  are not included, so `count` stays 0 after a button press; use `ops.button` instead.
- `ops.<kind>.accepted`: messages of that kind that passed validation (`input_rejected` ones are not counted). A
  `keys` message that repeats the current key state, and a `down` for a button already held, are accepted and
  applied at once without a report.
- `ops.<kind>.applied`: accepted messages whose reports were all handed to the transport. A touch move replaced by
  a newer move (coalescing) is applied when the newer report is. A button action is applied when its last report
  (the final release of a `press`/`double`) was handed over, so a pending press shows as accepted but not applied.
- `ops.<kind>.failed`: accepted messages whose reports were dropped; each drop also produces `input_failed`.
- `ops.text`: `text.enter` requests that started (after argument checks), finished ok, or failed. Its key reports
  are not counted under `keys`.
- `reports.<kind>`: reports handed to the transport (a Home `press` is 2: down and up), including the helper's own
  releases.
- accepted = applied + failed + still pending. Counters are per helper process and never reset.

`input_failed {"op","code","message","count","n"}`: one event per kind and cause when accepted input is dropped.
`op` is `input.touch`, `input.keys` or `input.button`; `n` is the newest dropped message's SEQ; `count` how many.
Codes: `transport.lost` (the report being sent failed; the session reconnects), `session.changed` (input queued when
the epoch changed), `input.released` (button actions queued or in progress when `input.release_all` arrived; held
buttons are still released).

## Bulk frames

Little-endian header `<IIQI>`: stream id (u32), flags (u32: END = 1, ERROR = 2), offset (u64), length (u32);
20 bytes, then `length` payload bytes (at most 1 MiB). The helper allocates stream ids for data-out and announces
them in the first progress message (`{"stream","size","version"}` for `fs.read`). For data-in the host picks the
stream id in the request args; the helper grants credit in progress messages (`credit` is the cumulative number of
bytes the host may have sent). Sending past the credit, a wrong offset, or an unknown stream fails the request with
`data.flow_violation`. A stream ends with a frame carrying END (data-out: also ERROR on failure).


## USB bulk relay

Direct USB access that does not use Apple's service, for clients that speak a device protocol themselves (for example
the screen-capture protocol documented by [quicktime_video_hack](https://github.com/danielpaulus/quicktime_video_hack)).
The helper only moves bytes: it does not parse, change or produce anything on the relayed interface. It works in
utility mode (`--utility` with `--data-in`/`--data-out`), so it does not need Apple's service to see the phone,
and in session mode independently of the device session. Hello `capabilities` contain `"usb"`.

Access goes through libusb-win32's `libusb0.dll` (LGPL, loaded at run time from the helper's own folder; frozen
builds ship it next to the executable, from source it is looked up in the repository root). It works only where the
libusb-win32 kernel driver is already attached to the phone, for example as a filter driver installed earlier on the
composite device; the helper installs nothing. On other platforms, or without the DLL, every `usb.*` op answers
`usb.unavailable`. The helper never resets a device and never sets an alternate setting; it changes the
configuration only on request (`configure`, below). Every library call except the transfers has a time limit
(15 s for enumeration, 5 s otherwise); a call that does not return makes `usb.*` answer `usb.unavailable` until the
helper is restarted. Transfers use the library's own timeouts (bulk OUT 1 s; queued bulk-IN reads are polled every
100 ms).

Phones are Apple devices (vendor 0x05AC) with product id 0x12xx. A request picks one with `udid` (compared with
the USB serial number without dashes and case), `device` (the libusb0 name from `usb.list`), both, or neither when
exactly one phone is visible; no match is `device.not_found`, several are `usb.ambiguous`.

**`usb.list`** result: `{"devices":[DEV,...],"library":{"path","sha256"}}` with one `DEV` per Apple device:
`{"device","bus","vid","pid","bcd_device","phone","serial","configuration","configurations","descriptors",
"open_failed","interface","relay"}`. For phones the helper opens the device briefly to read the serial number and
the current configuration (GET_CONFIGURATION); nothing is claimed or changed. `descriptors` says whether libusb0's
configuration descriptors could be read; `interface` is the first interface of the current configuration whose class,
subclass and protocol match the request (default 0xFF/0x2A/0xFF, the screen-capture interface) and that has a bulk IN
and a bulk OUT endpoint: `{"interface","ep_in","ep_out","max_packet_in","max_packet_out"}`, else null. `relay` is the
id of an open relay on that phone, else null.

**`usb.activate`** sends the screen-capture mode request documented by quicktime_video_hack (vendor control
transfer to the device: bmRequestType 0x40, bRequest 0x52, wValue 0, wIndex 2 to enable / 0 to disable, no data,
1 s timeout). The phone then leaves the bus and comes back in the other configuration. With `wait_ms` > 0 the helper
lists again every 250 ms until the same phone (same serial number) is back with (enable) or without (disable) a
matching interface. Result: `{"device","serial","enable","rc","accepted","took_ms","reappeared","after_ms"?,
"configuration"?,"interface"?}`; `rc` is the library's return value, `accepted` is `rc >= 0`; a negative `rc` is
not an error because the phone sometimes switches anyway (quicktime_video_hack); `reappeared` is null without
waiting. Errors: `device.not_found`, `usb.ambiguous`, `usb.open_failed` (nothing was sent), `usb.busy` (a relay is
open on that phone).

**`usb.relay`** args:

| Arg | Default | Meaning |
|---|---|---|
| `udid`, `device` | - | the phone (see above) |
| `class`, `subclass`, `protocol` | 255, 42, 255 | the interface to claim, searched in the current configuration |
| `interface`, `ep_in`, `ep_out` | - | instead of the search: interface number and endpoints (0x81-0x8F, 0x01-0x0F); all three or none |
| `out_stream` | none | data-in stream id the client will send bulk OUT bytes on; without it nothing can be written |
| `out_window` | 1048576 | bulk OUT credit window in bytes (4096-67108864) |
| `read_size` | 262144 | bytes per queued bulk-IN read (512-1048576) |
| `reads` | 4 | bulk-IN reads kept queued (1-16) |
| `clear_halt` | false | CLEAR_FEATURE(ENDPOINT_HALT) on both endpoints after claiming (USB 2.0 9.4.1) |
| `configure` | `never` | `if_unconfigured`: if claiming fails, select the configuration the phone already reports (from GET_CONFIGURATION), then claim again; never any other value |

The helper claims the interface, queues `reads` asynchronous bulk-IN reads of `read_size` bytes and answers with a
first progress message: `{"relay","stream","device","serial","configuration","interface","ep_in","ep_out",
"max_packet_in","max_packet_out","notes","out_stream"?,"credit"?}`. `stream` is the data-out stream id; `notes`
records what `clear_halt`/`configure` did. Then:

- **Bulk IN:** each completed read with data becomes one data-out frame on `stream` (offset = bytes so far,
  payload = exactly the bytes the device sent in that transfer, at most `read_size`). Zero-length transfers are
  counted, not sent. The read is queued again before the frame is handed on. When the data-out pipe has 8 MiB
  waiting, the helper stops taking transfers until it drains (the phone is then held off by USB flow control).
- **Bulk OUT:** each data-in frame on `out_stream` with a payload becomes one bulk OUT transfer of exactly those
  bytes, in order. Credit works as for other data-in streams: `credit` in progress messages
  (`{"stream":out_stream,"credit":N}`) is the cumulative number of bytes the client may have sent; the helper keeps it
  about `out_window` ahead of what has been written to the device. Sending beyond it, a wrong offset or an ERROR
  frame ends the relay with `data.flow_violation` (or the ERROR frame's code).
- **End:** the relay ends, releases the interface and closes its handle when the client sends `usb.relay.close`
  (result `reason: "closed"`), sends an END frame on `out_stream` (`"host_end"`), cancels the request
  (`cancelled`), when the helper shuts down (stdin EOF or `session.close`: `"session_end"`), when the device is lost
  (`transport.lost`: a bulk transfer failed other than by timing out), when a bulk OUT transfer times out (`usb.io`),
  or when its deadline passes (6 h unless `deadline_ms` says otherwise). The data-out stream then gets an END frame
  (with ERROR and the error code when the relay failed). The final response carries the counters below (on errors in
  `details.stats`).

Errors when opening: `usb.no_interface` (no matching interface in the current configuration, for example because
the capture mode is off; `details.configuration`, `details.descriptors`), `usb.busy` (a relay is already open on the
phone), `usb.open_failed`, `usb.claim_failed` (`details.rc`; the interface is held by another driver or program, or
libusb0 has no configuration for the device), `usb.io`, `data.unavailable` (no data pipes).

Counters (in the final result, and for every open relay in `session.status` under `usb.relays`):

```json
{"relay": "r5", "device": "\\\\.\\libusb0-0001--0x05ac-0x12a8", "serial": "...", "interface": 2, "ep_in": 134,
 "ep_out": 5, "max_packet_in": 512, "max_packet_out": 512, "read_size": 262144, "reads": 4, "uptime_ms": 3012,
 "in": {"bytes": 1048576, "transfers": 40, "zero_length": 0, "mb_per_s": 41.2, "mb_per_s_last_1s": 40.8,
        "blocked_ms": 0},
 "out": {"bytes": 512, "transfers": 6, "errors": 0},
 "latency_ms": {"count": 40, "p50": 0.11, "p99": 0.4, "max": 0.9},
 "first_in": [{"len": 4, "hex": "...", "t_ms": 12}], "notes": {}}
```

`mb_per_s` is the average from the first to the last bulk-IN transfer, `mb_per_s_last_1s` the bytes of the last
second (0 when nothing arrived for a second); `blocked_ms` is time the reader waited for the data-out pipe;
`latency_ms` is from a bulk-IN completion to its frame having been written to the data-out pipe (last 20,000
transfers); `first_in` holds length, first 16 bytes (hex) and time since the open of the first 8 transfers.

## Events

| Event | Data |
|---|---|
| `hello` | see Handshake |
| `state` | `{"state","took_ms","epoch"?,"reason"?,"phase"?}`; repeated every 5 s while not `ready` as a heartbeat |
| `display` | `{"active","interface_orientation","t"}` while subscribed, on change |
| `log` | `{"stream","lines":[...],"dropped","gap"?:true,"error"?}` batched (200 lines or 100 ms) |
| `input_rejected` | see Input messages |
| `input_failed` | see Input counters |
| `input_backlog` | `{"lag_ms","pending"}` at most once per second while the input backlog exceeds 250 ms |
| `proto_error` | `{"reason",...}` (see Framing) |
| `fatal` | `{"code","message"}` before exit code 4 |

States: `starting`, `waiting_device`, `needs_user`, `preparing` (`phase` lockdown, developer, image, tunnel,
services, input), `ready`, `reconnecting`, `stopped`. `needs_user` reasons: `unlock`, `trust`, `devmode_off`,
`ddi_required`, `camera_in_use`, `wifi_not_enabled`, `wifi_not_provisioned`. Retry backoff: 0.25 s doubling to
2 s; `needs_user` re-checks every 2 s.

## Error codes

| Code | Meaning |
|---|---|
| `proto.handshake_required` | a request arrived before `session.hello` |
| `proto.unknown_op` | the op does not exist (or does not exist in utility mode) |
| `proto.bad_args` | the arguments are missing, of the wrong type or out of range (`details` names the field) |
| `proto.duplicate_id` | a request with this id is still in flight |
| `proto.too_large` | the line exceeded 1 MiB |
| `busy` | the lane's queue is full, or a button is held (inputs) |
| `timeout` | the deadline passed (`phase` says whether it was queued or running) |
| `cancelled` | ended by `cancel` |
| `session.not_ready` | the op needs state `ready` (or a lockdown connection) |
| `session.stale_epoch` | the request named an epoch that is no longer current |
| `session.changed` | the epoch changed while the request ran |
| `session.ended` | the helper is shutting down |
| `device.not_found`, `device.locked`, `device.not_trusted`, `device.identity_mismatch`, `device.unsupported_os` | device conditions |
| `devmode.off`, `devmode.restart_required` | Developer Mode is off or needs a restart |
| `ddi.required`, `ddi.mount_failed`, `ddi.invalid` | developer disk image missing, mount failed, folder incomplete |
| `transport.usbmux_unavailable`, `transport.lost` | Apple's usbmux service is not reachable; the connection dropped |
| `wifi.not_discoverable`, `wifi.not_enabled`, `wifi.not_provisioned` | Wi-Fi session preconditions |
| `media.camera_in_use` | the device's media session is held by something else |
| `fs.not_found`, `fs.exists`, `fs.not_dir`, `fs.is_dir`, `fs.not_empty`, `fs.read_only` | file system conditions |
| `fs.precondition_failed` | an `expect`/`expect_dest` version token did not match |
| `fs.changed_during_read` | the file changed while it was being read |
| `fs.too_many_entries`, `fs.name_unsupported`, `fs.io` | listing too large, name not representable, I/O error |
| `app.install_failed`, `app.not_found` | app operations |
| `logs.unavailable` | the system log service could not be started |
| `unsupported` | the op is not available on this device, transport or helper version |
| `internal` | a bug in the helper; please report it |
| `proto.version_unsupported` | `session.hello` asked for a version the helper does not speak (exit code 3) |
| `data.unavailable` | the op needs the data pipes and they were not supplied or are broken |
| `data.hash_mismatch` | received bytes do not match the host-supplied SHA-256 |
| `data.length_mismatch` | received byte count differs from the declared `length` |
| `data.flow_violation` | data-in frame beyond the credit, at a wrong offset, or for an unknown stream |
| `fs.link_outside_root` | a symbolic link on the device points outside the root |
| `usb.unavailable` | `libusb0.dll` is missing or could not be loaded, this is not Windows, or a library call did not return |
| `usb.ambiguous` | several phones match the request |
| `usb.open_failed` | libusb0 could not open the phone |
| `usb.claim_failed` | the interface could not be claimed |
| `usb.no_interface` | no matching interface in the phone's current configuration |
| `usb.busy` | a relay is already open on the phone |
| `usb.io` | a USB transfer failed without the phone being lost (bulk OUT timeout, queueing a read) |

Retryable: `busy`, `timeout`, `session.not_ready`, `session.changed`, `transport.lost`,
`transport.usbmux_unavailable`, `device.locked`, `device.not_found`, `wifi.not_discoverable`, `media.camera_in_use`,
`fs.io`, `usb.busy`.

## Windows names (`names: "windows"`)

A device name that is already a valid Windows name passes unchanged. Otherwise, and for every name in a
case-insensitive collision group except the one that sorts first by code point (it keeps its name), the name
becomes `stem~hash.ext`, where `hash` is the first 6 hex digits of SHA-256 of the UTF-8 device name (lengthened if
that still collides), with forbidden characters replaced by `_` and reserved stems prefixed with `_`. Lookups resolve through the
directory's real names, so a mapped name is stable while the folder changes.
