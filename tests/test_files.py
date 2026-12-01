# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""File operations: preconditions, temp-then-rename, recursive delete reporting, paths, links, names."""

import hashlib
import os
import time

import pytest

from usbtrellis import winnames
from usbtrellis.testing.harness import sha256


def stat(h, path, **kw):
    r = h.call_op("fs.stat", {"path": path, **kw})
    assert r["ok"], r
    return r["result"]


def write(h, path, data, mode="create", expect=None, stop_at=None, sid=None, **kw):
    sid = sid or (abs(hash(path)) % 100000 + 1)
    args = {"path": path, "mode": mode, "length": len(data), "stream": sid, **kw}
    if expect:
        args["expect"] = expect
    rid = h.request("fs.write", args)
    h.write_stream(rid, sid, data, stop_at=stop_at)
    return rid


def temp_files(fs):
    return [p for p in fs.all_paths() if ".usbtrellis-" in p]


@pytest.mark.parametrize("bad", ["../x", "a/../b", "./a", "a//b", "/abs", "a\x00b", "C:/x"])
def test_path_validation(h, bad):
    r = h.call_op("fs.stat", {"path": bad})
    assert r["error"]["code"] == "proto.bad_args"


def test_list_pagination_sorted(h, device):
    names = [f"IMG_{i:04d}.JPG" for i in range(5000)] + ["apple.txt", "Banana.txt", "cherry.txt"]
    for n in names:
        device.fs.add_file(f"/DCIM/100APPLE/{n}", b"x")
    t0 = time.monotonic()
    got, cursor, pages = [], None, 0
    while True:
        r = h.call_op("fs.list", {"path": "DCIM/100APPLE", "limit": 1000, "cursor": cursor})
        assert r["ok"], r
        got += [e["name"] for e in r["result"]["entries"]]
        pages += 1
        cursor = r["result"]["next_cursor"]
        if not cursor:
            break
    elapsed = time.monotonic() - t0
    assert pages == 6 and len(got) == len(names)
    assert got == sorted(names, key=lambda s: (s.casefold(), s))
    assert elapsed < 3.0  # T-FS-4 shape (fake device, no transport delay)
    e = h.call_op("fs.list", {"path": "DCIM/100APPLE", "limit": 1})["result"]["entries"][0]
    assert set(e) >= {"name", "path", "type", "size", "mtime_ns", "mtime", "read_only", "version"}


def test_too_many_entries(h, device):
    d = device.fs.add_dir("/huge")
    from usbtrellis.testing.fakes import Node
    for i in range(100_001):
        d.children[f"f{i}"] = Node("file")
    r = h.call_op("fs.list", {"path": "huge"})
    assert r["error"]["code"] == "fs.too_many_entries"


def test_read_stream_and_range(h, device):
    data = os.urandom(3 * 1024 * 1024 + 123)
    device.fs.add_file("/DCIM/v.mov", data)
    r = h.call_op("fs.read", {"path": "DCIM/v.mov"})
    assert r["ok"], r
    st = h.wait_stream(r["result"]["stream"])
    assert st.data == data and st.offsets_ok and st.error is None
    assert r["result"]["sha256"] == sha256(data) and r["result"]["bytes"] == len(data)
    r = h.call_op("fs.read", {"path": "DCIM/v.mov", "offset": 1000, "length": 5000})
    st = h.wait_stream(r["result"]["stream"])
    assert st.data == data[1000:6000]


def test_write_create_and_exists_case_insensitive(h, device):
    data = os.urandom(5 * 1024 * 1024)
    rid = write(h, "DCIM/new.bin", data, sha256=sha256(data))
    r = h.wait_response(rid)
    assert r["ok"], r
    assert bytes(device.fs.lookup("/DCIM/new.bin").data) == data
    credits = [p["credit"] for p in h.progress(rid) if "credit" in p]
    assert credits == sorted(credits) and len(credits) >= 1
    assert temp_files(device.fs) == []
    rid = write(h, "DCIM/NEW.BIN", b"abc", sid=77)
    assert h.wait_response(rid)["error"]["code"] == "fs.exists"


