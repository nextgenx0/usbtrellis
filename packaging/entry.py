# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""PyInstaller entry point (absolute import; the package's __main__ uses a relative one)."""

import sys

from usbtrellis.cli import main

if __name__ == "__main__":
    sys.exit(main())
