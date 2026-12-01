# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Entry point of the TEST-ONLY bundle (packaging/usbtrellis-helper-test.spec): the helper wired to the fake device.

Never released: it exists so CI can run the process-level conformance tests against frozen code.
"""

import sys

from usbtrellis.testing.fake_main import main

if __name__ == "__main__":
    sys.exit(main())
