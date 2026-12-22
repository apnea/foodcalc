# foodcalc

A personal, offline nutrition calculator. You type ingredients the way you buy
them ("chicken thigh, bone-in 600", "coconut milk 400"), it prints a
per-ingredient nutrient table plus a TOTAL row, converting as-purchased
weights to edible portions where the data allows.

Two plain Python scripts, no packaging. Python 3.11+. Runs with
`uv run nutr.py ...` (deps come from PEP 723 metadata) or plain
`python nutr.py ...` if the deps are importable.

## Setup

```sh
uv run ingest.py          # first run: downloads ~463 MB + builds foodcalc.db
uv run ingest.py --reuse  # later: rebuild from cached downloads
uv run nutr.py "chicken breast 300" "rice, white 200" "olive oil 15"
```

## Usage

```sh
uv run nutr.py "chicken thigh, bone-in 600"          # grams as bought
uv run nutr.py --file recipes/pork-neck-coconut-milk.txt
uv run nutr.py --file recipes/chicken-stock.txt --repick   # re-pick all aliases
uv run nutr.py --repick "coconut milk" "coconut milk 400"  # re-pick one alias
uv run nutr.py --all "walnuts 30"                    # every nutrient, per food
```

- Ingredient spec: `name grams` (floats fine; recipe files allow `300g`) or a
  raw food id: `44213 300` / `fdc:44213 300`.
- Recipe files (`recipes/*.txt`): one `name grams` line each, `#` comments and
  blank lines ignored.
- Picker: top 15 matches with source tags (`cofid UK`, `sr legacy`,
  `foundation`). `1-15` pick, `s` re-search with better words, `q` quit. Every
  pick is saved to `aliases.toml`, so the recipe uses your choice from then on.
- The footer prints one resolution line per ingredient
  (`chicken wings: [2727568] Chicken, wing, meat and skin, raw`). If it is the
  wrong food, fix it with `--repick` — never edit the alias by hand unless you
  want to.

## From "stuff I can buy" to nutrients

Composition data is per 100 g of **edible portion**. What you weigh is usually
**as purchased** (bones, peel, shells). foodcalc bridges the two:

- `refuse.toml` holds a refuse % per typed ingredient name (the inedible share
  of purchased weight). Nutrients scale from
  `edible g = purchased g × (1 − refuse%)`; the footer lists each conversion.
  `0` disables scaling for a name.
- When you first pick a food that has an SR28 refuse value, you are offered it
  once (`Y` saves it to refuse.toml). Never applied automatically.
- CoFID's `weighed with bone/skin/shells` rows are already per purchased gram —
  they skip refuse scaling entirely.
- No cooking-loss modeling: raw and cooked are separate foods. Weigh what
  matches the entry you pick.

Example: `chicken thigh, bone-in 600` with refuse 33% scales to 402 g edible
and prints `600 g as purchased − 33% → 402 g edible` in the footer.

## Where the data comes from