def test_write_replace_precondition(h, device):
    device.fs.add_file("/DCIM/a.txt", b"one")
    v = stat(h, "DCIM/a.txt")["version"]
    device.fs.lookup("/DCIM/a.txt").mtime_ns += 5_000_000  # changed on the device since listing
    rid = write(h, "DCIM/a.txt", b"two", mode="replace", expect=v)
    assert h.wait_response(rid)["error"]["code"] == "fs.precondition_failed"  # T-FS-3
    assert bytes(device.fs.lookup("/DCIM/a.txt").data) == b"one"
    v2 = stat(h, "DCIM/a.txt")["version"]
    rid = write(h, "DCIM/a.txt", b"two", mode="replace", expect=v2, mtime_ns=1_600_000_000_000_000_000, sid=9)
    r = h.wait_response(rid)
    assert r["ok"], r
    assert bytes(device.fs.lookup("/DCIM/a.txt").data) == b"two"
    assert device.fs.lookup("/DCIM/a.txt").mtime_ns == 1_600_000_000_000_000_000
    assert h.call_op("fs.write", {"path": "DCIM/a.txt", "mode": "replace", "length": 1, "stream": 3})[
        "error"]["code"] == "proto.bad_args"  # expect is required for replace


def test_write_destination_untouched_until_commit_and_cancel_cleans(h, device):
    device.fs.add_file("/DCIM/keep.bin", b"original")
    v = stat(h, "DCIM/keep.bin")["version"]
    data = os.urandom(4 * 1024 * 1024)
    device.fs.bytes_per_second = 4 * 1024 * 1024
    rid = write(h, "DCIM/keep.bin", data, mode="replace", expect=v, stop_at=2 * 1024 * 1024, sid=11)
    time.sleep(0.2)
    assert bytes(device.fs.lookup("/DCIM/keep.bin").data) == b"original"
    assert len(temp_files(device.fs)) == 1  # bytes go to a temporary name in the same directory
    h.call_op("cancel", {"target": rid})
    assert h.wait_response(rid, 2)["error"]["code"] == "cancelled"
    time.sleep(0.3)
    assert temp_files(device.fs) == [] and bytes(device.fs.lookup("/DCIM/keep.bin").data) == b"original"
    rid = write(h, "DCIM/fresh.bin", data, stop_at=1024 * 1024, sid=12)
    time.sleep(0.1)
    h.call_op("cancel", {"target": rid})
    h.wait_response(rid, 2)
    time.sleep(0.3)
    assert device.fs.lookup("/DCIM/fresh.bin") is None and temp_files(device.fs) == []  # T-FS-2 cancel


def test_write_hash_and_length_mismatch(h, device):
    rid = write(h, "DCIM/h.bin", b"hello", sha256="0" * 64, sid=21)
    assert h.wait_response(rid)["error"]["code"] == "data.hash_mismatch"
    rid = h.request("fs.write", {"path": "DCIM/l.bin", "mode": "create", "length": 10, "stream": 22})
    h.wait_for(lambda m: m.get("re") == rid and "progress" in m)
    h.send_frame(22, 0, b"12345", 1)  # END after 5 of 10 bytes
    assert h.wait_response(rid)["error"]["code"] == "data.length_mismatch"
    time.sleep(0.2)
    assert temp_files(device.fs) == [] and device.fs.lookup("/DCIM/h.bin") is None


def test_write_flow_violation_wrong_offset(h, device):
    rid = h.request("fs.write", {"path": "DCIM/v.bin", "mode": "create", "length": 1024, "stream": 31})
    h.wait_for(lambda m: m.get("re") == rid and "progress" in m)
    h.send_frame(31, 0, b"x" * 100)
    h.send_frame(31, 500, b"y" * 100)  # gap: the host must send bytes in order
    assert h.wait_response(rid)["error"]["code"] == "data.flow_violation"
    time.sleep(0.2)
    assert temp_files(device.fs) == [] and device.fs.lookup("/DCIM/v.bin") is None


