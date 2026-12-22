# foodcalc

Personal nutrition CLI over USDA FoodData Central (FDC). Two plain scripts with
PEP 723 inline metadata — both `python nutr.py` and `uv run nutr.py` work
(plain python needs the deps importable; uv handles them from metadata).
Python 3.11+, no packaging layer.

## Files

- `ingest.py` — downloads the FDC bundle, stream-extracts 3 CSVs, rebuilds
  `foodcalc.db` (SQLite). Idempotent: full rebuild every run.
- `nutr.py` — CLI: per-ingredient nutrient table + TOTAL row.
- `aliases.toml` — committed; flat TOML string -> fdc_id map written by nutr.py
  on picker picks.
- `foodcalc.db`, `FoodData_Central_csv_*.zip` — generated, gitignored.

## Commands

- `uv run ingest.py [--reuse] [--bundle-date YYYY-MM-DD]` — ~463 MB download +
  DB rebuild, takes minutes. Default re-downloads the bundle; `--reuse` uses
  the cached zip when present. Pinned bundle date: 2026-10-29.
- `uv run nutr.py "chicken breast 300" "rice, white 200" "olive oil 15" [--all]`
- `uv run nutr.py --file chili.txt` — one `name grams` line each, optional `g`
  suffix, `#` comments and blank lines ignored.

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
- omega-6 = 1269 (18:2 undiff) + 1316 (18:2 n-6 c,c) + 1408 (AA 20:4 n-6);
  1271 (20:4 undiff) as fallback only when 1408 is absent
- omega-3 = 1270 (18:3 undiff) + 1404 (ALA) + 1278 (EPA) + 1272 (DHA) + 1280 (DPA)
- mono/poly: discovered by exact name `Fatty acids, total monounsaturated` /
  `Fatty acids, total polyunsaturated` (ids 1292/1293 in bundle 2026-10-29)

## Behavior

- Values scale from per-100 g data by weight. Nulls print `-`, excluded from
  totals. Energy shown as kcal only; sodium in mg; everything else in g.
- Lookup: rapidfuzz ranked numbered picker over food descriptions; on score
  ties Foundation Foods rank above SR Legacy (newer data). Raw/cooked forms
  are separate foods — show both, user picks, no cooking-loss modeling.
- Raw FDC ids accepted in args and recipe files: `44213 300` or `fdc:44213 300`.
- Unknown recipe names prompt interactively, one at a time; EOF/q aborts.
- aliases.toml is written with f-strings (do NOT add tomli_w); reading uses
  stdlib tomllib.

## Conventions

- stdlib first; rapidfuzz is the ONLY third-party dependency, pinned in the
  PEP 723 block of nutr.py.
- Checks: `python3 -m py_compile ingest.py nutr.py` before committing.
- Git: commit in logical phases with descriptive messages; never push.
