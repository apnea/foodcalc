# foodcalc

Personal nutrition CLI over USDA FoodData Central (FDC). Two plain scripts with
PEP 723 inline metadata — both `python nutr.py` and `uv run nutr.py` work
(plain python needs the deps importable; uv handles them from metadata).
Python 3.11+, no packaging layer.

## Files

- `ingest.py` — downloads the FDC bundle, stream-extracts 3 CSVs, rebuilds
  `foodcalc.db` (SQLite), and ingests SR28 FOOD_DES refuse percentages.
  Idempotent: full rebuild every run.
- `nutr.py` — CLI: per-ingredient nutrient table + TOTAL row.
- `aliases.toml` — committed; flat TOML string -> fdc_id map written by nutr.py
  on picker picks.
- `refuse.toml` — committed; flat TOML string -> refuse % map (as-purchased
  scaling), seeded by hand + opt-in prompts at pick time, edited freely.
- `foodcalc.db`, `FoodData_Central_csv_*.zip`, `SR28_FOOD_DES.txt` — generated,
  gitignored.

## Commands

- `uv run ingest.py [--reuse] [--bundle-date YYYY-MM-DD] [--no-refuse]` —
  ~463 MB download + DB rebuild, takes minutes. Default re-downloads the
  bundle; `--reuse` uses the cached zip when present. Pinned bundle date:
  2026-10-29.
- `uv run nutr.py "chicken breast 300" "rice, white 200" "olive oil 15" [--all]`
- `uv run nutr.py --file chili.txt` — one `name grams` line each, optional `g`
  suffix, `#` comments and blank lines ignored.
- `recipes/` holds recipe files; `recipes/flagship-meal.txt` is the smoke test.

## Data

- Full bundle: `https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_csv_YYYY-MM-DD.zip`
  (release list: https://fdc.nal.usda.gov/download-datasets).
- Stream-extract with the zipfile module — never fully extract (3.3 GB unzipped).
- Keep `data_type` in {sr_legacy_food, foundation_food}; exclude
  Branded/FNDDS/Experimental. Expect ~8,291 foods (7,793 SR + 498 Foundation).
- License CC0 / public domain: cite bundle date + download date in the CLI
  footer (stamped into the DB `meta` table by ingest.py).
- Foundation-only gaps are expected (no raw onion, butter, salmon, shrimp,
  bell pepper, wheat bread, honey, broth) — SR Legacy covers them.

## Nutrient ids

Re-verify names at ingest against `nutrient.csv`; fail loudly on mismatch.
Ingest re-checks every id below (`REQUIRED_NUTRIENTS` in ingest.py).

- kcal 1008 · protein 1003 · fat 1004 · sat 1258 · oleic 1268 (18:1)
- carbs 1005 by difference (1050 by-summation exists for 47 foods only — ignore)
- starch 1009 · sugars 2000 · fiber 1079 · sodium 1093 (mg)
- kcal fallback: Foundation Foods (2026-10-29) use Atwater ids 2047 (general)
  and 2048 (specific) instead of 1008 — kcal = first present of (1008, 2047, 2048)
- sugars fallback: Foundation Foods use 1063 `Sugars, Total` — first present
  of (2000, 1063)
- omega-6 = 1269 (18:2 undiff) + 1316 (18:2 n-6 c,c) + 1408 (AA 20:4 n-6);
  1271 (20:4 undiff) as fallback only when 1408 is absent
- omega-3 = 1270 (18:3 undiff) + 1404 (ALA) + 1278 (EPA) + 1272 (DHA) + 1280 (DPA)
- mono/poly: discovered by exact name `Fatty acids, total monounsaturated` /
  `Fatty acids, total polyunsaturated` (ids 1292/1293 in bundle 2026-10-29)
- Bundle 2026-10-29 names: 2000 `Total Sugars`, 1268 `MUFA 18:1`,
  1269 `PUFA 18:2`, 1270 `PUFA 18:3`, 1271 `PUFA 20:4` (older bundles used
  `Sugars, total` / `18:x undifferentiated` style names)

## Behavior

- Values scale from per-100 g data by weight. Nulls print `-`, excluded from
  totals. Energy shown as kcal only; sodium in mg; everything else in g.
- Lookup: rapidfuzz ranked numbered picker (top 15) over food descriptions;
  `s` re-searches with a new query while the original name keeps becoming the
  alias. Picker score = mean per-token rapidfuzz ratio minus a brevity penalty
  (3/token). On score ties Foundation Foods rank above SR Legacy (newer data).
  Raw/cooked forms are separate foods — show both, user picks, no cooking-loss
  modeling. Search by part name ("chicken thigh", "broilers or fryers");
  descriptions never say "whole" — alias it once and reuse.
- As-purchased scaling: refuse.toml holds refuse % per typed name (the
  inedible share of purchased weight: bone, peel, ...). At pick time the SR28
  FOOD_DES value is offered once (DB `refuse` table, 1,871 rows) and stored
  only after Y — never auto-applied. Nutrients scale from edible grams; the
  `g` column shows edible; the footer lists conversions; `0` disables a name.
- Known SR28 refuse defects (recorded in refuse.toml): raw thigh has no
  value → 33 (from its roasted record); drumstick raw says 66 (doubled
  33+33) → corrected to 33.
- Raw FDC ids accepted in args and recipe files: `44213 300` or `fdc:44213 300`.
- Unknown recipe names prompt interactively, one at a time; EOF/q aborts.
- aliases.toml and refuse.toml are written with f-strings (do NOT add
  tomli_w); reading uses stdlib tomllib.

## Conventions

- stdlib first; rapidfuzz is the ONLY third-party dependency, pinned in the
  PEP 723 block of nutr.py.
- Checks: `python3 -m py_compile ingest.py nutr.py` before committing.
- Git: commit in logical phases with descriptive messages; never push.
