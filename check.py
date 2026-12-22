#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "rapidfuzz==4.0.1",
# ]
# ///
"""Repo checks — compile scripts, verify nutr.py invariants, lint doc paths.

Run via `uv run check.py` (the pre-commit hook in hooks/ does exactly that).
Every check prints `ok`/`FAIL`; exit status is non-zero if anything failed.
"""

from __future__ import annotations

import py_compile
import re
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import nutr  # noqa: E402  (needs rapidfuzz — provided by this script's PEP 723 block)
from nutr import Food  # noqa: E402

FAILURES: list[str] = []

MONO, POLY = 1292, 1293


def check(name: str, fn) -> None:
    try:
        fn()
        print(f"ok   {name}")
    except AssertionError as exc:
        FAILURES.append(name)
        print(f"FAIL {name}: {exc}")
    except Exception as exc:
        FAILURES.append(name)
        print(f"FAIL {name}: unexpected {type(exc).__name__}: {exc}")


def expect(exc_type, fn, needle: str = "") -> None:
    try:
        fn()
    except exc_type as exc:
        if needle and needle not in str(exc):
            raise AssertionError(f"expected {needle!r} in error {exc!r}")
        return
    raise AssertionError(f"expected {exc_type.__name__}, but nothing was raised")


def compile_scripts() -> None:
    py_compile.compile(str(SCRIPT_DIR / "ingest.py"), doraise=True)
    py_compile.compile(str(SCRIPT_DIR / "nutr.py"), doraise=True)
    py_compile.compile(str(SCRIPT_DIR / "check.py"), doraise=True)


def parse_forms() -> None:
    assert nutr.parse_ingredient("chicken breast 300", "t") == ("chicken breast", 300.0)
    assert nutr.parse_ingredient("olive oil 15g", "t") == ("olive oil", 15.0)
    assert nutr.parse_ingredient("rice, white 120.5", "t") == ("rice, white", 120.5)
    expect(SystemExit, lambda: nutr.parse_ingredient("chicken breast", "t"), "expected 'name grams'")
    expect(SystemExit, lambda: nutr.parse_ingredient("chicken breast abc", "t"), "expected 'name grams'")
    expect(SystemExit, lambda: nutr.parse_ingredient("chicken breast 0", "t"), "grams must be > 0")
    assert nutr.parse_spec("44213") == 44213
    assert nutr.parse_spec("fdc:44213") == 44213
    assert nutr.parse_spec("chicken") is None


def fallbacks() -> None:
    # kcal: 1008 -> 2047 -> 2048; sugars: 2000 -> 1063
    row = nutr.scaled_row({2047: 150.0, 1063: 5.0}, 200, MONO, POLY)
    assert row["kcal"] == 300.0, row["kcal"]
    assert row["sugars"] == 10.0, row["sugars"]
    assert row["protein"] is None
    # 1008 wins when present
    row = nutr.scaled_row({1008: 100.0, 2047: 150.0, 2000: 4.0}, 100, MONO, POLY)
    assert row["kcal"] == 100.0 and row["sugars"] == 4.0


def omega_sums() -> None:
    # omega-6: AA as 1408; 1271 counts only when 1408 is absent
    row = nutr.scaled_row({1269: 10.0, 1316: 2.0, 1271: 0.5}, 100, MONO, POLY)
    assert row["omega-6"] == 12.5, row["omega-6"]
    row = nutr.scaled_row({1269: 10.0, 1316: 2.0, 1408: 0.5, 1271: 9.9}, 100, MONO, POLY)
    assert row["omega-6"] == 12.5, row["omega-6"]
    # omega-3: 18:3 undiff + ALA + EPA + DHA + DPA
    row = nutr.scaled_row({1270: 1.0, 1404: 0.5, 1278: 2.0, 1272: 3.0, 1280: 0.5}, 100, MONO, POLY)
    assert row["omega-3"] == 7.0, row["omega-3"]
    assert row["omega-6"] is None


