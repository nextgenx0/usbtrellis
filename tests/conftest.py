# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from usbtrellis.testing.fakes import FakeDevice  # noqa: E402
from usbtrellis.testing.harness import HelperHarness  # noqa: E402


@pytest.fixture
def device() -> FakeDevice:
    return FakeDevice()


@pytest.fixture
def h(device: FakeDevice):
    harness = HelperHarness(device).start()
    harness.ready()
    yield harness
    harness.close()


@pytest.fixture
def raw(device: FakeDevice):
    """A started helper that has not done the handshake."""
    harness = HelperHarness(device).start()
    yield harness
    harness.close()


def touch(finger: int, phase: str, x: float = 0.5, y: float = 0.5) -> dict:
    return {"finger": finger, "phase": phase, "x": x, "y": y}
