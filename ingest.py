#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Build foodcalc.db from the USDA FoodData Central full CSV bundle.

Downloads the single full bundle zip (~463 MB) unless present, stream-extracts
food.csv, food_nutrient.csv and nutrient.csv from it, keeps SR Legacy +
Foundation Foods only, and rebuilds the SQLite database from scratch. Also
ingests SR28 FOOD_DES refuse percentages (frozen data) as suggestion values
for as-purchased scaling; see nutr.py / refuse.toml.

Idempotent: re-running re-downloads the fresh bundle (--reuse skips the
download when the zip is already on disk), rebuilds the DB, and stamps
bundle date + download date into the meta table (the CLI footer cites them;
CC0 asks for citation). See AGENTS.md.

Usage:
  python ingest.py [--bundle-date YYYY-MM-DD] [--reuse] [--no-refuse]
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
    description TEXT NOT NULL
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


def build(tmp_db: Path, zip_path: Path, bundle_date: str, download_date: str, food_des_text: str | None) -> int:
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
            conn.executemany("INSERT INTO foods VALUES (?,?,?)", foods)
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

            # SR28 refuse — suggestion data only; nutr.py applies it opt-in per name.
            if food_des_text is None:
                log("SR28 refuse: skipped (--no-refuse)")
            else:
                sr = parse_food_des(food_des_text)
                refuse_rows = []
                for fid, _dtype, desc in foods:
                    hit = sr.get(norm_desc(desc))
                    if hit:
                        refuse_rows.append((fid, hit[0], hit[1]))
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

    bundle_date = re.search(r"(\d{4}-\d{2}-\d{2})", zip_path.name).group(1)
    download_date = datetime.fromtimestamp(zip_path.stat().st_mtime, timezone.utc).date().isoformat()

    tmp_db = DB_PATH.with_name(DB_PATH.name + ".tmp")
    tmp_db.unlink(missing_ok=True)
    started = time.monotonic()
    try:
        build(tmp_db, zip_path, bundle_date, download_date, food_des_text)
    except BaseException:
        tmp_db.unlink(missing_ok=True)
        raise
    os.replace(tmp_db, DB_PATH)
    log(f"done: {DB_PATH.name} ready in {time.monotonic() - started:.0f}s "
        f"(bundle {bundle_date}, downloaded {download_date})")


if __name__ == "__main__":
    main()