def carbs_clamp() -> None:
    # Foundation by-difference carbs can be negative; physically meaningless.
    row = nutr.scaled_row({1005: -0.45875}, 500, MONO, POLY)
    assert row["carbs"] == 0.0, row["carbs"]


def refuse_gate() -> None:
    sr = Food(172385, "Chicken, broilers or fryers, thigh, meat and skin, raw", "sr_legacy_food")
    foundation = Food(2646170, "Chicken, breast, boneless, skinless, raw", "foundation_food")
    cofid = Food(90001297, "Coconut milk, retail", "cofid")
    refuse = {"thigh": 33.0}
    assert nutr.refuse_pct(sr, "thigh", True, refuse) == 33.0
    assert nutr.refuse_pct(sr, "unknown name", True, refuse) == 0.0
    assert nutr.refuse_pct(foundation, "thigh", True, refuse) == 0.0
    assert nutr.refuse_pct(cofid, "thigh", True, refuse) == 0.0
    assert nutr.refuse_pct(sr, "thigh", False, refuse) == 0.0  # raw-id spec


def toml_roundtrip(tmp: Path) -> None:
    nutr.ALIASES_PATH = tmp / "aliases.toml"
    aliases: dict[str, int] = {}
    nutr.save_alias('weird "name" \\ backslash', 123, aliases)
    nutr.save_alias("chicken breast", 2646170, aliases)
    assert nutr.load_aliases() == {'weird "name" \\ backslash': 123, "chicken breast": 2646170}

    nutr.REFUSE_PATH = tmp / "refuse.toml"
    refuse: dict[str, float] = {}
    nutr.save_refuse("chicken thigh, bone-in", 33.0, refuse)
    assert nutr.load_refuse() == {"chicken thigh, bone-in": 33.0}


def fmt() -> None:
    assert nutr.fmt(None) == "-"
    assert nutr.fmt(1024.4) == "1024"
    assert nutr.fmt(12.34) == "12.3"
    assert nutr.fmt(0.457) == "0.46"


def picker_ranking() -> None:
    foods = [
        Food(2, "Chicken, thigh, raw", "sr_legacy_food"),
        Food(1, "Chicken, thigh, raw", "foundation_food"),  # exact tie with 2
        Food(3, "BURGER KING, chicken thing", "sr_legacy_food"),
        Food(4, "Chicken thigh fillet", "sr_legacy_food"),
    ]
    ranked = nutr._rank("chicken thigh", foods)
    ids = [food.fdc_id for _score, food in ranked]
    assert ids[:2] == [1, 2], f"foundation must outrank SR on ties, got {ids}"  # tie-break
    assert ids[-1] == 3, f"branded entry must rank last, got {ids}"
    assert nutr._brand_penalty("BURGER KING, chicken thing") == -nutr.BRAND_PENALTY
    assert nutr._brand_penalty("Chicken, thigh, raw") == 0.0


def recipe_paths() -> None:
    pattern = re.compile(r"recipes/[\w.-]+")
    missing = []
    for doc in ("README.md", "AGENTS.md"):
        text = (SCRIPT_DIR / doc).read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            path = SCRIPT_DIR / match.group(0)
            if not path.exists():
                missing.append(f"{doc}: {match.group(0)}")
    assert not missing, f"docs reference missing files: {missing}"


def main() -> None:
    check("compile", compile_scripts)
    check("parse forms", parse_forms)
    check("kcal/sugars fallbacks", fallbacks)
    check("omega sums + AA fallback", omega_sums)
    check("negative carbs clamp", carbs_clamp)
    check("refuse gate (SR Legacy only)", refuse_gate)
    with tempfile.TemporaryDirectory() as tmp:
        check("alias/refuse TOML round-trip", lambda: toml_roundtrip(Path(tmp)))
    check("value formatting", fmt)
    check("picker ranking (ties, brands)", picker_ranking)
    check("docs recipe paths exist", recipe_paths)
    if FAILURES:
        sys.exit(f"check.py: {len(FAILURES)} failing check(s): {', '.join(FAILURES)}")
    print("all checks passed")


if __name__ == "__main__":
    main()
