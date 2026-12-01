# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Platform specifics for the inherited pipes.

On Windows the host passes raw HANDLE values of two inherited anonymous pipes on the command line; they are
turned into C runtime file descriptors with ``msvcrt.open_osfhandle``. Anonymous pipes on Windows do not support
overlapped I/O, so all pipe I/O in the helper runs on dedicated threads with blocking reads and writes, which is
the same code path on every platform. On POSIX (used by the test-suite) the values are file descriptors.
"""

from __future__ import annotations

import os
import sys

IS_WINDOWS = sys.platform == "win32"


def fd_from_inherited(value: int, *, readable: bool) -> int:
    """Return a file descriptor for an inherited pipe handle (Windows) or descriptor (POSIX)."""
    if value < 0:
        raise ValueError("negative handle")
    if IS_WINDOWS:
        import msvcrt  # noqa: PLC0415 - Windows only

        flags = (os.O_RDONLY if readable else os.O_WRONLY) | os.O_BINARY  # type: ignore[attr-defined]
        return msvcrt.open_osfhandle(value, flags)  # type: ignore[attr-defined]
    os.fstat(value)  # raises OSError when the descriptor is not open
    return value


def set_binary(fd: int) -> None:
    """Disable CR/LF translation on a standard stream (Windows only)."""
    if IS_WINDOWS:
        import msvcrt  # noqa: PLC0415

        msvcrt.setmode(fd, os.O_BINARY)  # type: ignore[attr-defined]


def make_non_inheritable(fd: int) -> None:
    """The helper never starts child processes, but make sure nothing it holds leaks into one."""
    try:
        os.set_inheritable(fd, False)
    except OSError:
        pass
