# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""File operations on the ``media`` and ``crash`` roots.

All device access goes through the ``FileBackend`` interface. Each root keeps a small pool of open device
connections (one per files-lane worker) across requests. Directory listings are cached per link for path
resolution and invalidated by every write made through the helper.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as _dt
import hashlib
import json
import secrets
import time
from typing import TYPE_CHECKING, Any, Optional

from . import winnames
from .bulk import FLAG_END, FLAG_ERROR, MAX_PAYLOAD
from .device.api import FileBackend, RawStat
from .errors import HelperError, bad_args

if TYPE_CHECKING:  # pragma: no cover
    from .ops import JobContext

ROOTS = ("media", "crash")
MAX_LIST_LIMIT = 1000
MAX_DIR_ENTRIES = 100_000
MAX_NAME_CHARS = 1024
READ_CHUNK = MAX_PAYLOAD
READ_AHEAD = 3
WRITE_WINDOW = 8 * 1024 * 1024
MAX_WRITE = 1 << 40
PROGRESS_INTERVAL = 0.25
CLEANUP_TIMEOUT = 0.5
STAT_CONCURRENCY = 64
TEMP_PREFIX = ".usbtrellis-"
MAX_REPORTED_DELETES = 20_000


# -- argument helpers -------------------------------------------------------------------------------------------
def parse_path(value: Any, *, allow_root: bool) -> list[str]:
    """Validate a root-relative ``/``-separated path; returns its segments ([] = the root)."""
    if value is None or value == "":
        if allow_root:
            return []
        raise bad_args("path must name an entry below the root")
    if not isinstance(value, str) or len(value) > 4096:
        raise bad_args("path must be a string of at most 4096 characters")
    if value.startswith("/") or "\x00" in value:
        raise bad_args("absolute paths and NUL are not allowed")
    if len(value) >= 2 and value[1] == ":":
        raise bad_args("absolute paths are not allowed")
    segments = value.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise bad_args("empty, '.' and '..' path segments are not allowed")
    return segments


def common_args(args: dict) -> tuple[str, bool]:
    root = args.get("root", "media")
    if root not in ROOTS:
        raise bad_args("root must be 'media' or 'crash'")
    names = args.get("names", "device")
    if names not in ("device", "windows"):
        raise bad_args("names must be 'device' or 'windows'")
    return root, names == "windows"


def _opt_int(args: dict, key: str, lo: int, hi: int, default: Optional[int] = None) -> Optional[int]:
    v = args.get(key, default)
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise bad_args(f"{key} must be an integer {lo}..{hi}")
    return v


def _opt_str(args: dict, key: str, max_len: int = 256) -> Optional[str]:
    v = args.get(key)
    if v is None:
        return None
    if not isinstance(v, str) or len(v) > max_len:
        raise bad_args(f"{key} must be a string")
    return v


def version_token(st: RawStat) -> str:
    raw = f"{st.type}|{st.size}|{st.mtime_ns}".encode()
    return "v1-" + hashlib.sha256(raw).hexdigest()[:20]


def device_path(segments: list[str]) -> str:
    return "/" + "/".join(segments)


def iso_local(mtime_ns: int) -> str:
    return _dt.datetime.fromtimestamp(mtime_ns / 1e9).astimezone().isoformat(timespec="milliseconds")


def untrusted_name_ok(name: Any) -> bool:
    """Device-supplied names: bounded length, no separators or NUL, valid Unicode."""
    if not isinstance(name, str) or not name or len(name) > MAX_NAME_CHARS:
        return False
    if "/" in name or "\x00" in name or name in (".", ".."):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def encode_cursor(key: tuple[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(key)).encode()).decode()


def decode_cursor(cursor: Any) -> Optional[tuple[str, str]]:
    if cursor is None:
        return None
    try:
        a, b = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if isinstance(a, str) and isinstance(b, str):
            return a, b
    except Exception:  # noqa: BLE001 - any malformed cursor is a bad argument
        pass
    raise bad_args("cursor is not valid")