| Source | Rows | License | Role |
|---|---|---|---|
| USDA FDC — SR Legacy | 7,793 | CC0 | generic US foods, deepest fatty-acid detail (frozen Apr 2018) |
| USDA FDC — Foundation Foods | 498 | CC0 | current US data; Foundation gaps are normal |
| USDA SR28 FOOD_DES | 1,944 refuse values | public domain | bone/peel percentages (dropped from FDC's CSV export) |
| UK CoFID 2021 (McCance & Widdowson) | 2,886 | OGL v3.0 | cooking-oriented cut names, individual fatty acids, `weighed with …` rows |

- Only FDC's SR Legacy + Foundation Foods are used — no Branded, FNDDS or
  Experimental rows. Brand/restaurant entries that exist in SR Legacy
  (Burger King, KFC, Oscar Mayer, …) are down-ranked in the picker; they are
  frozen snapshots anyway.
- Both sources are re-verified at ingest: nutrient ids are checked against
  `nutrient.csv` names, refuse match coverage and CoFID row counts fail loudly
  if implausible. CoFID rows carry source tag `cofid`, ids 90,000,000+, and
  the original CoFID code in `foods.src_code`.
- Conventions worth knowing: CoFID carbohydrate is monosaccharide-equivalent
  (~5% above by-weight); some CoFID rows lack fatty-acid chains (columns show
  `-`); FDC by-difference carbs can be negative for a few Foundation rows —
  clamped to 0.

## Nutrients in the table

kcal · protein · fat · sat · mono · poly · omega-3 · omega-6 · oleic · carbs ·
starch · sugars · fiber · sodium (mg). Everything per ingredient plus TOTAL.
Nulls print `-` and are excluded from totals; energy is kcal only.

- omega-3 = 18:3 (undiff) + ALA + EPA + DPA + DHA
- omega-6 = 18:2 (undiff) + 18:2 n-6 c,c + arachidonic acid (with an
  undifferentiated-AA fallback)
- mono/poly = totals; oleic = 18:1 specifically
- `--all` dumps every nutrient a food has, in display order

## Architecture

```mermaid
flowchart LR
    subgraph net["pinned downloads (cached, gitignored)"]
        FDC["FDC bundle zip · 463 MB<br/>fdc.nal.usda.gov"]
        SR28["SR28 FOOD_DES · 1.3 MB<br/>ars.usda.gov"]
        COFID["CoFID 2021 xlsx · 4.4 MB<br/>gov.uk"]
    end
    subgraph pipes["ingest.py (full rebuild every run)"]
        EXT["stream-extract 3 CSVs<br/>SR Legacy + Foundation only"]
        REF["match refuse by<br/>normalized description"]
        MAP["CoFID parser (openpyxl)<br/>columns to nutrient ids"]
        DB[("foodcalc.db (SQLite)<br/>foods · nutrient · food_nutrient<br/>refuse · meta")]
    end
    FDC --> EXT --> DB
    SR28 --> REF --> DB
    COFID --> MAP --> DB
```

```mermaid
flowchart TD
    IN["ingredient specs<br/>args or --file recipe"] --> RES{"alias in<br/>aliases.toml?"}
    RES -->|"yes"| FOOD["food row (tagged by source)"]
    RES -->|"no"| PICK["picker: top 15<br/>1-15 pick · s re-search · q quit"]
    PICK -->|"saves"| ALI[(aliases.toml)]
    ALI --> FOOD
    PICK --> OFFER["SR28 refuse offered once<br/>(SR Legacy rows only)"]
    OFFER -->|"Y"| RT[(refuse.toml)]
    FOOD --> SCALE["edible g = purchased g x (1 - refuse%)<br/>CoFID weighed-with rows: no scaling"]
    RT --> SCALE
    SCALE --> LOAD["nutrients per 100 g<br/>from foodcalc.db"] --> CALC["scale by grams, sum TOTAL<br/>nulls skipped · carbs clamped >= 0"]
    CALC --> OUT["table + TOTAL<br/>footer: conversions · resolved foods · OGL/CC0"]
    OUT -.->|"wrong pick? fix it"| REPICK["--repick NAME"] --> PICK
```

Database tables:

| table | columns |
|---|---|
| `foods` | fdc_id (PK; CoFID uses synthetic 90,000,000+), data_type, description, src_code |
| `nutrient` | id, name, unit_name, nutrient_nbr, rank |
| `food_nutrient` | fdc_id, nutrient_id, amount (per 100 g; sodium in mg, energy in kcal) |
| `refuse` | fdc_id, pct, ref_desc — suggestions only, applied opt-in per name |
| `meta` | bundle_date, download_date |

## Repo layout

```
ingest.py      download + rebuild foodcalc.db
nutr.py        the CLI
check.py       repo checks (also runs as the pre-commit hook)
hooks/         committed git hooks (git config core.hooksPath hooks)
aliases.toml   typed name -> food id (committed)
refuse.toml    typed name -> refuse % (committed)
recipes/       your recipe files
foodcalc.db, FoodData_Central_csv_*.zip, SR28_FOOD_DES.txt, cofid2021.xlsx
               generated, gitignored
AGENTS.md      conventions for agents working on this repo
```

## Troubleshooting

- `foodcalc.db not found` — run `uv run ingest.py`.
- A recipe ingredient resolves to the wrong food — check the footer's
  resolution line, then `--repick NAME`.
- A cut does not exist in one source (FDC has no pork neck; CoFID has no raw
  chicken thigh) — press `s` in the picker and search the other source's
  vocabulary, or use `--all`/fdc ids directly.
- Weird-looking values are usually the data, not a bug: the footer cites
  bundle + sources; `--all` shows the raw per-100 g rows.
