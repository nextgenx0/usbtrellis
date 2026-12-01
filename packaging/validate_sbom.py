# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Validate a CycloneDX 1.5 JSON SBOM against the official schema (tools environment: cyclonedx-python-lib).

    python packaging/validate_sbom.py out/usbtrellis-helper-sbom.cdx.json
"""

import json
import sys

from cyclonedx.schema import SchemaVersion
from cyclonedx.validation.json import JsonStrictValidator


def main() -> int:
    text = open(sys.argv[1], encoding="utf-8").read()
    error = JsonStrictValidator(SchemaVersion.V1_5).validate_str(text)
    if error is not None:
        print(f"SBOM invalid: {error}")
        return 1
    print(f"SBOM valid (CycloneDX 1.5): {len(json.loads(text)['components'])} components")
    return 0


if __name__ == "__main__":
    sys.exit(main())
