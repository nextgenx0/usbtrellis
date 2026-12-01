# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""SBOM (CycloneDX 1.5 JSON), licence report and THIRD_PARTY_LICENSES.txt for a built bundle.

Run with the BUILD environment's Python, after PyInstaller, from the repository root:

    python packaging/bundle_report.py --manifest dist/usbtrellis-helper.manifest.json --bundle dist/usbtrellis-helper \
        --sbom out/usbtrellis-helper-sbom.cdx.json --report out/licence-report.md [--commit SHA]

Every file PyInstaller put into the bundle (the manifest the spec writes) is traced back to the installed
distribution that owns it (RECORD files), to CPython, to the PyInstaller bootloader or to the helper's own source.
Only distributions with at least one file in the bundle appear in the SBOM. Exit status 1 when a component's
licence is known to be incompatible with GPL-3.0-or-later or a bundled file cannot be attributed; licences that
cannot be classified automatically are listed for review but do not fail the run.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.metadata as md
import json
import os
import platform
import re
import sys
import sysconfig
import uuid
from pathlib import Path

HELPER = Path(__file__).resolve().parent.parent

# SPDX ids (and common free-text spellings) that may be combined with GPL-3.0-or-later code in one work.
COMPATIBLE = {
    "MIT", "MIT-0", "BSD-2-Clause", "BSD-3-Clause", "0BSD", "ISC", "Apache-2.0", "PSF-2.0", "Python-2.0",
    "Unlicense", "Zlib", "MPL-2.0", "HPND", "LGPL-2.1-or-later", "LGPL-3.0-or-later", "LGPL-3.0-only",
    "GPL-2.0-or-later", "GPL-3.0-or-later", "GPL-3.0-only", "LGPL-2.1-only", "CC0-1.0", "BSL-1.0", "X11",
    "Python-2.0.1", "public-domain", "MIT-CMU", "Unicode-3.0", "Unicode-DFS-2016", "bzip2-1.0.6", "curl",
    # compiler runtime shipped with CPython for Windows: a System Library in the sense of GPL-3.0 section 1
    "LicenseRef-Microsoft-VC-Redistributable",
}
# Known to be incompatible with GPL-3.0-or-later (or not free software).
INCOMPATIBLE = {
    "GPL-2.0-only", "GPL-2.0", "LGPL-2.0-only", "EPL-1.0", "CDDL-1.0", "CDDL-1.1", "SSPL-1.0", "BUSL-1.1",
    "CC-BY-NC-4.0", "CC-BY-NC-SA-4.0", "Proprietary", "PolyForm-Noncommercial-1.0.0", "Commons-Clause",
}
ALIASES = {
    "mit": "MIT", "mit license": "MIT", "the mit license": "MIT", "mit-license": "MIT", "expat": "MIT",
    "bsd": "BSD-3-Clause", "bsd license": "BSD-3-Clause", "new bsd": "BSD-3-Clause", "new bsd license": "BSD-3-Clause",
    "bsd-3": "BSD-3-Clause", "3-clause bsd": "BSD-3-Clause", "modified bsd": "BSD-3-Clause",
    "bsd 3-clause": "BSD-3-Clause", "bsd-2": "BSD-2-Clause", "simplified bsd": "BSD-2-Clause",
    "apache 2.0": "Apache-2.0", "apache-2": "Apache-2.0", "apache license 2.0": "Apache-2.0",
    "apache software license": "Apache-2.0", "apache license, version 2.0": "Apache-2.0",
    "apache 2": "Apache-2.0", "apache2": "Apache-2.0", "asl 2": "Apache-2.0",
    "psf": "PSF-2.0", "psfl": "PSF-2.0", "python software foundation license": "PSF-2.0",
    "isc license": "ISC", "isc license (iscl)": "ISC", "mozilla public license 2.0 (mpl 2.0)": "MPL-2.0",
    "gplv3": "GPL-3.0-only", "gpl-3.0": "GPL-3.0-only", "gpl v3": "GPL-3.0-only", "gnu gplv3": "GPL-3.0-only",
    "gplv3+": "GPL-3.0-or-later", "gpl-3.0+": "GPL-3.0-or-later", "gpl-3.0-or-later": "GPL-3.0-or-later",
    "gnu general public license v3 or later (gplv3+)": "GPL-3.0-or-later",
    "gnu general public license v3 (gplv3)": "GPL-3.0-only",
    "gnu general public license v2 or later (gplv2+)": "GPL-2.0-or-later",
    "gnu general public license v2 (gplv2)": "GPL-2.0-only", "gplv2": "GPL-2.0-only",
    "gnu lesser general public license v2 or later (lgplv2+)": "LGPL-2.1-or-later",
    "gnu lesser general public license v3 (lgplv3)": "LGPL-3.0-only",
    "gnu lesser general public license v3 or later (lgplv3+)": "LGPL-3.0-or-later",
    "gnu library or lesser general public license (lgpl)": "LGPL-2.1-or-later",
    "lgpl": "LGPL-2.1-or-later", "lgplv3": "LGPL-3.0-only", "lgplv2+": "LGPL-2.1-or-later",
    "public domain": "public-domain", "unlicense": "Unlicense", "the unlicense (unlicense)": "Unlicense",
    "zlib/libpng": "Zlib", "zlib/libpng license": "Zlib", "boost software license 1.0 (bsl-1.0)": "BSL-1.0",
    "historical permission notice and disclaimer (hpnd)": "HPND",
}
# Distributions whose metadata does not state a licence the classifier can read; each entry was checked by hand
# against the licence files inside that exact wheel version. A version change drops the override (review again).
OVERRIDES = {
    "asgimiddlewarestaticfile": ("0.7.0", "MIT", "no licence in metadata; LICENSE file in the wheel is MIT"),
    "asgiwebdav": ("2.3.0", "MIT", "no licence in metadata; LICENSE file in the wheel is MIT"),
    "remotezip2": ("0.0.2", "MIT AND GPL-3.0-only",
                   "metadata says GPL-3.0, LICENSE file in the wheel is MIT; either is compatible"),
    "ptyprocess": ("0.7.0", "ISC", "metadata UNKNOWN; LICENSE file is ISC; not on Windows"),
    "sslpsk-pmd3": ("1.2.2", "Apache-2.0", "metadata 'Apache License'; only on Python < 3.13"),
    "symbolicator-server": ("0.7.0", "", "NO LICENCE: none in metadata, wheel or upstream repository; imported "
                                         "through apple_symbols by pymobiledevice3.services.crash_reports"),
}
SPDX_TOKEN = re.compile(r"\(|\)|\bAND\b|\bOR\b|\bWITH\b|[^\s()]+")


