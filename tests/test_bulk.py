# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Bulk data channel over real os.pipe pairs: framing, integrity (SHA-256), interleaving, credit."""

import asyncio
import hashlib
import os
import random
import threading

from usbtrellis.bulk import (
    FLAG_END,
    FLAG_ERROR,
    HEADER_SIZE,
    MAX_PAYLOAD,
    DataIn,
    DataOut,
    decode_header,
    encode_header,
)


def test_header_layout():
    h = encode_header(7, FLAG_END, 1 << 40, 1234)
    assert len(h) == HEADER_SIZE == 20
    assert h[:4] == (7).to_bytes(4, "little") and h[16:20] == (1234).to_bytes(4, "little")
    assert decode_header(h) == (7, FLAG_END, 1 << 40, 1234)


def _read_frames(fd, out, done):
    def exact(n):
        b = b""
        while len(b) < n:
            c = os.read(fd, n - len(b))
            if not c:
                return None
            b += c
        return b

    while True:
        head = exact(HEADER_SIZE)
        if head is None:
            break
        sid, flags, off, ln = decode_header(head)
        payload = exact(ln) if ln else b""
        out.append((sid, flags, off, payload))
    done.set()


def test_data_out_interleaved_integrity_and_backpressure():
    r, w = os.pipe()
    frames, done = [], threading.Event()
    reader = threading.Thread(target=_read_frames, args=(r, frames, done))
    blobs = {1: os.urandom(5 * MAX_PAYLOAD + 17), 2: os.urandom(3 * MAX_PAYLOAD), 3: b""}

    async def main():
        out = DataOut(w, asyncio.get_running_loop(), max_pending=2 * MAX_PAYLOAD)

        async def send(sid, data):
            off = 0
            while off < len(data):
                chunk = data[off: off + MAX_PAYLOAD]
                await out.send(sid, off, chunk)
                assert out._pending <= out.max_pending + MAX_PAYLOAD + 40  # producers wait for space
                off += len(chunk)
            await out.end(sid, off)

        await asyncio.gather(*(send(s, d) for s, d in blobs.items()))
        await asyncio.to_thread(out.close, 2.0)

    reader.start()  # consumer starts while producers are blocked on backpressure
    asyncio.run(main())
    done.wait(5)
    for sid, data in blobs.items():
        got = b"".join(p for s, f, o, p in frames if s == sid and not f & FLAG_ERROR)
        assert hashlib.sha256(got).digest() == hashlib.sha256(data).digest()
        offsets = [o for s, f, o, p in frames if s == sid]
        assert offsets == sorted(offsets)
        assert [f for s, f, o, p in frames if s == sid][-1] == FLAG_END
    assert len({s for s, *_ in frames}) == 3


def test_data_in_credit_and_flow_violation():
    r, w = os.pipe()
    errors = []

    async def main():
        loop = asyncio.get_running_loop()
        din = DataIn(r, loop, on_error=lambda c, m: errors.append(c))
        a = din.open_stream(1, 3 * MAX_PAYLOAD)
        b = din.open_stream(2, 1000)
        a.grant(2 * MAX_PAYLOAD)
        b.grant(1000)
        payload = os.urandom(MAX_PAYLOAD)

        def host():
            os.write(w, encode_header(2, 0, 0, 500) + payload[:500])
            os.write(w, encode_header(1, 0, 0, MAX_PAYLOAD) + payload)
            os.write(w, encode_header(2, FLAG_END, 500, 500) + payload[500:1000])
            os.write(w, encode_header(1, 0, MAX_PAYLOAD, MAX_PAYLOAD) + payload)
            os.write(w, encode_header(1, 0, 2 * MAX_PAYLOAD, 10) + b"x" * 10)  # beyond credit
            os.write(w, encode_header(99, 0, 0, 3) + b"zzz")  # unknown stream: dropped
            os.close(w)

        await asyncio.to_thread(host)
        got_b = b""
        while True:
            f, o, p = await asyncio.wait_for(b.read(), 2)
            got_b += p
            if f & FLAG_END:
                break
        assert got_b == payload[:1000]
        got_a = []
        while True:
            f, o, p = await asyncio.wait_for(a.read(), 2)
            if f & FLAG_ERROR:
                assert p == b"data.flow_violation"
                break
            got_a.append(p)
        assert b"".join(got_a) == payload * 2
        await asyncio.sleep(0.1)
        assert din.orphan_frames == 1

    asyncio.run(main())
    assert errors == ["data.closed"]


def test_data_in_oversize_frame_desyncs_only_data_channel():
    r, w = os.pipe()
    errors = []

    async def main():
        din = DataIn(r, asyncio.get_running_loop(), on_error=lambda c, m: errors.append(c))
        s = din.open_stream(5, 10)
        s.grant(10)
        os.write(w, encode_header(5, 0, 0, MAX_PAYLOAD + 1))
        f, o, p = await asyncio.wait_for(s.read(), 2)
        assert f & FLAG_ERROR and p == b"data.unavailable"
        os.close(w)

    asyncio.run(main())
    assert errors[0] == "data.desync"


def test_random_chunking_roundtrip():
    rng = random.Random(7)
    r, w = os.pipe()
    data = os.urandom(2 * 1024 * 1024)
    frames, done = [], threading.Event()
    threading.Thread(target=_read_frames, args=(r, frames, done)).start()

    async def main():
        out = DataOut(w, asyncio.get_running_loop())
        off = 0
        while off < len(data):
            n = rng.randint(1, 300_000)
            await out.send(4, off, data[off: off + n])
            off += min(n, len(data) - off)
        await out.end(4, off)
        await asyncio.to_thread(out.close, 2.0)

    asyncio.run(main())
    done.wait(5)
    assert b"".join(p for *_, p in frames) == data
