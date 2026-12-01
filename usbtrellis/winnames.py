# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Windows-safe display names for device directory entries (option ``names: "windows"``).

Rules (from Microsoft's "Naming Files, Paths, and Namespaces" documentation):
* no ``< > : " / \\ | ? *`` and no characters 0-31;
* no trailing dot or space;
* not a reserved device name (CON, PRN, AUX, NUL, COM0-9, LPT0-9 and the superscript-digit forms,
  CONIN$, CONOUT$), also when followed by an extension;
* at most 255 UTF-16 code units;
* unique case-insensitively within the directory (simple upper-casing, as NTFS compares names).

Mapping:
* a valid name that does not collide is passed through unchanged;
* in a case-insensitive collision group of valid names the smallest name (code-point order) keeps its name;
* every other name gets a sanitised stem plus ``~`` and a hash of its real name before the extension. The hash
  depends only on the entry's own name, so adding or removing unrelated entries does not change it.
* resolution from a display name always goes through this table built from the directory's real names.
"""

from __future__ import annotations

import hashlib

FORBIDDEN = frozenset('<>:"/\\|?*')
_SUPERSCRIPTS = "¹²³"
RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
    + [f"COM{d}" for d in "0123456789" + _SUPERSCRIPTS]
    + [f"LPT{d}" for d in "0123456789" + _SUPERSCRIPTS]
)
MAX_UTF16 = 255
HASH_LEN = 6
MAX_EXT = 16


def win_upper(name: str) -> str:
    """Upper-case one code point at a time (no length-changing mappings such as German sharp s)."""
    out = []
    for ch in name:
        up = ch.upper()
        out.append(up if len(up) == 1 else ch)
    return "".join(out)


def utf16_len(name: str) -> int:
    return len(name.encode("utf-16-le", "surrogatepass")) // 2


def _reserved(name: str) -> bool:
    stem = name.split(".", 1)[0].rstrip(" ")
    return win_upper(stem) in RESERVED


def is_valid(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if any(ch in FORBIDDEN or ord(ch) < 32 for ch in name):
        return False
    if name[-1] in ". ":
        return False
    if _reserved(name):
        return False
    return utf16_len(name) <= MAX_UTF16


def _split_ext(name: str) -> tuple[str, str]:
    dot = name.rfind(".")
    if dot > 0 and len(name) - dot - 1 <= MAX_EXT:
        ext = name[dot:]
        if is_valid("x" + ext):
            return name[:dot], ext
    return name, ""


def _clean(text: str) -> str:
    return "".join("_" if (ch in FORBIDDEN or ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF) else ch for ch in text)


def _with_suffix(real: str, hash_len: int) -> str:
    digest = hashlib.sha256(real.encode("utf-8", "surrogatepass")).hexdigest()[:hash_len]
    stem, ext = _split_ext(real)
    stem = _clean(stem).rstrip(" .")
    ext = _clean(ext)
    if not stem:
        stem = "_"
    if _reserved(stem):
        stem = "_" + stem
    tail = f"~{digest}{ext}"
    while utf16_len(stem + tail) > MAX_UTF16 and stem:
        stem = stem[:-1]
    stem = stem.rstrip(" .") or "_"
    return stem + tail


def map_directory(names: list[str]) -> dict[str, str]:
    """Return ``{real name: display name}`` for one directory's entries."""
    result: dict[str, str] = {}
    groups: dict[str, list[str]] = {}
    needs_suffix: list[str] = []
    for name in names:
        if is_valid(name):
            groups.setdefault(win_upper(name), []).append(name)
        else:
            needs_suffix.append(name)
    taken: set[str] = set()
    for key, members in groups.items():
        keeper = min(members)
        result[keeper] = keeper
        taken.add(key)
        needs_suffix.extend(m for m in members if m != keeper)
    for name in sorted(needs_suffix):
        hash_len = HASH_LEN
        display = _with_suffix(name, hash_len)
        while win_upper(display) in taken and hash_len < 64:
            hash_len += 2
            display = _with_suffix(name, hash_len)
        taken.add(win_upper(display))
        result[name] = display
    return result


def resolve(names: list[str], display: str) -> str | None:
    """Real name for ``display`` in a directory whose real names are ``names`` (case-insensitive match)."""
    table = map_directory(names)
    exact = [real for real, disp in table.items() if disp == display]
    if exact:
        return exact[0]
    key = win_upper(display)
    for real, disp in table.items():
        if win_upper(disp) == key:
            return real
    return None