def norm_token(tok: str) -> str:
    return ALIASES.get(tok.strip().lower(), tok.strip())


def licence_of(dist: md.Distribution) -> tuple[str, str]:
    """(licence as found, normalised SPDX-ish expression)."""
    meta = dist.metadata
    expr = meta.get("License-Expression")
    if expr:
        return expr, expr
    raw = (meta.get("License") or "").strip()
    classifiers = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    classifiers = [c for c in classifiers if c not in ("OSI Approved",)]
    if raw and len(raw) < 80 and "\n" not in raw:
        return raw, norm_token(raw) if raw.lower() in ALIASES else raw
    if classifiers:
        mapped = [norm_token(c) for c in classifiers]
        return "; ".join(classifiers), " OR ".join(dict.fromkeys(mapped))
    if raw:  # a whole licence text in the License field
        first = raw.splitlines()[0][:80]
        return first, norm_token(first)
    return "", ""


def verdict(expr: str) -> str:
    """'compatible', 'incompatible' or 'review' for GPL-3.0-or-later."""
    if not expr:
        return "review"
    tokens = [t for t in SPDX_TOKEN.findall(expr)]
    # WITH <exception> keeps the base licence's class (exceptions only add permissions)
    cleaned, skip = [], False
    for t in tokens:
        if skip:
            skip = False
            continue
        if t == "WITH":
            skip = True
            continue
        cleaned.append(t)

    def cls(t: str) -> str:
        t = norm_token(t)
        if t in COMPATIBLE:
            return "compatible"
        if t in INCOMPATIBLE:
            return "incompatible"
        return "review"

    # evaluate OR-of-ANDs without parentheses nesting beyond one level (enough for package metadata)
    flat = [t for t in cleaned if t not in ("(", ")")]
    alternatives, current = [], []
    for t in flat:
        if t == "OR":
            alternatives.append(current)
            current = []
        elif t != "AND":
            current.append(cls(t))
    alternatives.append(current)
    results = []
    for alt in alternatives:
        if not alt:
            continue
        if "incompatible" in alt:
            results.append("incompatible")
        elif "review" in alt:
            results.append("review")
        else:
            results.append("compatible")
    if "compatible" in results:
        return "compatible"
    if results and all(r == "incompatible" for r in results):
        return "incompatible"
    return "review"