def test_mkdir_move_case_only(h, device):
    assert h.call_op("fs.mkdir", {"path": "DCIM/Album"})["ok"]
    assert h.call_op("fs.mkdir", {"path": "DCIM/album"})["error"]["code"] == "fs.exists"
    device.fs.add_file("/DCIM/photo.jpg", b"p")
    r = h.call_op("fs.move", {"from": "DCIM/photo.jpg", "to": "DCIM/Photo.JPG"})
    assert r["ok"], r
    assert device.fs.lookup("/DCIM/Photo.JPG") is not None and device.fs.lookup("/DCIM/photo.jpg") is None
    device.fs.add_file("/DCIM/other.jpg", b"o")
    r = h.call_op("fs.move", {"from": "DCIM/Photo.JPG", "to": "DCIM/other.jpg"})
    assert r["error"]["code"] == "fs.exists"
    v = stat(h, "DCIM/other.jpg")["version"]
    r = h.call_op("fs.move", {"from": "DCIM/Photo.JPG", "to": "DCIM/other.jpg", "expect_dest": v})
    assert r["ok"] and bytes(device.fs.lookup("/DCIM/other.jpg").data) == b"p"


def test_delete_preconditions(h, device):
    device.fs.add_file("/D/x/a.txt", b"a")
    assert h.call_op("fs.delete", {"path": "D"})["error"]["code"] == "fs.not_empty"
    device.fs.add_file("/D/y/locked.txt", b"l", read_only=True)
    r = h.call_op("fs.delete", {"path": "D", "recursive": True})
    assert r["error"]["code"] == "fs.read_only"
    assert device.fs.lookup("/D/x/a.txt") is not None  # checked first, nothing deleted
    v = stat(h, "D/x/a.txt")["version"]
    device.fs.lookup("/D/x/a.txt").data += b"!"
    assert h.call_op("fs.delete", {"path": "D/x/a.txt", "expect": v})["error"]["code"] == "fs.precondition_failed"


def test_recursive_delete_progress_and_cancel_reports_exact_set(h, device):
    for i in range(2000):
        device.fs.add_file(f"/T/sub{i % 10}/f{i}.dat", b"z")
    device.fs.faults.set("remove", delay=0.002)
    rid = h.request("fs.delete", {"path": "T", "recursive": True})
    time.sleep(1.5)
    h.call_op("cancel", {"target": rid})
    r = h.wait_response(rid, 2)
    assert r["error"]["code"] == "cancelled"
    reported = set(r["error"]["details"]["deleted"])
    remaining = set(p.lstrip("/") for p in device.fs.all_paths())
    original = {f"T/sub{i % 10}/f{i}.dat" for i in range(2000)} | {f"T/sub{k}" for k in range(10)} | {"T"}
    assert reported == original - remaining and reported
    prog = [p for p in h.progress(rid) if p.get("phase") == "delete"]
    assert prog and sum(len(p["recent"]) for p in prog) <= len(reported)


def test_recursive_delete_complete(h, device):
    for i in range(50):
        device.fs.add_file(f"/U/{i}/f.txt", b"z")
    r = h.call_op("fs.delete", {"path": "U", "recursive": True})
    assert r["ok"] and r["result"]["deleted_count"] == 101
    assert device.fs.lookup("/U") is None


def test_changed_during_read(h, device):
    device.fs.add_file("/DCIM/live.mov", b"a" * (2 * 1024 * 1024))
    device.fs.bytes_per_second = 2 * 1024 * 1024
    rid = h.request("fs.read", {"path": "DCIM/live.mov"})
    h.wait_for(lambda m: m.get("re") == rid and "progress" in m)
    time.sleep(0.1)
    node = device.fs.lookup("/DCIM/live.mov")
    node.mtime_ns += 1000
    r = h.wait_response(rid)
    assert r["error"]["code"] == "fs.changed_during_read"  # T-FS-7
    sid = h.progress(rid)[0]["stream"]
    assert h.wait_stream(sid).error == "fs.changed_during_read"


