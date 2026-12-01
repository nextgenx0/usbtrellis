# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Test-only fakes and harness. Excluded from release builds; refuses to load in a frozen build."""

import sys

# The test-flavoured bundle (packaging/usbtrellis-helper-test.spec, never released) sets the marker in a runtime hook;
# release bundles do not contain this package at all, which CI checks.
if getattr(sys, "frozen", False) and not getattr(sys, "_usbtrellis_test_bundle", False):  # PyInstaller release build
    raise ImportError("usbtrellis.testing is not available in release builds")