def licence_files(dist: md.Distribution) -> list[Path]:
    out = []
    for f in dist.files or []:
        parts = Path(str(f)).parts
        name = parts[-1].upper()
        in_info = any(p.endswith(".dist-info") for p in parts[:-1])
        if in_info and ("licenses" in parts or "licences" in parts or name.startswith(
                ("LICENSE", "LICENCE", "COPYING", "NOTICE", "AUTHORS", "COPYRIGHT"))):
            path = Path(dist.locate_file(f))
            if path.is_file():
                out.append(path)
    return out


def file_owner_map() -> dict[str, md.Distribution]:
    owners: dict[str, md.Distribution] = {}
    for dist in md.distributions():
        for f in dist.files or []:
            try:
                owners[os.path.normcase(str(Path(dist.locate_file(f)).resolve()))] = dist
            except OSError:
                continue
    return owners


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--bundle", required=True, help="the onedir bundle folder (THIRD_PARTY_LICENSES.txt goes here)")
    ap.add_argument("--sbom", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--commit", default="")
    ns = ap.parse_args()

    manifest = json.load(open(ns.manifest, encoding="utf-8"))
    owners = file_owner_map()
    base = Path(sys.base_prefix).resolve()
    stdlib = {Path(sysconfig.get_paths()[k]).resolve() for k in ("stdlib", "platstdlib")}
    stdlib |= {base / "DLLs", base}
    bootloader = Path(manifest["bootloader"]).resolve()

    bundled: dict[str, dict] = {}  # component key -> info
    unattributed: list[str] = []

    def add(key: str, info: dict, src: str) -> None:
        entry = bundled.setdefault(key, {**info, "files": 0})
        entry["files"] += 1

    entries = [(k, n, s) for k in ("pure", "binaries", "datas", "scripts") for n, s in manifest[k]]
    pyi_dists = {"pyinstaller", "pyinstaller-hooks-contrib"}
    for kind, name, src in entries:
        if not src:
            continue
        p = Path(src).resolve()
        unresolved = Path(src).absolute()
        dist = owners.get(os.path.normcase(str(p)))
        if p.name.lower() == "wintun.dll":
            add("wintun", {"licence": p.parent.parent.parent / "LICENSE.txt"}, src)  # ships inside pytun-pmd3
        elif dist is not None and dist.metadata["Name"].lower() in pyi_dists:
            add("pyinstaller-runtime", {}, src)  # run-time hooks and loader modules embedded in the executable
        elif dist is not None:
            add("pypi:" + dist.metadata["Name"].lower(), {"dist": dist}, src)
        elif HELPER in p.parents:
            add("usbtrellis-helper", {}, src)
        elif p.name.lower().startswith(("vcruntime", "msvcp", "concrt", "ucrtbase", "api-ms-win-")):
            add("msvc-runtime", {}, src)  # copied from the Python installation; Microsoft redistributable
        elif name == "base_library.zip" or any(
                root == q or root in q.parents for root in stdlib for q in (p, unresolved)) \
                and "site-packages" not in p.parts:
            add("cpython", {}, src)  # base_library.zip is PyInstaller's archive of CPython's own stdlib modules
        else:
            unattributed.append(f"{kind}: {name} <- {src}")
    add("pyinstaller-runtime", {}, str(bootloader))

    py_version = platform.python_version()
    helper_version = re.search(r'^version = "([^"]+)"', (HELPER / "pyproject.toml").read_text(), re.M).group(1)
    rows = []  # (name, version, found, expr, verdict, files, licence_paths, purl, kind)
    for key, info in sorted(bundled.items()):
        if key == "usbtrellis-helper":
            rows.append(("usbtrellis-helper", helper_version, "GPL-3.0-or-later", "GPL-3.0-or-later", "compatible",
                         info["files"], [HELPER / "LICENSE"], "", "application"))
        elif key == "cpython":
            lic = [p for p in (base / "LICENSE.txt", base / "LICENSE") if p.is_file()]
            if not lic:
                lic = [p for p in Path(sysconfig.get_paths()["stdlib"]).glob("LICENSE*") if p.is_file()]
            rows.append(("CPython", py_version, "PSF-2.0 (includes third-party notices in its LICENSE file)",
                         "PSF-2.0", "compatible", info["files"], lic, "pkg:generic/cpython@" + py_version, "framework"))
        elif key == "wintun":
            # Proprietary "Prebuilt Binaries License" of WireGuard LLC: redistribution allowed only alongside software
            # that uses it through wintun.h. Not a free licence; pytun-pmd3 (GPL-3.0-or-later) ships it and loads it
            # on import. Needs a decision before public release (BUILD.md "Licence findings").
            lic = info["licence"]
            if not lic.is_file():  # the licence requires its text to travel with the DLL
                unattributed.append(f"wintun.dll without its licence text (expected {lic})")
            rows.append(("Wintun (wintun.dll, inside pytun-pmd3)", "prebuilt", "Wintun Prebuilt Binaries License",
                         "LicenseRef-Wintun-Prebuilt-Binaries", "review", info["files"],
                         [lic] if lic.is_file() else [], "", "library"))
        elif key == "msvc-runtime":
            rows.append(("Microsoft Visual C++ runtime DLLs", "from CPython " + py_version,
                         "Microsoft Visual C++ Redistributable licence",
                         "LicenseRef-Microsoft-VC-Redistributable", "compatible", info["files"], [],
                         "", "library"))
        elif key == "pyinstaller-runtime":
            # COPYING.txt of PyInstaller: bootloader and PyInstaller/loader are GPL-2.0-or-later with the Bootloader
            # exception; run-time hooks (PyInstaller's and pyinstaller-hooks-contrib's) are Apache-2.0. The rest of
            # PyInstaller (GPL-2.0) is a build tool and is not in the bundle.
            d = md.distribution("pyinstaller")
            expr = "GPL-2.0-or-later WITH Bootloader-exception AND Apache-2.0"
            rows.append(("PyInstaller bootloader and run-time hooks", d.version, expr, expr, "compatible",
                         info["files"], licence_files(d) + licence_files(md.distribution("pyinstaller-hooks-contrib")),
                         f"pkg:pypi/pyinstaller@{d.version}#bootloader", "library"))
        else:
            d = info["dist"]
            found, expr = licence_of(d)
            name = d.metadata["Name"]
            v = verdict(expr)
            key_name = name.lower().replace("_", "-")
            if key_name in OVERRIDES and OVERRIDES[key_name][0] == d.version:
                _ver, expr, note = OVERRIDES[key_name]
                found = f"{found or 'not declared'} [{note}]"
                v = verdict(expr) if expr else "review"
            rows.append((name, d.version, found, expr, v, info["files"], licence_files(d),
                         f"pkg:pypi/{key_name}@{d.version}", "library"))

    # --- SBOM ----------------------------------------------------------------------------------------------------
    def licences(expr: str, found: str) -> list[dict]:
        if expr.startswith("LicenseRef-"):
            return [{"expression": expr}]
        if expr and verdict(expr) != "review" and " " not in expr:
            return [{"license": {"id": expr}}] if expr != "public-domain" else [{"license": {"name": "Public Domain"}}]
        if expr and verdict(expr) != "review":
            return [{"expression": expr}]
        return [{"license": {"name": (found or "unknown")[:200]}}]

    components = []
    for name, ver, found, expr, v, nfiles, _lic, purl, kind in rows:
        if name == "usbtrellis-helper":
            continue
        c = {"type": kind, "bom-ref": purl or name, "name": name, "version": ver, "licenses": licences(expr, found),
             "properties": [{"name": "usbtrellis:bundled-files", "value": str(nfiles)},
                            {"name": "usbtrellis:gpl3-compatibility", "value": v}]}
        if purl.startswith("pkg:pypi/") and "#" not in purl:
            c["purl"] = purl
        components.append(c)
    bom = {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "serialNumber": f"urn:uuid:{uuid.uuid4()}", "version": 1,
        "metadata": {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
            "tools": {"components": [{"type": "application", "name": "usbtrellis-helper packaging/bundle_report.py"}]},
            "component": {"type": "application", "bom-ref": "usbtrellis-helper", "name": "usbtrellis-helper",
                          "version": helper_version, "licenses": [{"license": {"id": "GPL-3.0-or-later"}}],
                          "properties": [{"name": "usbtrellis:commit", "value": ns.commit or "unknown"},
                                         {"name": "usbtrellis:platform", "value": f"{sys.platform} {platform.machine()}"},
                                         {"name": "usbtrellis:lock", "value": "packaging/build.lock (sha256-pinned)"}]},
        },
        "components": components,
        "dependencies": [{"ref": "usbtrellis-helper", "dependsOn": [c["bom-ref"] for c in components]}],
    }
    os.makedirs(os.path.dirname(os.path.abspath(ns.sbom)), exist_ok=True)
    with open(ns.sbom, "w", encoding="utf-8") as f:
        json.dump(bom, f, indent=1)

    # --- THIRD_PARTY_LICENSES.txt in the bundle ------------------------------------------------------------------
    sep = "=" * 100
    parts = [f"usbtrellis helper {helper_version} - licences of everything in this folder\n\n"
             "usbtrellis-helper itself is GPL-3.0-or-later (see LICENSE). Corresponding source: see SOURCE.txt.\n"
             "Below: every bundled third-party component, its declared licence and its licence files.\n"]
    for name, ver, found, expr, v, nfiles, lic, _purl, _kind in rows:
        if name == "usbtrellis-helper":
            continue
        parts.append(f"\n{sep}\n{name} {ver}\nLicence: {found or 'not declared'}\n{sep}\n")
        for p in lic:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            parts.append(f"\n--- {p.name} ---\n{text}\n")
        if not lic:
            parts.append("\n(no licence file shipped in the distribution; see the declared licence above)\n")
    Path(ns.bundle, "THIRD_PARTY_LICENSES.txt").write_text("".join(parts), encoding="utf-8")
    # PyInstaller puts data files under _internal; the helper's own licence also goes next to the executable.
    Path(ns.bundle, "LICENSE").write_bytes((HELPER / "LICENSE").read_bytes())
    Path(ns.bundle, "SOURCE.txt").write_text(
        "usbtrellis helper - corresponding source (GPL-3.0-or-later, section 6)\n\n"
        f"Built from commit {ns.commit or 'unknown'}. The complete corresponding source of this build (the whole\n"
        "repository tree including packaging/build.lock and the CI workflow that built it) is distributed alongside this\n"
        "bundle as usbtrellis-helper-source-<commit>.zip and attached to every release on the project's GitHub page.\n"
        "If you received this bundle without it, ask whoever gave you the bundle for it (GPL-3.0, section 6).\n",
        encoding="utf-8")

    # --- licence report ----------------------------------------------------------------------------------------
    bad = [r for r in rows if r[4] == "incompatible"]
    review = [r for r in rows if r[4] == "review"]
    lines = [f"# Licence report: usbtrellis-helper {helper_version}", "",
             f"Commit `{ns.commit or 'unknown'}`, Python {py_version}, {sys.platform}. "
             f"{len(rows)} components with files in the bundle; {len(entries)} bundled files traced.", "",
             f"- Incompatible with GPL-3.0-or-later: **{len(bad)}**" + (
                 ": " + ", ".join(f"{r[0]} ({r[3]})" for r in bad) if bad else ""),
             f"- Needing manual review (licence not classified automatically): **{len(review)}**" + (
                 ": " + ", ".join(f"{r[0]} ({r[2] or 'none declared'})" for r in review) if review else ""),
             f"- Bundled files not attributed to any component: **{len(unattributed)}**", "",
             "| Component | Version | Declared licence | Normalised | GPL-3.0-or-later | Files | Licence files |",
             "|---|---|---|---|---|---|---|"]
    for name, ver, found, expr, v, nfiles, lic, _purl, _kind in rows:
        lines.append(f"| {name} | {ver} | {found.replace('|', '/')} | {expr.replace('|', '/')} | {v} | {nfiles} | "
                     f"{', '.join(p.name for p in lic) or '-'} |")
    if unattributed:
        lines += ["", "## Unattributed bundled files", ""] + [f"- `{u}`" for u in unattributed]
    with open(ns.report, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines[:8]))
    return 1 if bad or unattributed else 0


if __name__ == "__main__":
    sys.exit(main())
