# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Test console for DEVICE_TEST_CHECKLIST.md: start the helper, type protocol lines, watch everything it says.

    python tools/drive.py --utility                     (also has both data pipes, for the USB relay)
    python tools/drive.py --udid <UDID> --transport usb [--options JSON] [--script FILE] [--exe PATH] [--debug]

Lines typed (or read from --script) are sent to the helper's stdin. A JSON object without "v" gets "v":1; a request
without "id" gets one. Commands:
    :put STREAM FILE   send FILE on the data-in pipe as STREAM, honouring the credit the helper grants
    :sleep MS          pause the script
    :wait MS TEXT...   pause until a helper line containing any TEXT has arrived (since the start), at most MS
    :quit              close stdin and wait for the helper to exit
Every helper line is printed with the console's elapsed milliseconds. Bytes arriving on the data-out pipe are saved
to out/stream-<id>.bin next to the current directory. The transcript (everything printed) and the helper's stderr
log are also written to --logdir (default logs/) as console-<time>.txt and helper-stderr-<time>.txt; --debug runs
the helper with USBTRELLIS_HELPER_LOG=DEBUG. This tool is not part of the helper build. When it runs as a frozen exe
(the test kit) without --exe, it starts the usbtrellis-helper.exe found next to itself, in usbtrellis-helper/ or in
../usbtrellis-helper/.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import struct
import subprocess
import sys
import threading
import time

HEADER = struct.Struct("<IIQI")  # stream, flags, offset, length (PROTOCOL.md "Bulk frames")
FLAG_END = 1
T0 = time.monotonic()
credit: dict[int, int] = {}
credit_cv = threading.Condition()
transcript = None
say_lock = threading.Lock()
seen: list[str] = []  # every helper stdout line, for :wait
seen_cv = threading.Condition()


def say(text: str) -> None:
    line = f"{int((time.monotonic() - T0) * 1000):>8} {text}"
    with say_lock:
        print(line, flush=True)
        if transcript is not None:
            transcript.write(line + "\n")
            transcript.flush()


def child_handle(fd: int) -> int:
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415

        handle = msvcrt.get_osfhandle(fd)
        os.set_handle_inheritable(handle, True)
        return handle
    os.set_inheritable(fd, True)
    return fd


def read_stdout(stream) -> None:
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip("\n")
        say(line)
        with seen_cv:
            seen.append(line)
            seen_cv.notify_all()
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        prog = msg.get("progress") if isinstance(msg, dict) else None
        if isinstance(prog, dict) and "credit" in prog:
            with credit_cv:
                credit[prog["stream"]] = max(credit.get(prog["stream"], 0), prog["credit"])
                credit_cv.notify_all()


def read_data(fd: int) -> None:
    os.makedirs("out", exist_ok=True)
    files: dict[int, object] = {}
    with os.fdopen(fd, "rb", buffering=0) as f:
        while True:
            head = b""
            while len(head) < HEADER.size:
                chunk = f.read(HEADER.size - len(head))
                if not chunk:
                    return
                head += chunk
            sid, flags, offset, length = HEADER.unpack(head)
            data = b""
            while len(data) < length:
                chunk = f.read(length - len(data))
                if not chunk:
                    return
                data += chunk
            out = files.setdefault(sid, open(os.path.join("out", f"stream-{sid}.bin"), "wb"))
            out.seek(offset)
            out.write(data)
            if flags:
                out.close()
                files.pop(sid)
                say(f"[data-out] stream {sid} finished, flags={flags}")


def put(data_in, sid: int, path: str) -> None:
    sent = 0
    with open(path, "rb") as f:
        while True:
            with credit_cv:
                if not credit_cv.wait_for(lambda: credit.get(sid, 0) > sent, timeout=60):
                    say(f"[data-in] stream {sid}: no credit for 60 s, giving up")
                    return
                allowed = credit[sid] - sent
            chunk = f.read(min(allowed, 1 << 20))
            if not chunk:
                break
            data_in.write(HEADER.pack(sid, 0, sent, len(chunk)) + chunk)
            sent += len(chunk)
    data_in.write(HEADER.pack(sid, FLAG_END, sent, 0))
    data_in.flush()
    say(f"[data-in] stream {sid}: sent {sent} bytes")


def wait_text(p, ms: int, needles: list[str]) -> None:
    end = time.monotonic() + ms / 1000
    with seen_cv:
        while True:
            hit = next((n for n in needles if any(n in line for line in seen)), None)
            if hit is not None:
                say(f"[wait] seen {hit}")
                return
            left = end - time.monotonic()
            if left <= 0 or p.poll() is not None:
                why = "helper exited" if p.poll() is not None else f"nothing after {ms} ms"
                say(f"[wait] {why}, wanted any of: {' '.join(needles)}")
                return
            seen_cv.wait(min(left, 0.25))


