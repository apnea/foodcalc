#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "rapidfuzz==4.0.1",
# ]
# ///
"""nutr — personal nutrition calculator over USDA FoodData Central + CoFID.

Prints a per-ingredient nutrient table plus a TOTAL row, scaled from
per-100 g data by weight. As-purchased weights (bone-in, unpeeled) scale to
edible via refuse.toml percentages, offered from SR28 data at pick time.
Foods come from SR Legacy, Foundation Foods and the UK CoFID 2021 dataset
(source tags shown; CoFID "weighed with bone" rows are already per purchased
gram).

Usage:
  nutr.py "chicken breast 300" "rice, white 200" "olive oil 15"
  nutr.py --file chili.txt
  nutr.py --file chili.txt --repick            # re-pick every aliased name
  nutr.py --file chili.txt --repick "chicken wings"
  nutr.py --all "butter 10"

Ingredient specs are "name grams" (grams may be a float; recipe files allow a
trailing 'g' suffix) or a raw food id: "44213 300" / "fdc:44213 300".
Unknown names open a ranked fuzzy picker; picks persist in aliases.toml next
to this script. Data comes from foodcalc.db built by ingest.py (AGENTS.md).
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

from rapidfuzz import fuzz

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH = SCRIPT_DIR / "foodcalc.db"
ALIASES_PATH = SCRIPT_DIR / "aliases.toml"
REFUSE_PATH = SCRIPT_DIR / "refuse.toml"

# FDC nutrient ids — AGENTS.md has the full table; ingest.py re-verifies names.
# First-present-wins fallbacks follow the bundle: SR Legacy reports energy as
# 1008 and sugars as 2000; Foundation Foods (2026-10-29) use the Atwater
# energy ids 2047/2048 and sugars id 1063 instead.
KCAL_IDS = (1008, 2047, 2048)  # kcal (Atwater general, then specific factors)
PROTEIN = 1003
FAT = 1004
SAT = 1258
OLEIC = 1268  # 18:1 undifferentiated (omega-9)
CARBS = 1005  # by difference (1050 by-summation ignored per spec)
STARCH = 1009
SUGARS_IDS = (2000, 1063)  # SR "Total Sugars" / Foundation "Sugars, Total"
FIBER = 1079
SODIUM = 1093  # mg
OMEGA3_IDS = (1270, 1404, 1278, 1272, 1280)  # 18:3 undiff, ALA, EPA, DHA, DPA
OMEGA6_IDS = (1269, 1316)  # 18:2 undiff, 18:2 n-6 c,c
AA_PRIMARY = 1408  # 20:4 n-6 (arachidonic)
AA_FALLBACK = 1271  # 20:4 undifferentiated — used only when 1408 is absent
MUFA_NAME = "fatty acids, total monounsaturated"
PUFA_NAME = "fatty acids, total polyunsaturated"

COLUMNS = (
    "kcal", "protein", "fat", "sat", "mono", "poly",
    "omega-3", "omega-6", "oleic", "carbs", "starch", "sugars", "fiber", "sodium",
)


def die(msg: str) -> None:
    sys.exit(f"nutr: {msg}")


class Food(NamedTuple):
    fdc_id: int
    description: str
    data_type: str


def type_tag(data_type: str) -> str:
    if data_type == "cofid":
        return "cofid UK"
    return "foundation" if data_type == "foundation_food" else "sr legacy"


def open_db() -> sqlite3.Connection:
    if not DB_PATH.exists():
        die(f"{DB_PATH.name} not found — run ingest.py first")
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def load_foods(conn: sqlite3.Connection) -> list[Food]:
    return [
        Food(*row)
        for row in conn.execute(
            "SELECT fdc_id, description, data_type FROM foods ORDER BY description COLLATE NOCASE"
        )
    ]


def nutrients_for(conn: sqlite3.Connection, fdc_id: int) -> dict[int, float]:
    return {
        nutrient_id: amount
        for nutrient_id, amount in conn.execute(
            "SELECT nutrient_id, amount FROM food_nutrient WHERE fdc_id = ?", (fdc_id,)
        )
    }


def nutrient_meta(conn: sqlite3.Connection) -> dict[int, tuple[str, str, int | None]]:
    return {
        nid: (name, unit, rank)
        for nid, name, unit, rank in conn.execute("SELECT id, name, unit_name, rank FROM nutrient")
    }


def nutrient_id_by_name(conn: sqlite3.Connection, name: str, label: str) -> int:
    hits = [row[0] for row in conn.execute("SELECT id FROM nutrient WHERE lower(name) = ?", (name,))]
    if len(hits) != 1:
        die(f"expected exactly one nutrient named {name!r} ({label}), found {hits or 'none'} — re-run ingest.py")
    return hits[0]


def db_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {key: value for key, value in conn.execute("SELECT key, value FROM meta")}


def load_aliases() -> dict[str, int]:
    if not ALIASES_PATH.exists():
        return {}
    try:
        data = tomllib.loads(ALIASES_PATH.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        die(f"{ALIASES_PATH.name} is invalid TOML: {exc}")
    aliases: dict[str, int] = {}
    for key, value in data.items():
        if not isinstance(value, int):
            die(f"{ALIASES_PATH.name}: {key!r} must map to an int fdc_id")
        aliases[key] = value
    return aliases


def save_alias(name: str, fdc_id: int, aliases: dict[str, int]) -> None:
    if aliases.get(name) == fdc_id:
        return
    aliases[name] = fdc_id
    lines = ["# foodcalc aliases: typed name -> fdc_id (managed by nutr.py)", ""]
    for key, value in aliases.items():
        escaped = key.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'"{escaped}" = {value}')  # flat TOML string->int map
    ALIASES_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_refuse() -> dict[str, float]:
    if not REFUSE_PATH.exists():
        return {}
    try:
        data = tomllib.loads(REFUSE_PATH.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        die(f"{REFUSE_PATH.name} is invalid TOML: {exc}")
    refuse: dict[str, float] = {}
    for key, value in data.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 100:
            die(f"{REFUSE_PATH.name}: {key!r} must be a refuse percentage 0-100")
        refuse[key] = float(value)
    return refuse


def save_refuse(name: str, pct: float, refuse: dict[str, float]) -> None:
    if refuse.get(name) == pct:
        return
    refuse[name] = pct
    lines = [
        "# refuse: % of as-purchased weight that is inedible (bone, peel, ...).",
        "# Keyed by typed ingredient name; \"0\" disables scaling for that name.",
        "# Applies to SR Legacy foods only (CoFID weighed-with rows need none).",
        "# Values are offered once at pick time from SR28 FOOD_DES (via ingest.py);",
        "# edit freely. Known SR28 quirks: raw chicken thigh has no refuse value",
        "# (33% used here, taken from its roasted record); drumstick raw says 66%",
        "# (a doubled 33%+33% defect) — use 33.",
        "",
    ]
    for key, value in refuse.items():
        escaped = key.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'"{escaped}" = {value:g}')
    REFUSE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


_warned_no_refuse_table = False


def db_refuse(conn: sqlite3.Connection, fdc_id: int) -> tuple[int, str | None] | None:
    """SR28 refuse suggestion stored by ingest.py: (pct, ref_desc) or None."""
    global _warned_no_refuse_table
    try:
        row = conn.execute("SELECT pct, ref_desc FROM refuse WHERE fdc_id = ?", (fdc_id,)).fetchone()
    except sqlite3.OperationalError:
        if not _warned_no_refuse_table:
            print("note: DB has no refuse table — re-run ingest.py for as-purchased scaling", file=sys.stderr)
            _warned_no_refuse_table = True
        return None
    return None if row is None or row[0] <= 0 else (row[0], row[1])


TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def _match_score(query_tokens: list[str], desc_tokens: list[str]) -> float:
    # Mean best-match rapidfuzz ratio per query token, minus a brevity
    # penalty: descriptions that merely *contain* the query words must rank
    # below ones that are mostly the query ("olive oil" -> "Oil, olive,
    # extra virgin", not "Anchovies, canned in olive oil, ...").
    best = sum(max(fuzz.ratio(qt, dt) for dt in desc_tokens) for qt in query_tokens)
    return best / len(query_tokens) - 3.0 * (len(desc_tokens) - len(query_tokens))


# SR Legacy brand/restaurant/commodity snapshots — down-ranked so they never
# crowd the suggestions. Entries whose penalized score drops to 0 are excluded
# entirely (still reachable by fdc id).
BRAND_PREFIXES = (
    "KFC", "BURGER KING", "MCDONALD", "PIZZA HUT", "POPEYES", "WENDY",
    "TACO BELL", "SUBWAY", "ARBYS", "ARBY'S", "SONIC", "CHICK-FIL-A",
    "LONG JOHN SILVER", "PANDA EXPRESS", "SCHOOL LUNCH", "USDA COMMODITY",
    "BABYFOOD", "OSCAR MAYER", "HEINZ",
)
BRAND_PENALTY = 12.0


def _rank(name: str, foods: list[Food]) -> list[tuple[float, Food]]:
    query_tokens = _tokens(name)
    if not query_tokens:
        return []
    scored = []
    for food in foods:
        desc_tokens = _tokens(food.description)
        if not desc_tokens:
            continue
        score = _match_score(query_tokens, desc_tokens) + _brand_penalty(food.description)
        if score > 0:
            scored.append((score, food))
    scored.sort(
        key=lambda item: (
            -item[0],
            item[1].data_type != "foundation_food",  # ties: foundation first
            len(item[1].description),
            item[1].description.lower(),
        )
    )
    return scored[:15]


def _brand_penalty(description: str) -> float:
    return -BRAND_PENALTY if description.upper().startswith(BRAND_PREFIXES) else 0.0


def pick_food(name: str, foods: list[Food]) -> Food:
    if not _tokens(name):
        die(f"no searchable tokens in {name!r}")
    query = name
    ranked = _rank(query, foods)
    if not ranked:
        die(f"no matches for {name!r}")
    while True:
        searching = f' — searching "{query}"' if query != name else ""
        print(f'\nNo alias for "{name}"{searching} — top matches:')
        for i, (score, food) in enumerate(ranked, 1):
            print(f"  {i:2}. [{food.fdc_id}] {food.description}  ({type_tag(food.data_type)}, {score:.1f})")
        try:
            choice = input(f"Pick 1-{len(ranked)}, s to search again, q to quit: ").strip().lower()
        except EOFError:
            die(f"no selection for {name!r}")
        if choice == "q":
            die(f"no selection for {name!r}")
        if choice == "s":
            try:
                new_query = input("Search: ").strip()
            except EOFError:
                die(f"no selection for {name!r}")
            if new_query:
                query = new_query
                ranked = _rank(query, foods)
                if not ranked:
                    die(f"no matches for {query!r}")
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(ranked):
            return ranked[int(choice) - 1][1]
        print("  invalid choice")


def parse_ingredient(text: str, source: str) -> tuple[str, float]:
    head, _, grams_part = text.strip().rpartition(" ")
    if not head or not grams_part:
        die(f"{source}: expected 'name grams', got {text.strip()!r}")
    grams_text = grams_part[:-1] if grams_part[-1] in "gG" else grams_part
    try:
        grams = float(grams_text)
    except ValueError:
        die(f"{source}: expected 'name grams', got {text.strip()!r}")
    if grams <= 0:
        die(f"{source}: grams must be > 0")
    return head.strip(), grams


def parse_spec(spec: str) -> int | None:
    if spec.startswith("fdc:"):
        return int(spec[4:]) if spec[4:].isdigit() else None
    return int(spec) if spec.isdigit() else None


def scaled_row(vals: dict[int, float], grams: float, mono_id: int, poly_id: int) -> dict[str, float | None]:
    def get(ids: int | tuple[int, ...]) -> float | None:
        for nid in (ids,) if isinstance(ids, int) else ids:
            if nid in vals:
                return vals[nid] * grams / 100
        return None

    def summed(ids: tuple[int, ...]) -> float | None:
        present = [vals[i] for i in ids if i in vals]
        return None if not present else sum(present) * grams / 100

    # omega-6: AA as 1408, falling back to 1271 only when 1408 is absent
    aa = vals[AA_PRIMARY] if AA_PRIMARY in vals else vals.get(AA_FALLBACK)
    omega6 = [vals[i] for i in OMEGA6_IDS if i in vals]
    if aa is not None:
        omega6.append(aa)

    carbs = get(CARBS)
    return {
        "kcal": get(KCAL_IDS),
        "protein": get(PROTEIN),
        "fat": get(FAT),
        "sat": get(SAT),
        "mono": get(mono_id),
        "poly": get(poly_id),
        "omega-3": summed(OMEGA3_IDS),
        "omega-6": None if not omega6 else sum(omega6) * grams / 100,
        "oleic": get(OLEIC),
        # by-difference carbs can come out negative for some Foundation rows
        # (water+protein+fat exceed 100) — physically meaningless, clamp to 0
        "carbs": None if carbs is None else max(carbs, 0.0),
        "starch": get(STARCH),
        "sugars": get(SUGARS_IDS),
        "fiber": get(FIBER),
        "sodium": get(SODIUM),
    }


def fmt(v: float | None) -> str:
    if v is None:
        return "-"
    a = abs(v)
    if a >= 100:
        return f"{v:.0f}"
    if a >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}"


def render_table(rows: list[tuple[str, float, dict[str, float | None]]]) -> None:
    heads = ("food", "g", *COLUMNS)
    cells = []
    for label, grams, vals in rows:
        name = label if len(label) <= 40 else label[:37] + "..."
        cells.append([name, f"{grams:g}", *(fmt(vals[c]) for c in COLUMNS)])
    total_grams = sum(grams for _, grams, _ in rows)
    totals = {
        col: (lambda present: sum(present) if present else None)(
            [vals[col] for _, _, vals in rows if vals[col] is not None]
        )
        for col in COLUMNS
    }
    cells.append(["TOTAL", f"{total_grams:g}", *(fmt(totals[c]) for c in COLUMNS)])

    widths = [max(len(heads[i]), *(len(cell[i]) for cell in cells)) for i in range(len(heads))]
    print("  ".join(h.ljust(w) if i == 0 else h.rjust(w) for i, (h, w) in enumerate(zip(heads, widths))))
    print("  ".join("-" * w for w in widths))
    for cell in cells:
        print("  ".join(c.ljust(widths[0]) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(cell, widths))))


def render_all(conn: sqlite3.Connection, sections: list[tuple[Food, float, float, float]]) -> None:
    """sections: (food, edible grams, as-purchased grams, refuse pct)."""
    meta = nutrient_meta(conn)
    for food, grams, ap_grams, pct in sections:
        weight = f"{grams:g} g"
        if pct:
            weight = f"{ap_grams:g} g as purchased − {pct:g}% → {grams:g} g edible"
        print(f"\n== {food.description}  ({type_tag(food.data_type)}, fdc:{food.fdc_id}, {weight}) ==")
        vals = nutrients_for(conn, food.fdc_id)
        if not vals:
            print("  (no nutrient rows)")
            continue
        print(f"  {'nutrient':<52}{'unit':<8}{'per 100 g':>10}{'total':>10}")
        items = []
        for nid, amount in vals.items():
            name, unit, rank = meta.get(nid, (str(nid), "?", None))
            items.append((name, unit, rank, amount, amount * grams / 100))
        items.sort(key=lambda item: (item[2] is None, item[2] or 0, item[0].lower()))
        for name, unit, _rank, per100, total in items:
            label = name if len(name) <= 52 else name[:49] + "..."
            print(f"  {label:<52}{unit:<8}{fmt(per100):>10}{fmt(total):>10}")


def print_footer(meta: dict[str, str],
                 conversions: list[tuple[str, float, float, str | None, float]],
                 resolved_lines: list[tuple[str, Food]],
                 has_cofid: bool) -> None:
    print()
    print("kcal = energy; sodium in mg; all other nutrients in g.")
    for label, ap_grams, pct, ref_desc, edible in conversions:
        desc = f" ({ref_desc})" if ref_desc else ""
        print(f"{label}: {ap_grams:g} g as purchased − {pct:g}%{desc} → {edible:g} g edible.")
    for label, food in resolved_lines:
        print(f"{label}: [{food.fdc_id}] {food.description}")
    if has_cofid:
        print("UK data: McCance and Widdowson's Composition of Foods Integrated Dataset 2021 "
              "(Open Government Licence v3.0).")
    if meta:
        print(
            f"Source: USDA FoodData Central (SR Legacy + Foundation Foods), "
            f"bundle {meta.get('bundle_date', '?')} (downloaded {meta.get('download_date', '?')}). "
            "Data: public domain (CC0)."
        )


def main() -> None:
    ap = argparse.ArgumentParser(
        prog="nutr",
        description="Per-ingredient nutrition table from USDA FoodData Central (SR Legacy + Foundation Foods).",
        epilog=(
            'examples:\n'
            '  nutr.py "chicken breast 300" "rice, white 200" "olive oil 15"\n'
            "  nutr.py --file chili.txt\n"
            '  nutr.py --all "butter 10"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("ingredients", nargs="*", metavar='"name grams"',
                    help='e.g. "chicken breast 300"; raw ids "44213 300" / "fdc:44213 300"')
    ap.add_argument("-f", "--file", metavar="PATH",
                    help="recipe file: one 'name grams' per line (optional g suffix); # comments and blank lines ignored")
    ap.add_argument("-a", "--all", action="store_true",
                    help="dump every nutrient each selected food has")
    ap.add_argument("--repick", action="append", nargs="?", const="*", default=None, metavar="NAME",
                    help="re-open the picker for an aliased name (repeatable; bare --repick re-picks every aliased name in this run)")
    args = ap.parse_args()

    specs: list[tuple[str, str]] = []
    if args.file:
        try:
            text = Path(args.file).read_text(encoding="utf-8-sig")
        except OSError as exc:
            die(f"cannot read {args.file}: {exc}")
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            specs.append((line, f"{args.file}:{lineno}"))
    for raw in args.ingredients:
        specs.append((raw, "arg"))
    if not specs:
        ap.error('give ingredients like "chicken breast 300" or --file recipe.txt')

    conn = open_db()
    foods = load_foods(conn)
    foods_by_id = {food.fdc_id: food for food in foods}
    aliases = load_aliases()
    refuse = load_refuse()
    mono_id = nutrient_id_by_name(conn, MUFA_NAME, "mono")
    poly_id = nutrient_id_by_name(conn, PUFA_NAME, "poly")

    resolved: list[tuple[Food, float, str, bool]] = []
    repick = args.repick or []
    repick_all = "*" in repick
    repick_names = {name for name in repick if name != "*"}
    used_names: set[str] = set()
    for text, source in specs:
        name, grams = parse_ingredient(text, source)
        fdc_id = parse_spec(name)
        food = None
        if fdc_id is not None:
            food = foods_by_id.get(fdc_id)
            if food is None:
                die(f"{source}: no food with fdc_id {fdc_id}")
        else:
            used_names.add(name)
            if name in aliases and not (repick_all or name in repick_names):
                alias_id = aliases[name]
                food = foods_by_id.get(alias_id)
                if food is None:
                    print(f"note: alias {name!r} points to fdc {alias_id}, not in the DB; picking again",
                          file=sys.stderr)
            if food is None:
                food = pick_food(name, foods)
                save_alias(name, food.fdc_id, aliases)
                suggestion = db_refuse(conn, food.fdc_id)
                if suggestion is not None and name not in refuse:
                    pct, ref_desc = suggestion
                    offered = f" ({ref_desc})" if ref_desc else ""
                    try:
                        answer = input(
                            f"SR28 refuse for {food.description}: {pct:g}%{offered}"
                            f' — scale "{name}" by this? [Y/n] '
                        ).strip().lower()
                    except EOFError:
                        answer = "n"
                    if answer in ("", "y", "yes"):
                        save_refuse(name, float(pct), refuse)
        label = food.description if fdc_id is not None else name
        resolved.append((food, grams, label, fdc_id is None))
    for name in sorted(repick_names - used_names):
        print(f"note: --repick {name!r} is not among this run's ingredients", file=sys.stderr)

    if args.all:
        sections = []
        for food, grams, label, from_name in resolved:
            pct = refuse_pct(food, label, from_name, refuse)
            sections.append((food, grams * (1 - pct / 100), grams, pct))
        render_all(conn, sections)
        print_footer(db_meta(conn), [], [], has_cofid(resolved))
        return

    rows = []
    conversions = []
    for food, grams, label, from_name in resolved:
        pct = refuse_pct(food, label, from_name, refuse)
        edible = grams * (1 - pct / 100)
        vals = nutrients_for(conn, food.fdc_id)
        rows.append((label, edible, scaled_row(vals, edible, mono_id, poly_id)))
        if pct:
            ref = db_refuse(conn, food.fdc_id)
            conversions.append((label, grams, pct, ref[1] if ref else None, edible))
    render_table(rows)
    print_footer(db_meta(conn), conversions, resolutions(resolved), has_cofid(resolved))


def refuse_pct(food: Food, label: str, from_name: bool, refuse: dict[str, float]) -> float:
    # SR Legacy rows only: CoFID "weighed with bone/skin" rows are already
    # per as-purchased gram, and Foundation rows have no refuse data.
    if not from_name or food.data_type != "sr_legacy_food":
        return 0.0
    return refuse.get(label, 0.0)


def resolutions(resolved: list[tuple[Food, float, str, bool]]) -> list[tuple[str, Food]]:
    return [(label, food) for food, _grams, label, _from_name in resolved if label != food.description]


def has_cofid(resolved: list[tuple[Food, float, str, bool]]) -> bool:
    return any(food.data_type == "cofid" for food, _grams, _label, _from_name in resolved)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
