#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "openpyxl==3.1.5",
# ]
# ///
"""Build foodcalc.db from the USDA FoodData Central full CSV bundle plus the
UK McCance & Widdowson CoFID 2021 dataset.

Downloads the single full FDC bundle zip (~463 MB) unless present,
stream-extracts food.csv, food_nutrient.csv and nutrient.csv from it, keeps
SR Legacy + Foundation Foods only, and rebuilds the SQLite database from
scratch. Also ingests SR28 FOOD_DES refuse percentages (frozen data) as
suggestion values for as-purchased scaling, and the CoFID 2021 Excel file
(4.4 MB) as a second, cooking-oriented food source (source tag 'cofid',
nutrients mapped to foodcalc's nutrient ids, synthetic ids 90_000_000+).

Idempotent: re-running re-downloads the fresh bundle (--reuse skips the
download when the zip is already on disk), rebuilds the DB, and stamps
bundle date + download date into the meta table (the CLI footer cites them;
CC0 asks for citation). See AGENTS.md.

Usage:
  python ingest.py [--bundle-date YYYY-MM-DD] [--reuse] [--no-refuse] [--no-cofid]
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sqlite3
import sys
import time
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH = SCRIPT_DIR / "foodcalc.db"
BASE_URL = "https://fdc.nal.usda.gov/fdc-datasets"
DEFAULT_BUNDLE_DATE = "2026-10-29"
DATA_TYPES = {"sr_legacy_food", "foundation_food"}
# SR28 FOOD_DES carries the refuse (% of as-purchased weight that is bone,
# peel, ...) that FDC's CSV export dropped. SR28 is the final SR release and
# SR Legacy is its content, so this file is frozen; it only feeds suggestions
# at pick time (nutr.py never applies it automatically).
REFUSE_URL = "https://www.ars.usda.gov/ARSUserFiles/80400525/Data/SR/SR28/asc/FOOD_DES.txt"
FOOD_DES_PATH = SCRIPT_DIR / "SR28_FOOD_DES.txt"
# CoFID 2021 (McCance & Widdowson, OGL v3.0) — second, cooking-oriented source.
# "weighed with bone/skin/shells" rows are already per as-purchased gram.
COFID_URL = ("https://assets.publishing.service.gov.uk/media/60538b91e90e07527df82ae4/"
             "McCance_Widdowsons_Composition_of_Foods_Integrated_Dataset_2021..xlsx")
COFID_PATH = SCRIPT_DIR / "cofid2021.xlsx"
COFID_BASE_ID = 90_000_000

# CoFID column -> foodcalc nutrient id (units match: g per 100 g, sodium mg).
COFID_PROXIMATES = {
    "Energy (kcal) (kcal)": 1008,
    "Protein (g)": 1003,
    "Fat (g)": 1004,
    "Carbohydrate (g)": 1005,  # monosaccharide equivalents (~5% above by-weight)
    "Starch (g)": 1009,
    "Total sugars (g)": 2000,
    "AOAC fibre (g)": 1079,
    "Satd FA /100g fd (g)": 1258,
    "Mono FA /100g food (g)": 1292,
    "Poly FA /100g food (g)": 1293,
}
COFID_MUFA = {
    "cis C18:1 /100g food (g)": 1268,          # oleic
}
COFID_PUFA = {
    "cis n-6 C18:2 /100g food (g)": 1269,      # linoleic
    "cis n-6 C20:4 /100g food (g)": 1408,      # arachidonic
    "cis n-3 C18:3 /100g food (g)": 1270,      # ALA
    "cis n-3 C20:5 /100g food (g)": 1278,      # EPA
    "cis n-3 C22:5 /100g food (g)": 1280,      # DPA
    "cis n-3 C22:6 /100g food (g)": 1272,      # DHA
}

# Nutrient ids foodcalc relies on (AGENTS.md has the full table). Expected
# values are (lowercase substring required in the nutrient name, lowercase
# substring that must NOT appear, expected unit). Re-checked against the
# bundle's nutrient.csv on every run; a mismatch aborts the ingest so stale
# ids can never silently land in the DB. The must-not patterns keep the
# undifferentiated ids (1269/1270/1271) from colliding with their specific
# isomer siblings (1316/1404/1408, 1412).
REQUIRED_NUTRIENTS: dict[int, tuple[str, str | None, str]] = {
    1008: ("energy", None, "KCAL"),
    # Foundation Foods (2026-10-29 bundle) report energy only as Atwater
    # factors: 2047 general / 2048 specific. SR Legacy has 1008 only.
    # nutr.py uses kcal = first present of (1008, 2047, 2048).
    2047: ("energy (atwater general factors)", None, "KCAL"),
    2048: ("energy (atwater specific factors)", None, "KCAL"),
    1003: ("protein", None, "G"),
    1004: ("total lipid (fat)", None, "G"),
    1005: ("carbohydrate, by difference", None, "G"),
    1009: ("starch", None, "G"),
    2000: ("total sugars", None, "G"),
    # Foundation Foods report sugars as 1063 "Sugars, Total"; SR uses 2000.
    # nutr.py uses sugars = first present of (2000, 1063).
    1063: ("sugars, total", None, "G"),
    1079: ("fiber, total dietary", None, "G"),
    1093: ("sodium, na", None, "MG"),
    1258: ("fatty acids, total saturated", None, "G"),
    1268: ("mufa 18:1", " t ", "G"),
    1269: ("pufa 18:2", "n-6", "G"),
    1270: ("pufa 18:3", "n-3", "G"),
    1271: ("pufa 20:4", "n-", "G"),
    1278: ("pufa 20:5 n-3", None, "G"),
    1272: ("pufa 22:6 n-3", None, "G"),
    1280: ("pufa 22:5 n-3", None, "G"),
    1316: ("pufa 18:2 n-6 c,c", None, "G"),
    1404: ("pufa 18:3 n-3", None, "G"),
    1408: ("pufa 20:4 n-6", None, "G"),
}

# Columns without a fixed id in the spec: resolved by exact name.
BY_NAME_NUTRIENTS: dict[str, str] = {
    "fatty acids, total monounsaturated": "mono",
    "fatty acids, total polyunsaturated": "poly",
}

SCHEMA = """
CREATE TABLE foods (
    fdc_id      INTEGER PRIMARY KEY,
    data_type   TEXT NOT NULL,
    description TEXT NOT NULL,
    src_code    TEXT
);
CREATE TABLE nutrient (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    unit_name    TEXT NOT NULL,
    nutrient_nbr TEXT,
    rank         INTEGER
);
CREATE TABLE food_nutrient (
    fdc_id      INTEGER NOT NULL,
    nutrient_id INTEGER NOT NULL,
    amount      REAL NOT NULL,
    PRIMARY KEY (fdc_id, nutrient_id)
) WITHOUT ROWID;
CREATE INDEX food_nutrient_nutrient_id ON food_nutrient (nutrient_id);
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE refuse (
    fdc_id   INTEGER PRIMARY KEY,
    pct      INTEGER NOT NULL,
    ref_desc TEXT
);
"""


def log(msg: str) -> None:
    print(msg, flush=True)


def download(url: str, dest: Path) -> None:
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, 4):
        try:
            log(f"downloading {url}")
            started = time.monotonic()
            req = urllib.request.Request(url, headers={"User-Agent": "foodcalc-ingest/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, part.open("wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                next_mark = 32 << 20
                while chunk := resp.read(1 << 20):
                    out.write(chunk)
                    done += len(chunk)
                    if done >= next_mark:
                        next_mark += 32 << 20
                        pct = f" ({done * 100 // total}%)" if total else ""
                        log(f"  {done >> 20} MiB{pct}")
            part.replace(dest)
            log(f"downloaded {dest.name} ({done >> 20} MiB) in {time.monotonic() - started:.0f}s")
            return
        except OSError as exc:
            part.unlink(missing_ok=True)
            if attempt == 3:
                raise
            log(f"download attempt {attempt} failed: {exc}; retrying in 5s")
            time.sleep(5)


def find_member(names: list[str], filename: str) -> str:
    hits = [n for n in names if n.lower().endswith(f"/{filename}")]
    if len(hits) != 1:
        raise RuntimeError(f"expected exactly one {filename} in the bundle, found {hits!r}")
    return hits[0]


def open_csv(zf: zipfile.ZipFile, member: str):
    text = io.TextIOWrapper(zf.open(member), encoding="utf-8-sig", newline="")
    reader = csv.reader(text)
    header = next(reader)
    idx = {name: i for i, name in enumerate(header)}
    return reader, idx


def verify_nutrient_names(by_id: dict[int, tuple[str, str]]) -> dict[str, int]:
    """Re-verify REQUIRED_NUTRIENTS against this bundle's nutrient.csv."""
    failures: list[str] = []
    log("nutrient id re-verification (id [unit] name):")
    for nid, (expect, forbid, expect_unit) in REQUIRED_NUTRIENTS.items():
        if nid not in by_id:
            failures.append(f"  {nid}: MISSING (expected name containing {expect!r})")
            log(f"  {nid} MISSING (expected name containing {expect!r})")
            continue
        name, unit = by_id[nid]
        ok = expect in name.lower() and (forbid is None or forbid not in name.lower()) \
            and unit.lower() == expect_unit.lower()
        log(f"  {nid} [{unit}] {name}" + ("" if ok else "  <-- MISMATCH"))
        if not ok:
            failures.append(f"  {nid}: got {name!r} [{unit}], expected name containing {expect!r}"
                            + (f" without {forbid!r}" if forbid else "") + f" [{expect_unit}]")
    found: dict[str, int] = {}
    for nid, (name, _unit) in sorted(by_id.items()):
        key = BY_NAME_NUTRIENTS.get(name.lower())
        if key is None:
            continue
        if key in found:
            failures.append(f"  {key}: name {name!r} matches multiple ids ({found[key]} and {nid})")
        found[key] = nid
        log(f"  by name: {key} = {nid} [{name}]")
    for name, key in BY_NAME_NUTRIENTS.items():
        if key not in found:
            failures.append(f"  {key}: no nutrient named {name!r} found")
    if failures:
        sys.exit("nutrient verification FAILED — update REQUIRED_NUTRIENTS in ingest.py:\n" + "\n".join(failures))
    return found


