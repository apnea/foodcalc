# foodcalc — agent conventions

User-facing docs (usage, data provenance, licenses, architecture diagrams) live
in **README.md**. This file is the repo contract for agents changing the code.
Two plain scripts, PEP 723 inline metadata, Python 3.11+, no packaging layer.

## Files

- `ingest.py` — downloads pinned sources, rebuilds `foodcalc.db` from scratch
  every run (idempotent, full rebuild), stamps `meta`.
- `nutr.py` — the CLI.
- `check.py` — repo guardrail: compile, nutr.py invariants, docs-referenced
  recipe paths. Run via `uv run check.py`; wired as the pre-commit hook.
- `hooks/pre-commit` — committed hook; wire with `git config core.hooksPath hooks`.
- `aliases.toml`, `refuse.toml` — committed user-state, written by nutr.py.
- `recipes/` — user recipe files.
- `foodcalc.db`, `FoodData_Central_csv_*.zip`, `SR28_FOOD_DES.txt`,
  `cofid2021.xlsx` — generated, gitignored.

## Commands

- `uv run ingest.py [--reuse] [--bundle-date YYYY-MM-DD] [--no-refuse] [--no-cofid]`
- `uv run nutr.py "name grams" ... [--file PATH] [--all] [--repick NAME]...`
- Both `python nutr.py` and `uv run nutr.py` must work.

## Data contract (invariants)

- Ingest always rebuilds the whole DB into a temp file and `os.replace`s it.
  Never mutate the existing DB in place.
- FDC: keep `data_type` in {sr_legacy_food, foundation_food}; expect ~8,291
  foods. Stream the zip with zipfile — never fully extract (3.3 GB unzipped).
  Bundle date pinned in `DEFAULT_BUNDLE_DATE` (2026-10-29).
- CoFID: rows stored as `data_type 'cofid'`, ids 90,000,000+ (deterministic:
  sorted by CoFID code), original code in `foods.src_code`. `weighed with
  bone/skin/shells` rows are per as-purchased gram — refuse scaling must never
  apply to them. Carbohydrate is monosaccharide-equivalent. `Tr` -> 0,
  `N`/blank -> absent.
- SR28 FOOD_DES refuse: suggestion rows only (`refuse` table, matched by
  normalized description). nutr.py applies refuse exclusively from
  `refuse.toml`, per typed name, SR Legacy rows only, after an opt-in prompt.
  Never auto-apply.
- Footer must cite: bundle date + download date (CC0), OGL v3.0 when CoFID
  rows are used, one resolution line per ingredient, refuse conversions.
- Nutrient-id and refuse-defect details: see the ingest.py
  `REQUIRED_NUTRIENTS` mapping and refuse.toml header — both re-verified or
  self-documenting by design. When FDC/CoFID change names, update those and
  fail loudly rather than guessing.

## Nutrient ids

Re-verify names at ingest against `nutrient.csv`; abort the ingest on mismatch
(`REQUIRED_NUTRIENTS` in ingest.py uses must-contain + must-not-contain
patterns). Current contract (bundle 2026-10-29):

- kcal 1008 · protein 1003 · fat 1004 · sat 1258 · oleic 1268 (18:1)
- carbs 1005 by difference (1050 by-summation ignored) · starch 1009 ·
  sugars 2000 · fiber 1079 · sodium 1093 (mg)
- kcal fallback: Foundation Foods use Atwater ids — first present of
  (1008, 2047, 2048)
- sugars fallback: first present of (2000, 1063)
- omega-6 = 1269 + 1316 + 1408; 1271 only when 1408 absent
- omega-3 = 1270 + 1404 + 1278 + 1272 + 1280
- mono/poly: discovered by exact name (1292/1293)
- 2026-10-29 renames: 2000 `Total Sugars`, 1268 `MUFA 18:1`, 1269 `PUFA 18:2`,
  1270 `PUFA 18:3`, 1271 `PUFA 20:4` (older bundles used `Sugars, total` /
  `18:x undifferentiated`)

## Behavior invariants

- Nulls print `-`, excluded from totals. Energy kcal only; sodium mg; other
  nutrients g. By-difference carbs clamp at 0 (Foundation rows can be
  negative). No cooking-loss modeling: raw/cooked are separate foods.
- aliases.toml (string -> fdc_id) and refuse.toml (string -> refuse %):
  flat TOML, written with f-strings, read with tomllib. Do NOT add tomli_w.
- Picker: top 15; score = mean per-token rapidfuzz ratio minus 3/token brevity
  penalty; Foundation first on score ties; brand prefixes −12. `s` re-searches
  while the typed name keeps becoming the alias.
- SR28 refuse defects recorded in refuse.toml header: raw thigh blank -> 33
  (from its roasted record); drumstick 66 = doubled 33+33 -> 33.

## Conventions

- stdlib first. Pinned PEP 723 deps: rapidfuzz (nutr.py — its only dep),
  openpyxl (ingest.py, for CoFID xlsx), rapidfuzz (check.py).
- Checks: `uv run check.py` before committing — compile, nutr.py invariants
  (fallbacks, omega sums, carbs clamp, SR-only refuse gate, TOML round-trips,
  picker tie-break/brand penalty), docs-referenced recipe paths, py_compile.
  The pre-commit hook (`hooks/pre-commit`, wired via
  `git config core.hooksPath hooks`) runs the same thing automatically.
- Command examples in README/docstrings must have been executed against real
  data before committing.
- Git: commit in logical phases with descriptive messages; never push.
