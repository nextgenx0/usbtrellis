# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Minimum-delay waits checked against the monotonic clock.

Event-loop timers are not a lower bound: on Windows the loop's timer and the OS wait can return up to one timer
tick (about 15.6 ms) early. Every wait that guarantees a minimum spacing therefore sleeps, then re-checks
``time.monotonic()`` and tops up until the deadline has really passed.
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable


async def sleep_until(deadline: float) -> None:
    """Return only once ``time.monotonic() >= deadline``."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(remaining)


async def sleep_until_on(clock: Callable[[], float], deadline: float) -> None:
    """Return only once ``clock() >= deadline`` (for example ``time.perf_counter``, which has high resolution on
    every platform, whereas time.monotonic() ticks in about 15.6 ms steps on Windows before Python 3.13)."""
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return
        await asyncio.sleep(remaining)


async def sleep_at_least(seconds: float) -> None:
    await sleep_until(time.monotonic() + seconds)