def norm_desc(s: str) -> str:
    return " ".join(s.lower().split())


# Minimum share of CoFID foods that must carry each mapped nutrient. Floors
# derive from the 2021 file as first ingested (2026-12-22): proximates/totals
# ~99%/90%, FA chains sparse by design (only where analyzed). A mapped column
# that silently goes empty (wrong header name, parser drift) fails the gate.
COFID_COVERAGE_FLOORS = {
    1008: 0.90, 1003: 0.90, 1004: 0.90, 1005: 0.90, 1009: 0.50, 1093: 0.90,
    2000: 0.50, 1079: 0.50, 1258: 0.80, 1292: 0.80, 1293: 0.80,
    1268: 0.10, 1269: 0.10, 1408: 0.10, 1270: 0.10, 1278: 0.10, 1280: 0.10, 1272: 0.10,
}


def check_cofid_coverage(cofid_foods: list[tuple], cofid_nutrients: list[tuple]) -> None:
    total = len(cofid_foods)
    counts = Counter(nid for _f, nid, _a in cofid_nutrients)
    log("CoFID nutrient coverage (foods with a value / total):")
    below = []
    for nid, floor in sorted(COFID_COVERAGE_FLOORS.items()):
        frac = counts.get(nid, 0) / total if total else 0.0
        mark = "" if frac >= floor else "  <-- BELOW GATE"
        log(f"  {nid}: {counts.get(nid, 0):,}/{total:,} ({frac:.0%}){mark}")
        if frac < floor:
            below.append(f"{nid} < {floor:.0%}")
    if below:
        raise RuntimeError(
            "CoFID nutrient coverage below gate — parser or column mapping broken: " + ", ".join(below)
        )


