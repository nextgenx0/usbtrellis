# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Property tests for the Windows-safe naming rule."""

import random

from usbtrellis import winnames

ALPHABET = list("abcABCxyz019 ._-~") + list('<>:"\\|?*') + ["\x01", "\x1f", "Ä", "ä", "ß", "日", "😀", "é", "é"]
RESERVED = ["CON", "con", "Nul", "COM1", "lpt9", "COM¹", "CONIN$", "PRN.txt", "aux .log"]


def random_names(rng, n):
    names = set()
    while len(names) < n:
        k = rng.randint(1, 12)
        name = "".join(rng.choice(ALPHABET) for _ in range(k))
        if rng.random() < 0.1:
            name = rng.choice(RESERVED)
        if rng.random() < 0.05:
            name = "L" * rng.randint(250, 300)
        if "/" in name or name in (".", ".."):
            continue
        names.add(name)
    return sorted(names)


def check(table):
    shown = list(table.values())
    assert all(winnames.is_valid(v) for v in shown), [v for v in shown if not winnames.is_valid(v)]
    assert len({winnames.win_upper(v) for v in shown}) == len(shown)


def test_examples():
    assert winnames.is_valid("hello.txt")
    for bad in ["a:b", "x.", "x ", "CON", "con.txt", "COM1.log", "a\x01", "", "LPT¹"]:
        assert not winnames.is_valid(bad), bad
    t = winnames.map_directory(["a:b.txt", "CON", "trail.", "Ä.txt", "ä.txt"])
    check(t)
    assert t["Ä.txt"] == "Ä.txt"  # smallest name of the collision group keeps its name
    assert t["ä.txt"] != "ä.txt" and t["ä.txt"].endswith(".txt")
    assert winnames.utf16_len(winnames.map_directory(["😀" * 200 + ":"])["😀" * 200 + ":"]) <= 255


def test_properties_random():
    rng = random.Random(42)
    for _ in range(300):
        names = random_names(rng, rng.randint(1, 40))
        table = winnames.map_directory(names)
        check(table)
        for real, disp in table.items():
            if winnames.is_valid(real) and sum(winnames.win_upper(n) == winnames.win_upper(real) for n in names) == 1:
                assert disp == real  # names that need no change pass through
        assert winnames.map_directory(list(reversed(names))) == table  # deterministic
        for real, disp in table.items():  # round trip through resolution
            assert winnames.resolve(names, disp) == real


def test_stable_under_unrelated_changes():
    rng = random.Random(3)
    for _ in range(200):
        names = random_names(rng, 30)
        table = winnames.map_directory(names)
        extra = [n for n in random_names(rng, 10) if n not in names]
        unrelated = [n for n in extra if all(winnames.win_upper(n) != winnames.win_upper(m) for m in names)]
        bigger = winnames.map_directory(names + unrelated)
        smaller_names = names[: len(names) // 2]
        smaller = winnames.map_directory(smaller_names + [n for n in names[len(names) // 2:]
                                                          if any(winnames.win_upper(n) == winnames.win_upper(m)
                                                                 for m in smaller_names)])
        for real in names:
            if real in bigger:
                assert bigger[real] == table[real]
            if real in smaller:
                assert smaller[real] == table[real]
