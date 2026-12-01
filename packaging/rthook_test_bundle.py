# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
# PyInstaller runtime hook of the TEST-ONLY bundle: lets usbtrellis.testing import in this frozen build.
# The release spec does not use it and does not contain usbtrellis.testing at all.
import sys

sys._usbtrellis_test_bundle = True