async def _quiet(coro: Any, timeout: float = CLEANUP_TIMEOUT) -> None:
    """Best-effort clean-up step with a bound; never raises."""
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(coro, timeout)


# -- connection pools and caches ---------------------------------------------------------------------------------
class FilePool:
    def __init__(self, link: Any, root: str, size: int) -> None:
        self.link = link
        self.root = root
        self.size = size
        self.idle: list[FileBackend] = []
        self.created = 0
        self.cond = asyncio.Condition()
        self.all: list[FileBackend] = []

    @contextlib.asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        backend = await self._acquire()
        broken = False
        try:
            yield backend
        except HelperError as exc:
            broken = exc.code in ("transport.lost", "internal")
            raise
        except BaseException:
            broken = True
            raise
        finally:
            await self._release(backend, broken)

    async def _acquire(self) -> FileBackend:
        async with self.cond:
            while not self.idle and self.created >= self.size:
                await self.cond.wait()
            if self.idle:
                return self.idle.pop()
            self.created += 1
        try:
            backend = await self.link.open_files(self.root)
        except BaseException:
            async with self.cond:
                self.created -= 1
                self.cond.notify()
            raise
        self.all.append(backend)
        return backend

    async def _release(self, backend: FileBackend, broken: bool) -> None:
        if broken:
            with contextlib.suppress(ValueError):
                self.all.remove(backend)
            asyncio.get_running_loop().create_task(_quiet(backend.aclose(), 2.0))
        async with self.cond:
            if broken:
                self.created -= 1
            else:
                self.idle.append(backend)
            self.cond.notify()

    async def aclose(self) -> None:
        for backend in self.all:
            await _quiet(backend.aclose(), 1.0)
        self.all.clear()
        self.idle.clear()


class FilesState:
    """Per-link file state: pools and the directory-name cache."""

    def __init__(self, link: Any, pool_size: int) -> None:
        self.link = link
        self.pools = {root: FilePool(link, root, pool_size) for root in ROOTS}
        self.names: dict[tuple[str, str], list[str]] = {}
        self.dirs_ok: set[tuple[str, str]] = set()

    def invalidate(self, root: str, dir_path: str) -> None:
        self.names.pop((root, dir_path), None)

    def invalidate_tree(self, root: str) -> None:
        for key in [k for k in self.names if k[0] == root]:
            del self.names[key]
        self.dirs_ok = {k for k in self.dirs_ok if k[0] != root}

    async def aclose(self) -> None:
        for pool in self.pools.values():
            await pool.aclose()