def parse_food_des(text: str) -> dict[str, tuple[int, str | None]]:
    """SR28 FOOD_DES: ~NDB~^~FdGrp~^~Long_Desc~^~Shrt~^~Com~^~Manuf~^~Survey~^~Ref_desc~^~Refuse~^..."""
    out: dict[str, tuple[int, str | None]] = {}
    for line in text.splitlines():
        fields = [x.strip("~\r") for x in line.split("^")]
        if len(fields) < 9:
            continue
        try:
            pct = int(fields[8])
        except ValueError:
            continue
        if pct > 0:
            out[norm_desc(fields[2])] = (pct, fields[7] or None)
    return out


def parse_cofid(path: Path) -> tuple[list[tuple], list[tuple]]:
    """CoFID xlsx -> (foods, nutrients) rows; foods tagged data_type 'cofid'.

    Sheets are joined by Food Code; names/units follow CoFID 2021 (data starts
    at row 4 under a three-row header). 'Tr' maps to 0, 'N'/blank to absent.
    """
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)

    def sheet(name: str):
        rows = list(wb[name].iter_rows(values_only=True))
        idx = {str(h).strip(): i for i, h in enumerate(rows[0]) if h}
        return rows[3:], idx

    def value(cell):
        if cell is None:
            return None
        if isinstance(cell, (int, float)):
            return float(cell)
        s = str(cell).strip()
        if s == "Tr":
            return 0.0
        try:
            return float(s)
        except ValueError:
            return None

    prox_rows, prox_idx = sheet("1.3 Proximates")
    inorg_rows, inorg_idx = sheet("1.4 Inorganics")
    mufa_rows, mufa_idx = sheet("1.10 (MUFA per 100gFood)")
    pufa_rows, pufa_idx = sheet("1.12 (PUFA per 100gFood)")

    def by_code(rows_, idx_):
        # Inorganics' first header cell is ' ' instead of 'Food Code'
        code_idx = idx_.get("Food Code", 0)
        out = {}
        for r in rows_:
            code = r[code_idx]
            if code is not None:
                out[str(code).strip()] = r
        return out

    prox = by_code(prox_rows, prox_idx)
    inorg = by_code(inorg_rows, inorg_idx)
    mufa = by_code(mufa_rows, mufa_idx)
    pufa = by_code(pufa_rows, pufa_idx)

    sodium_col = next((h for h in inorg_idx if str(h).startswith("Sodium")), None)
    if sodium_col is None:
        raise RuntimeError("CoFID Inorganics sheet has no Sodium column")

    foods: list[tuple] = []
    nutrients: list[tuple] = []
    fid = COFID_BASE_ID
    for code in sorted(prox):
        row = prox[code]
        name = row[prox_idx["Food Name"]]
        if not name:
            continue
        foods.append((fid, "cofid", str(name).strip(), code))
        for rows_map, idx_, col_map in (
            (prox, prox_idx, dict(COFID_PROXIMATES)),
            (inorg, inorg_idx, {sodium_col: 1093}),
            (mufa, mufa_idx, dict(COFID_MUFA)),
            (pufa, pufa_idx, dict(COFID_PUFA)),
        ):
            sheet_row = rows_map.get(code)
            if sheet_row is None:
                continue
            for col, nid in col_map.items():
                if col in idx_:
                    v = value(sheet_row[idx_[col]])
                    if v is not None:
                        nutrients.append((fid, nid, v))
        fid += 1
    return foods, nutrients