def test_links(h, device):
    device.fs.add_file("/DCIM/real.jpg", b"real")
    device.fs.add_link("/DCIM/inside.jpg", "real.jpg")
    device.fs.add_link("/DCIM/abs.jpg", "/var/mobile/Media/DCIM/real.jpg")
    device.fs.add_link("/DCIM/escape", "../../etc/passwd")
    device.fs.add_link("/DCIM/dirlink", "/private/etc")
    listing = h.call_op("fs.list", {"path": "DCIM"})["result"]["entries"]
    assert {e["name"]: e["type"] for e in listing}["inside.jpg"] == "link"
    for p in ("DCIM/inside.jpg", "DCIM/abs.jpg"):
        r = h.call_op("fs.read", {"path": p})
        assert r["ok"] and h.wait_stream(r["result"]["stream"]).data == b"real"
    assert h.call_op("fs.read", {"path": "DCIM/escape"})["error"]["code"] == "fs.link_outside_root"
    rid = write(h, "DCIM/dirlink/x.txt", b"no", sid=41)
    assert h.wait_response(rid)["error"]["code"] == "fs.not_dir"  # writes never follow links


def test_crash_root(h, device):
    r = h.call_op("fs.list", {"path": "", "root": "crash"})
    assert [e["name"] for e in r["result"]["entries"]] == ["app.ips"]
    assert r["result"]["entries"][0]["read_only"] is True
    assert h.call_op("crash.collect")["ok"]
    names = [e["name"] for e in h.call_op("fs.list", {"path": "", "root": "crash"})["result"]["entries"]]
    assert "new-report.ips" in names
    rid = write(h, "x.txt", b"no", root="crash", sid=51)
    assert h.wait_response(rid)["error"]["code"] == "fs.read_only"


def test_untrusted_device_names(h, device):
    d = device.fs.add_dir("/W")
    from usbtrellis.testing.fakes import Node
    for name in ["ok.txt", "back\\slash", "x" * 10_000, "nul\x00name", "\udcff-lone", "..", "a:b"]:
        d.children[name] = Node("file")
    r = h.call_op("fs.list", {"path": "W", "names": "windows"})
    assert r["ok"], r
    shown = {e["name"]: e["display_name"] for e in r["result"]["entries"]}
    assert set(shown) == {"ok.txt", "back\\slash", "a:b"} and r["result"]["skipped"] == 4
    assert all(winnames.is_valid(v) for v in shown.values())


def test_windows_names_t_fs_5(h, device):
    for n in ["a:b.txt", "CON", "trail.", "Ä.txt", "ä.txt"]:
        device.fs.add_file(f"/N/{n}", n.encode())
    entries = h.call_op("fs.list", {"path": "N", "names": "windows"})["result"]["entries"]
    display = {e["name"]: e["display_name"] for e in entries}
    assert len({winnames.win_upper(v) for v in display.values()}) == 5
    assert all(winnames.is_valid(v) for v in display.values())
    for real, shown in display.items():
        r = h.call_op("fs.read", {"path": f"N/{shown}", "names": "windows"})
        assert r["ok"], (real, r)
        assert h.wait_stream(r["result"]["stream"]).data == real.encode()
    shown = display["a:b.txt"]
    r = h.call_op("fs.move", {"from": f"N/{shown}", "to": "N/renamed.txt", "names": "windows"})
    assert r["ok"], r
    assert device.fs.lookup("/N/renamed.txt") is not None
    r = h.call_op("fs.delete", {"path": f"N/{display['CON']}", "names": "windows"})
    assert r["ok"] and device.fs.lookup("/N/CON") is None


def test_two_file_connections_in_parallel(h, device):
    device.fs.add_file("/p1.bin", os.urandom(2 * 1024 * 1024))
    device.fs.add_file("/p2.bin", os.urandom(2 * 1024 * 1024))
    device.fs.bytes_per_second = 4 * 1024 * 1024
    t0 = time.monotonic()
    a = h.request("fs.read", {"path": "p1.bin"})
    b = h.request("fs.read", {"path": "p2.bin"})
    ra, rb = h.wait_response(a), h.wait_response(b)
    assert ra["ok"] and rb["ok"]
    assert device.file_connections >= 2
    assert time.monotonic() - t0 < 1.0 + 0.6  # overlapped, not serialised (2 x 0.5 s of throttled reads + slack)
    assert hashlib.sha256(bytes(device.fs.lookup("/p1.bin").data)).hexdigest() == ra["result"]["sha256"]