def find_frozen_helper() -> str | None:
    here = os.path.dirname(os.path.abspath(sys.executable))
    for cand in (os.path.join(here, "usbtrellis-helper.exe"), os.path.join(here, "usbtrellis-helper", "usbtrellis-helper.exe"),
                 os.path.join(here, "..", "usbtrellis-helper", "usbtrellis-helper.exe")):
        if os.path.isfile(cand):
            return os.path.normpath(cand)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--utility", action="store_true")
    ap.add_argument("--udid")
    ap.add_argument("--transport", choices=("usb", "wifi"), default="usb")
    ap.add_argument("--exe", help="frozen helper; default runs 'python -m usbtrellis'")
    ap.add_argument("--script")
    ap.add_argument("--options", default="{}", help='session.hello options as JSON, e.g. {"spool_dir":"C:\\spool"}')
    ap.add_argument("--logdir", default="logs", help="where the transcript and the helper's stderr are saved")
    ap.add_argument("--debug", action="store_true", help="helper log level DEBUG (USBTRELLIS_HELPER_LOG)")
    ns = ap.parse_args()
    if not ns.exe and getattr(sys, "frozen", False):
        ns.exe = find_frozen_helper()
        if ns.exe is None:
            print("usbtrellis-helper.exe not found next to this console or in ../usbtrellis-helper; pass --exe", file=sys.stderr)
            return 2
    if not ns.utility and not ns.udid:
        ap.error("--udid is required unless --utility is given")
    global transcript
    os.makedirs(ns.logdir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    transcript = open(os.path.join(ns.logdir, f"console-{stamp}.txt"), "w", encoding="utf-8")
    stderr_path = os.path.join(ns.logdir, f"helper-stderr-{stamp}.txt")
    stderr_file = open(stderr_path, "wb")
    cmd = [ns.exe] if ns.exe else [sys.executable, "-m", "usbtrellis"]
    cmd += ["--protocol", "1"]
    kwargs: dict = {"stderr": stderr_file}
    if ns.debug:
        kwargs["env"] = {**os.environ, "USBTRELLIS_HELPER_LOG": "DEBUG"}
    if ns.utility:
        cmd.append("--utility")
    else:
        cmd += ["--udid", ns.udid, "--transport", ns.transport]
    # Both data pipes in either mode (utility mode uses them for the USB relay).
    in_r, in_w = os.pipe()  # console writes, helper reads
    out_r, out_w = os.pipe()  # helper writes, console reads
    handles = [child_handle(in_r), child_handle(out_w)]
    cmd += ["--data-in", str(handles[0]), "--data-out", str(handles[1])]
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.lpAttributeList = {"handle_list": handles}
        kwargs["startupinfo"] = si
    else:
        kwargs["pass_fds"] = handles
    say(f"starting: {subprocess.list2cmdline(cmd)}")
    say(f"logs: {transcript.name} and {stderr_path}")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs)
    os.close(in_r)
    os.close(out_w)
    data_in = os.fdopen(in_w, "wb")
    threading.Thread(target=read_data, args=(out_r,), daemon=True).start()
    threading.Thread(target=read_stdout, args=(p.stdout,), daemon=True).start()
    ids = itertools.count(1)

    def send(obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False)
        say(f">> {line}")
        try:
            p.stdin.write(line.encode() + b"\n")
            p.stdin.flush()
        except OSError as exc:  # the helper has exited
            say(f"cannot send, helper gone: {exc}")

    send({"v": 1, "id": "hello", "op": "session.hello", "args": {"version": 1, "options": json.loads(ns.options)}})
    source = open(ns.script, encoding="utf-8") if ns.script else sys.stdin
    try:
        for raw in source:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(":quit"):
                break
            if line.startswith(":sleep"):
                time.sleep(int(line.split()[1]) / 1000)
            elif line.startswith(":wait"):
                _, ms, *needles = line.split()
                wait_text(p, int(ms), needles)
            elif line.startswith(":put"):
                _, sid, path = line.split(maxsplit=2)
                threading.Thread(target=put, args=(data_in, int(sid), path), daemon=True).start()
            else:
                try:
                    obj = json.loads(line)
                except ValueError as exc:
                    say(f"not JSON: {exc}")
                    continue
                obj.setdefault("v", 1)
                if "n" not in obj and "id" not in obj:
                    obj["id"] = f"r{next(ids)}"
                send(obj)
    except KeyboardInterrupt:
        pass
    t = time.monotonic()
    try:
        p.stdin.close()
    except OSError:
        pass
    try:
        code = p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
        code = "killed (no exit within 10 s)"
    say(f"helper exited with {code} after {int((time.monotonic() - t) * 1000)} ms")
    time.sleep(0.2)  # let the reader threads print the last lines
    stderr_file.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