# -- the operations ------------------------------------------------------------------------------------------
class Files:
    def __init__(self, ctx: "JobContext", args: dict) -> None:
        self.ctx = ctx
        self.args = args
        self.root, self.windows = common_args(args)
        self.state: FilesState = ctx.files_state()

    def pool(self) -> FilePool:
        return self.state.pools[self.root]

    async def names_of(self, be: FileBackend, dir_segments: list[str], *, fresh: bool = False) -> list[str]:
        key = (self.root, device_path(dir_segments))
        if not fresh and key in self.state.names:
            return self.state.names[key]
        raw = await be.listdir(device_path(dir_segments))
        if len(raw) > MAX_DIR_ENTRIES:
            raise HelperError("fs.too_many_entries", "directory has too many entries",
                              details={"count": len(raw), "max": MAX_DIR_ENTRIES})
        names = [n for n in raw if untrusted_name_ok(n)]
        self.state.names[key] = names
        return names

    async def resolve(self, be: FileBackend, segments: list[str], *, allow_new_last: bool = False) -> list[str]:
        """Map host path segments to real device names (display names in ``windows`` mode)."""
        if not self.windows:
            return segments
        real: list[str] = []
        for i, seg in enumerate(segments):
            last = i == len(segments) - 1
            found = winnames.resolve(await self.names_of(be, real), seg)
            if found is None:
                found = winnames.resolve(await self.names_of(be, real, fresh=True), seg)
            if found is None:
                if last and allow_new_last:
                    if not winnames.is_valid(seg):
                        raise HelperError("fs.name_unsupported", "name is not a valid Windows name")
                    found = seg
                else:
                    raise HelperError("fs.not_found", "no such entry", details={"segment": i})
            real.append(found)
        return real

    def display_names(self, names: list[str]) -> dict[str, str]:
        return winnames.map_directory(names) if self.windows else {n: n for n in names}

    async def entry(self, be: FileBackend, real: list[str], st: RawStat, host_path: str,
                    display: Optional[str] = None) -> dict:
        e: dict[str, Any] = {
            "name": real[-1] if real else "",
            "path": host_path,
            "type": st.type,
            "size": st.size,
            "mtime_ns": st.mtime_ns,
            "mtime": iso_local(st.mtime_ns),
            "read_only": bool(st.read_only or be.read_only),
            "version": version_token(st),
        }
        if self.windows:
            e["display_name"] = display if display is not None else e["name"]
        return e

    async def host_path(self, be: FileBackend, real: list[str]) -> str:
        if not self.windows:
            return "/".join(real)
        out = []
        for i in range(len(real)):
            table = self.display_names(await self.names_of(be, real[:i]))
            out.append(table.get(real[i], real[i]))
        return "/".join(out)

    async def check_dirs(self, be: FileBackend, segments: list[str]) -> None:
        """Every directory on the way must exist and be a real directory, never a link (writes never follow
        links)."""
        for i in range(1, len(segments) + 1):
            key = (self.root, device_path(segments[:i]))
            if key in self.state.dirs_ok:
                continue
            st = await be.stat(key[1])
            if st.type == "link":
                raise HelperError("fs.not_dir", "a path component is a symbolic link", details={"segment": i - 1})
            if st.type != "dir":
                raise HelperError("fs.not_dir", "a path component is not a directory", details={"segment": i - 1})
            self.state.dirs_ok.add(key)

    def require_writable(self, be: FileBackend) -> None:
        if be.read_only:
            raise HelperError("fs.read_only", f"the {self.root} root is read-only")

    async def exists_ci(self, be: FileBackend, parent: list[str], name: str) -> Optional[str]:
        key = winnames.win_upper(name)
        for n in await self.names_of(be, parent, fresh=True):
            if winnames.win_upper(n) == key:
                return n
        return None

    async def follow_link(self, be: FileBackend, real: list[str], st: RawStat) -> tuple[list[str], RawStat]:
        """Reads through a link are allowed only when the target stays inside the root."""
        hops = 0
        while st.type == "link":
            hops += 1
            target = st.link_target or ""
            if hops > 8 or not target:
                raise HelperError("fs.link_outside_root", "link cannot be followed")
            if target.startswith("/"):
                rel = None
                for prefix in be.root_prefixes:
                    p = prefix.rstrip("/")
                    if target == p or target.startswith(p + "/"):
                        rel = target[len(p):].lstrip("/")
                        break
                if rel is None:
                    raise HelperError("fs.link_outside_root", "link points outside the root")
                parts = [s for s in rel.split("/") if s not in ("", ".")]
            else:
                parts = real[:-1] + [s for s in target.split("/") if s not in ("", ".")]
            norm: list[str] = []
            for s in parts:
                if s == "..":
                    if not norm:
                        raise HelperError("fs.link_outside_root", "link points outside the root")
                    norm.pop()
                else:
                    norm.append(s)
            real = norm
            st = await be.stat(device_path(real))
        return real, st