def build(tmp_db: Path, zip_path: Path, bundle_date: str, download_date: str,
          food_des_text: str | None, cofid_data: tuple[list[tuple], list[tuple]] | None) -> int:
    started = time.monotonic()
    conn: sqlite3.Connection | None = None
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            conn = sqlite3.connect(tmp_db)
            conn.executescript("PRAGMA journal_mode = MEMORY; PRAGMA synchronous = OFF;")
            conn.executescript(SCHEMA)

            # nutrient.csv — small; load fully, verify, store.
            reader, idx = open_csv(zf, find_member(names, "nutrient.csv"))
            nutrients: list[tuple] = []
            for row in reader:
                nutrients.append((
                    int(row[idx["id"]]),
                    row[idx["name"]],
                    row[idx["unit_name"]],
                    row[idx["nutrient_nbr"]],
                    int(float(row[idx["rank"]])) if row[idx["rank"]] else None,
                ))
            discovered = verify_nutrient_names({n[0]: (n[1], n[2]) for n in nutrients})
            conn.executemany("INSERT INTO nutrient VALUES (?,?,?,?,?)", nutrients)
            log(f"nutrient.csv: {len(nutrients)} nutrients")

            # food.csv — keep SR Legacy + Foundation Foods only.
            reader, idx = open_csv(zf, find_member(names, "food.csv"))
            foods: list[tuple] = []
            type_counts: dict[str, int] = {}
            for row in reader:
                data_type = row[idx["data_type"]]
                if data_type in DATA_TYPES:
                    foods.append((int(row[idx["fdc_id"]]), data_type, row[idx["description"]]))
                    type_counts[data_type] = type_counts.get(data_type, 0) + 1
            conn.executemany("INSERT INTO foods VALUES (?,?,?,NULL)", foods)
            for data_type, count in sorted(type_counts.items()):
                log(f"food.csv: {count:,} {data_type}")
            log(f"food.csv: {len(foods):,} foods kept")
            if not 7000 <= len(foods) <= 9500:
                log(f"WARNING: expected ~8,291 foods, got {len(foods):,}")

            # food_nutrient.csv — the big one (~1.8 GB): stream, filter by fdc_id.
            food_ids = {f[0] for f in foods}
            tracked = set(REQUIRED_NUTRIENTS) | set(discovered.values())
            coverage = dict.fromkeys(sorted(tracked), 0)
            nutrient_name = {n[0]: n[1] for n in nutrients}
            reader, idx = open_csv(zf, find_member(names, "food_nutrient.csv"))
            rows: list[tuple] = []
            inserted = scanned = 0
            for row in reader:
                scanned += 1
                fid = int(row[idx["fdc_id"]])
                if fid not in food_ids:
                    continue
                nid = int(row[idx["nutrient_id"]])
                try:
                    amount = float(row[idx["amount"]])
                except ValueError:
                    continue
                rows.append((fid, nid, amount))
                if nid in coverage:
                    coverage[nid] += 1
                if len(rows) >= 100_000:
                    conn.executemany("INSERT OR IGNORE INTO food_nutrient VALUES (?,?,?)", rows)
                    inserted += len(rows)
                    rows.clear()
                if scanned % 5_000_000 == 0:
                    log(f"  food_nutrient.csv: {scanned:,} rows scanned, {inserted:,} kept ({time.monotonic() - started:.0f}s)")
            if rows:
                conn.executemany("INSERT OR IGNORE INTO food_nutrient VALUES (?,?,?)", rows)
                inserted += len(rows)
            log(f"food_nutrient.csv: {scanned:,} rows scanned, {inserted:,} kept ({time.monotonic() - started:.0f}s)")

            # CoFID 2021 — second source, cooking-oriented cut names,
            # as-purchased ("weighed with bone") rows included.
            if cofid_data is None:
                log("CoFID: skipped (--no-cofid)")
            else:
                cofid_foods, cofid_nutrients = cofid_data
                conn.executemany("INSERT INTO foods VALUES (?,?,?,?)", cofid_foods)
                conn.executemany("INSERT OR IGNORE INTO food_nutrient VALUES (?,?,?)", cofid_nutrients)
                log(f"CoFID: {len(cofid_foods):,} foods, {len(cofid_nutrients):,} nutrient rows")
                if len(cofid_foods) < 2000:
                    raise RuntimeError(f"CoFID coverage implausibly low ({len(cofid_foods):,}) — check {COFID_URL}")
                check_cofid_coverage(cofid_foods, cofid_nutrients)

            # SR28 refuse — suggestion data only; nutr.py applies it opt-in per name.
            if food_des_text is None:
                log("SR28 refuse: skipped (--no-refuse)")
            else:
                sr = parse_food_des(food_des_text)
                refuse_rows = []
                for fdc_id_, dtype_, desc_ in ((f[0], f[1], f[2]) for f in foods):
                    if dtype_ != "sr_legacy_food":
                        continue
                    hit = sr.get(norm_desc(desc_))
                    if hit:
                        refuse_rows.append((fdc_id_, hit[0], hit[1]))
                conn.executemany("INSERT OR REPLACE INTO refuse VALUES (?,?,?)", refuse_rows)
                log(f"SR28 FOOD_DES: {len(sr):,} items with refuse > 0, {len(refuse_rows):,} matched to foods")
                if len(refuse_rows) < 500:
                    raise RuntimeError(
                        f"SR28 refuse match coverage implausibly low ({len(refuse_rows):,}) — check {REFUSE_URL}"
                    )

            conn.executemany(
                "INSERT INTO meta VALUES (?,?)",
                [("bundle_date", bundle_date), ("download_date", download_date)],
            )
            conn.commit()
            log("coverage of tracked nutrients (foods with a value):")
            for nid in sorted(tracked):
                log(f"  {nid} {nutrient_name.get(nid, '?')}: {coverage[nid]:,} foods")
            return len(foods)
    finally:
        if conn is not None:
            conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bundle-date", default=DEFAULT_BUNDLE_DATE,
                    help="bundle release date YYYY-MM-DD (default %(default)s)")
    ap.add_argument("--reuse", action="store_true",
                    help="use the cached zip if present instead of re-downloading")
    ap.add_argument("--no-refuse", action="store_true",
                    help="skip the SR28 refuse table (no as-purchased scaling suggestions)")
    ap.add_argument("--no-cofid", action="store_true",
                    help="skip the CoFID 2021 UK dataset (second source)")
    args = ap.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.bundle_date):
        sys.exit("--bundle-date must be YYYY-MM-DD")

    zip_path = SCRIPT_DIR / f"FoodData_Central_csv_{args.bundle_date}.zip"
    url = f"{BASE_URL}/{zip_path.name}"
    if args.reuse and zip_path.exists():
        log(f"reusing cached {zip_path.name}")
    else:
        download(url, zip_path)

    food_des_text = None
    if args.no_refuse:
        log("skipping SR28 refuse ingest (--no-refuse)")
    else:
        if FOOD_DES_PATH.exists():
            log(f"reusing cached {FOOD_DES_PATH.name}")
        else:
            download(REFUSE_URL, FOOD_DES_PATH)
        food_des_text = FOOD_DES_PATH.read_text(encoding="iso-8859-1")

    cofid_data = None
    if args.no_cofid:
        log("skipping CoFID ingest (--no-cofid)")
    else:
        if COFID_PATH.exists():
            log(f"reusing cached {COFID_PATH.name}")
        else:
            download(COFID_URL, COFID_PATH)
        cofid_data = parse_cofid(COFID_PATH)

    bundle_date = re.search(r"(\d{4}-\d{2}-\d{2})", zip_path.name).group(1)
    download_date = datetime.fromtimestamp(zip_path.stat().st_mtime, timezone.utc).date().isoformat()

    tmp_db = DB_PATH.with_name(DB_PATH.name + ".tmp")
    tmp_db.unlink(missing_ok=True)
    started = time.monotonic()
    try:
        build(tmp_db, zip_path, bundle_date, download_date, food_des_text, cofid_data)
    except BaseException:
        tmp_db.unlink(missing_ok=True)
        raise
    os.replace(tmp_db, DB_PATH)
    log(f"done: {DB_PATH.name} ready in {time.monotonic() - started:.0f}s "
        f"(bundle {bundle_date}, downloaded {download_date})")


if __name__ == "__main__":
    main()