# -- handlers -----------------------------------------------------------------------------------------------------
async def op_list(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    segments = parse_path(args.get("path"), allow_root=True)
    limit = _opt_int(args, "limit", 1, MAX_LIST_LIMIT, MAX_LIST_LIMIT)
    after = decode_cursor(args.get("cursor"))
    async with f.pool().connection() as be:
        real = await f.resolve(be, segments)
        st = await be.stat(device_path(real))
        if st.type == "link":
            real, st = await f.follow_link(be, real, st)
        if st.type != "dir":
            raise HelperError("fs.not_dir", "not a directory")
        raw = await be.listdir(device_path(real))
        if len(raw) > MAX_DIR_ENTRIES:
            raise HelperError("fs.too_many_entries", "directory has too many entries",
                              details={"count": len(raw), "max": MAX_DIR_ENTRIES})
        names = [n for n in raw if untrusted_name_ok(n)]
        skipped = len(raw) - len(names)
        f.state.names[(f.root, device_path(real))] = names
        table = f.display_names(names)
        keyed = sorted(((table[n].casefold(), table[n]), n) for n in names)
        if after is not None:
            keyed = [k for k in keyed if k[0] > after]
        page, more = keyed[:limit], len(keyed) > limit
        base = await f.host_path(be, real)
        sem = asyncio.Semaphore(STAT_CONCURRENCY)

        async def one(name: str) -> Optional[RawStat]:
            async with sem:
                try:
                    return await be.stat(device_path(real + [name]))
                except HelperError as exc:
                    if exc.code == "fs.not_found":
                        return None  # vanished between listing and stat
                    raise

        stats = await asyncio.gather(*(one(n) for _, n in page))
        entries = []
        vanished = 0
        for (key, name), est in zip(page, stats):
            if est is None:
                vanished += 1
                continue
            shown = key[1]
            path = f"{base}/{shown}" if base else shown
            entries.append(await f.entry(be, real + [name], est, path, shown))
    result: dict[str, Any] = {"entries": entries, "next_cursor": encode_cursor(page[-1][0]) if more and page else None}
    if skipped:
        result["skipped"] = skipped
    if vanished:
        result["vanished"] = vanished
    return result


async def op_stat(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    segments = parse_path(args.get("path"), allow_root=True)
    async with f.pool().connection() as be:
        real = await f.resolve(be, segments)
        st = await be.stat(device_path(real))
        return await f.entry(be, real, st, await f.host_path(be, real), segments[-1] if segments else "")


async def op_mkdir(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    segments = parse_path(args.get("path"), allow_root=False)
    async with f.pool().connection() as be:
        f.require_writable(be)
        real = await f.resolve(be, segments, allow_new_last=True)
        parent = real[:-1]
        await f.check_dirs(be, parent)
        if await f.exists_ci(be, parent, real[-1]) is not None:
            raise HelperError("fs.exists", "an entry with that name exists")
        await be.mkdir(device_path(real))
        f.state.invalidate(f.root, device_path(parent))
        st = await be.stat(device_path(real))
        return await f.entry(be, real, st, await f.host_path(be, real))


async def op_move(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    src_seg = parse_path(args.get("from"), allow_root=False)
    dst_seg = parse_path(args.get("to"), allow_root=False)
    expect = _opt_str(args, "expect")
    expect_dest = _opt_str(args, "expect_dest")
    async with f.pool().connection() as be:
        f.require_writable(be)
        src = await f.resolve(be, src_seg)
        dst = await f.resolve(be, dst_seg, allow_new_last=True)
        if dst[: len(src)] == src and len(dst) > len(src):
            raise bad_args("cannot move a directory into itself")
        await f.check_dirs(be, src[:-1])
        await f.check_dirs(be, dst[:-1])
        sst = await be.stat(device_path(src))
        if expect is not None and version_token(sst) != expect:
            raise HelperError("fs.precondition_failed", "source changed since it was listed")
        same_parent = src[:-1] == dst[:-1]
        case_only = same_parent and src[-1] != dst[-1] and winnames.win_upper(src[-1]) == winnames.win_upper(dst[-1])
        names = await f.names_of(be, dst[:-1], fresh=True)
        if case_only and dst[-1] not in names:
            tmp = dst[:-1] + [f"{TEMP_PREFIX}{secrets.token_hex(6)}.mv"]
            await be.rename(device_path(src), device_path(tmp))
            try:
                await be.rename(device_path(tmp), device_path(dst))
            except BaseException as exc:
                restored = False
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(be.rename(device_path(tmp), device_path(src)), CLEANUP_TIMEOUT)
                    restored = True
                f.state.invalidate_tree(f.root)
                raise HelperError("fs.io", "case-only rename failed in its second step",
                                  details={"partial": not restored, "temporary": "/".join(tmp),
                                           "restored": restored}) from exc
        else:
            existing = next((n for n in names if winnames.win_upper(n) == winnames.win_upper(dst[-1])), None)
            if existing is not None:
                if expect_dest is None:
                    raise HelperError("fs.exists", "destination exists")
                dst = dst[:-1] + [existing]
                dstat = await be.stat(device_path(dst))
                if version_token(dstat) != expect_dest:
                    raise HelperError("fs.precondition_failed", "destination changed since it was listed")
                if dstat.type != sst.type:
                    raise HelperError("fs.is_dir" if dstat.type == "dir" else "fs.not_dir",
                                      "destination is of a different type")
                if dstat.type == "dir" and await be.listdir(device_path(dst)):
                    raise HelperError("fs.not_empty", "destination directory is not empty")
            await be.rename(device_path(src), device_path(dst))
        f.state.invalidate_tree(f.root)
        st = await be.stat(device_path(dst))
        return await f.entry(be, dst, st, await f.host_path(be, dst))


async def _walk(f: Files, be: FileBackend, real: list[str], host: str, out: list[tuple[list[str], str, RawStat]],
                ctx: "JobContext", last: list[float]) -> None:
    """Collect a tree depth-first, children before their directory; links are never followed."""
    names = await f.names_of(be, real, fresh=True)
    table = f.display_names(names)
    for name in sorted(names):
        child = real + [name]
        child_host = f"{host}/{table[name]}" if host else table[name]
        st = await be.stat(device_path(child))
        if st.type == "dir":
            await _walk(f, be, child, child_host, out, ctx, last)
        out.append((child, child_host, st))
        now = time.monotonic()
        if now - last[0] >= PROGRESS_INTERVAL:
            last[0] = now
            ctx.progress({"phase": "scan", "found": len(out)})


async def op_delete(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    segments = parse_path(args.get("path"), allow_root=False)
    expect = _opt_str(args, "expect")
    recursive = args.get("recursive", False)
    if not isinstance(recursive, bool):
        raise bad_args("recursive must be a boolean")
    deleted: list[str] = []
    ctx.job.partial["deleted_count"] = 0
    ctx.job.partial["deleted"] = deleted
    async with f.pool().connection() as be:
        f.require_writable(be)
        real = await f.resolve(be, segments)
        await f.check_dirs(be, real[:-1])
        st = await be.stat(device_path(real))
        if expect is not None and version_token(st) != expect:
            raise HelperError("fs.precondition_failed", "entry changed since it was listed")
        host = await f.host_path(be, real)
        plan: list[tuple[list[str], str, RawStat]] = []
        if st.type == "dir":
            await _walk(f, be, real, host, plan, ctx, [time.monotonic()])
            if plan and not recursive:
                raise HelperError("fs.not_empty", "directory is not empty")
        plan.append((real, host, st))
        ro = next((h for _, h, s in plan if s.read_only), None)
        if ro is not None:
            raise HelperError("fs.read_only", "the tree contains a read-only entry", details={"path": ro})
        total = len(plan)
        last = time.monotonic()
        recent: list[str] = []
        try:
            for child, child_host, _ in plan:
                try:
                    await be.remove(device_path(child))
                except HelperError as exc:
                    exc.details = {**(exc.details or {}), "failed": child_host,
                                   "deleted_count": len(deleted), "deleted": deleted[:MAX_REPORTED_DELETES]}
                    raise
                deleted.append(child_host)
                recent.append(child_host)
                ctx.job.partial["deleted_count"] = len(deleted)
                now = time.monotonic()
                if now - last >= PROGRESS_INTERVAL:
                    last = now
                    ctx.progress({"phase": "delete", "deleted": len(deleted), "total": total, "recent": recent})
                    recent = []
        finally:
            f.state.invalidate_tree(f.root)
            if len(deleted) > MAX_REPORTED_DELETES:
                ctx.job.partial["deleted"] = deleted[:MAX_REPORTED_DELETES]
                ctx.job.partial["deleted_truncated"] = True
    if recent:
        ctx.progress({"phase": "delete", "deleted": len(deleted), "total": total, "recent": recent})
    return {"deleted_count": len(deleted), "deleted": deleted[:MAX_REPORTED_DELETES],
            "deleted_truncated": len(deleted) > MAX_REPORTED_DELETES}


async def op_read(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    segments = parse_path(args.get("path"), allow_root=False)
    offset = _opt_int(args, "offset", 0, 1 << 62, 0) or 0
    length = _opt_int(args, "length", 0, 1 << 62)
    expect = _opt_str(args, "expect")
    data_out = ctx.data_out()
    async with f.pool().connection() as be:
        real = await f.resolve(be, segments)
        st = await be.stat(device_path(real))
        if st.type == "link":
            real, st = await f.follow_link(be, real, st)
        if st.type == "dir":
            raise HelperError("fs.is_dir", "is a directory")
        if st.type != "file":
            raise HelperError("fs.io", "not a regular file")
        token = version_token(st)
        if expect is not None and token != expect:
            raise HelperError("fs.precondition_failed", "file changed since it was listed")
        start = min(offset, st.size)
        end = st.size if length is None else min(st.size, start + length)
        sid = data_out.new_stream_id()
        ctx.progress({"stream": sid, "size": end - start, "version": token})
        sent = 0
        sha = hashlib.sha256()
        handle = await be.open(device_path(real), "r")
        finished = False
        reads: list[asyncio.Task[bytes]] = []
        try:
            pos = start
            last = time.monotonic()
            while pos < end or reads:
                while pos < end and len(reads) < READ_AHEAD:
                    n = min(READ_CHUNK, end - pos)
                    reads.append(asyncio.ensure_future(be.pread(handle, n, pos)))
                    pos += n
                data = await reads.pop(0)
                if not data:
                    break
                sha.update(data)
                await data_out.send(sid, sent, data)
                sent += len(data)
                now = time.monotonic()
                if now - last >= PROGRESS_INTERVAL:
                    last = now
                    ctx.progress({"stream": sid, "bytes": sent})
            st2 = await be.stat(device_path(real))
            if version_token(st2) != token or sent != end - start:
                finished = True
                await data_out.end(sid, sent, "fs.changed_during_read")
                raise HelperError("fs.changed_during_read", "the file changed while it was read",
                                  details={"bytes": sent})
            await data_out.end(sid, sent)
            finished = True
            return {"stream": sid, "bytes": sent, "sha256": sha.hexdigest(), "version": token}
        finally:
            for t in reads:
                t.cancel()
            if not finished:
                data_out.end_nowait(sid, sent, "cancelled")
            await _quiet(be.close(handle))


async def op_write(ctx: "JobContext", args: dict) -> dict:
    f = Files(ctx, args)
    segments = parse_path(args.get("path"), allow_root=False)
    mode = args.get("mode")
    if mode not in ("create", "replace"):
        raise bad_args("mode must be 'create' or 'replace'")
    expect = _opt_str(args, "expect")
    if mode == "replace" and expect is None:
        raise bad_args("expect is required for mode 'replace'")
    total = _opt_int(args, "length", 0, MAX_WRITE)
    if total is None:
        raise bad_args("length is required")
    want_sha = _opt_str(args, "sha256", 64)
    if want_sha is not None and (len(want_sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in want_sha)):
        raise bad_args("sha256 must be 64 hex characters")
    mtime_ns = _opt_int(args, "mtime_ns", 0, 1 << 63)
    sid = _opt_int(args, "stream", 1, 0xFFFFFFFF)
    if sid is None:
        raise bad_args("stream is required")
    data_in = ctx.data_in()
    async with f.pool().connection() as be:
        tmp: Optional[list[str]] = None
        handle = None
        committed = False
        stream = data_in.open_stream(sid, total)
        try:
            f.require_writable(be)
            real = await f.resolve(be, segments, allow_new_last=(mode == "create"))
            parent = real[:-1]
            await f.check_dirs(be, parent)

            async def precondition() -> None:
                if mode == "create":
                    if await f.exists_ci(be, parent, real[-1]) is not None:
                        raise HelperError("fs.exists", "an entry with that name exists")
                    return
                try:
                    cur = await be.stat(device_path(real))
                except HelperError as exc:
                    if exc.code == "fs.not_found":
                        raise HelperError("fs.precondition_failed", "file no longer exists") from exc
                    raise
                if cur.type == "dir":
                    raise HelperError("fs.is_dir", "destination is a directory")
                if cur.type != "file" or version_token(cur) != expect:
                    raise HelperError("fs.precondition_failed", "file changed since it was listed")

            await precondition()
            tmp = parent + [f"{TEMP_PREFIX}{secrets.token_hex(6)}.tmp"]
            handle = await be.open(device_path(tmp), "w")
            sha = hashlib.sha256()
            received = 0
            ctx.progress({"stream": sid, "credit": stream.grant(WRITE_WINDOW)})
            last = time.monotonic()
            while True:
                flags, _off, payload = await stream.read()
                if flags & FLAG_ERROR:
                    code = payload.decode("utf-8", "replace")[:64]
                    if code in ("data.flow_violation", "data.unavailable"):
                        raise HelperError(code, "bulk stream failed")
                    raise HelperError("cancelled", "host aborted the stream", details={"host_code": code})
                if payload:
                    if received + len(payload) > total:
                        raise HelperError("data.length_mismatch", "more bytes than declared")
                    await be.pwrite(handle, payload, received)
                    sha.update(payload)
                    received += len(payload)
                    if stream.granted < total and stream.granted - received < WRITE_WINDOW // 2:
                        ctx.progress({"stream": sid, "credit": stream.grant(WRITE_WINDOW), "bytes": received})
                        last = time.monotonic()
                    elif time.monotonic() - last >= PROGRESS_INTERVAL:
                        last = time.monotonic()
                        ctx.progress({"stream": sid, "bytes": received})
                if flags & FLAG_END:
                    break
            if received != total:
                raise HelperError("data.length_mismatch", "fewer bytes than declared",
                                  details={"received": received, "length": total})
            digest = sha.hexdigest()
            if want_sha is not None and digest != want_sha.lower():
                raise HelperError("data.hash_mismatch", "SHA-256 of the received bytes does not match")
            await be.close(handle)
            handle = None
            tst = await be.stat(device_path(tmp))
            if tst.size != total:
                raise HelperError("fs.io", "size on the device differs after upload")
            if mtime_ns is not None:
                await be.set_mtime(device_path(tmp), mtime_ns)
            await precondition()
            await be.rename(device_path(tmp), device_path(real))
            committed = True
            f.state.invalidate(f.root, device_path(parent))
            st = await be.stat(device_path(real))
            return {"bytes": received, "sha256": digest, "version": version_token(st),
                    "entry": await f.entry(be, real, st, await f.host_path(be, real))}
        finally:
            data_in.close_stream(sid)
            if handle is not None:
                await _quiet(be.close(handle))
            if tmp is not None and not committed:
                await _quiet(be.remove(device_path(tmp)))
                f.state.invalidate(f.root, device_path(tmp[:-1]))


async def op_crash_collect(ctx: "JobContext", args: dict) -> dict:
    link = ctx.link()
    await link.crash_flush()
    ctx.files_state().invalidate_tree("crash")
    return {"collected": True}
