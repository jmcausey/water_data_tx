#!/usr/bin/env python3
"""Import daily statewide reservoir storage history from Water Data for Texas."""
from __future__ import annotations

import argparse
import csv
import io
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from charting import write_svg_chart
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from texas_reservoirs import DEFAULT_DB, connect_db, USER_AGENT

DATASETS = {
    "period-of-record": "https://www.waterdatafortexas.org/reservoirs/statewide.csv",
    "one-year": "https://www.waterdatafortexas.org/reservoirs/statewide-1year.csv",
    "30-day": "https://www.waterdatafortexas.org/reservoirs/statewide-30day.csv",
}
REQUIRED_COLUMNS = (
    "date", "reservoir_storage", "conservation_storage",
    "percent_full", "conservation_capacity",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS statewide_daily_observations (
    observation_date TEXT PRIMARY KEY,
    reservoir_storage_acre_feet INTEGER NOT NULL,
    conservation_storage_acre_feet INTEGER NOT NULL,
    percent_full REAL NOT NULL,
    conservation_capacity_acre_feet INTEGER NOT NULL,
    first_imported_at_utc TEXT NOT NULL,
    last_fetched_at_utc TEXT NOT NULL,
    last_source_dataset TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_statewide_daily_date
    ON statewide_daily_observations(observation_date DESC);
CREATE TABLE IF NOT EXISTS statewide_import_runs (
    import_id INTEGER PRIMARY KEY,
    started_at_utc TEXT NOT NULL,
    completed_at_utc TEXT,
    source_dataset TEXT NOT NULL,
    source_url TEXT NOT NULL,
    rows_read INTEGER NOT NULL DEFAULT 0,
    rows_inserted INTEGER NOT NULL DEFAULT 0,
    rows_updated INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    error TEXT
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def download_csv(dataset: str, timeout: int = 60) -> str:
    if dataset not in DATASETS:
        raise ValueError(f"Unknown dataset {dataset!r}; choose from {', '.join(DATASETS)}")
    url = DATASETS[dataset]
    request = Request(url, headers={"Accept": "text/csv", "User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
        return raw.decode("utf-8-sig")
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Unable to download {url}: {exc}") from exc


def parse_rows(csv_text: str) -> list[dict[str, object]]:
    # Accept both decoded download text and direct caller input with a BOM.
    csv_text = csv_text.lstrip("\ufeff")
    # TWDB prepends a commented disclaimer/metadata block. csv.DictReader
    # starts at the first non-comment line, which contains the column names.
    lines = (line for line in io.StringIO(csv_text) if line.strip() and not line.lstrip().startswith("#"))
    reader = csv.DictReader(lines)
    if not reader.fieldnames or not set(REQUIRED_COLUMNS).issubset(reader.fieldnames):
        raise RuntimeError(
            "Unexpected CSV columns. Expected at least: " + ", ".join(REQUIRED_COLUMNS)
        )

    parsed: list[dict[str, object]] = []
    for line_number, row in enumerate(reader, start=2):
        try:
            day = date.fromisoformat((row.get("date") or "").strip()).isoformat()
            values = {
                "observation_date": day,
                "reservoir_storage_acre_feet": int(float(row["reservoir_storage"])),
                "conservation_storage_acre_feet": int(float(row["conservation_storage"])),
                "percent_full": float(row["percent_full"]),
                "conservation_capacity_acre_feet": int(float(row["conservation_capacity"])),
            }
        except (TypeError, ValueError, KeyError) as exc:
            raise RuntimeError(f"Invalid CSV data near data row {line_number}: {row!r}") from exc
        parsed.append(values)
    if not parsed:
        raise RuntimeError("CSV contained no daily observations")
    return parsed


def import_csv_text(db: sqlite3.Connection, csv_text: str, dataset: str) -> tuple[int, int, int]:
    if dataset not in DATASETS:
        raise ValueError(f"Unknown dataset: {dataset}")
    ensure_schema(db)
    rows = parse_rows(csv_text)
    fetched_at = utc_now()
    inserted = updated = 0
    with db:
        for row in rows:
            existing = db.execute(
                "SELECT 1 FROM statewide_daily_observations WHERE observation_date=?",
                (row["observation_date"],),
            ).fetchone()
            db.execute(
                """INSERT INTO statewide_daily_observations (
                    observation_date, reservoir_storage_acre_feet,
                    conservation_storage_acre_feet, percent_full,
                    conservation_capacity_acre_feet, first_imported_at_utc,
                    last_fetched_at_utc, last_source_dataset
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(observation_date) DO UPDATE SET
                    reservoir_storage_acre_feet=excluded.reservoir_storage_acre_feet,
                    conservation_storage_acre_feet=excluded.conservation_storage_acre_feet,
                    percent_full=excluded.percent_full,
                    conservation_capacity_acre_feet=excluded.conservation_capacity_acre_feet,
                    last_fetched_at_utc=excluded.last_fetched_at_utc,
                    last_source_dataset=excluded.last_source_dataset""",
                (row["observation_date"], row["reservoir_storage_acre_feet"],
                 row["conservation_storage_acre_feet"], row["percent_full"],
                 row["conservation_capacity_acre_feet"], fetched_at, fetched_at, dataset),
            )
            if existing:
                updated += 1
            else:
                inserted += 1
    return len(rows), inserted, updated


def fetch_and_import(db: sqlite3.Connection, dataset: str, timeout: int = 60) -> int:
    ensure_schema(db)
    started = utc_now()
    cur = db.execute(
        """INSERT INTO statewide_import_runs
           (started_at_utc, source_dataset, source_url, status)
           VALUES (?, ?, ?, 'running')""",
        (started, dataset, DATASETS[dataset]),
    )
    import_id = cur.lastrowid
    db.commit()
    try:
        text = download_csv(dataset, timeout)
        read, inserted, updated = import_csv_text(db, text, dataset)
        with db:
            db.execute(
                """UPDATE statewide_import_runs SET completed_at_utc=?,
                   rows_read=?, rows_inserted=?, rows_updated=?, status='success'
                   WHERE import_id=?""",
                (utc_now(), read, inserted, updated, import_id),
            )
        print(f"{dataset}: {read} daily rows read; {inserted} inserted; {updated} refreshed.")
        return 0
    except Exception as exc:
        with db:
            db.execute(
                """UPDATE statewide_import_runs SET completed_at_utc=?,
                   status='error', error=? WHERE import_id=?""",
                (utc_now(), str(exc), import_id),
            )
        print(f"Statewide history import failed: {exc}", file=sys.stderr)
        return 1


def show_summary(
    db: sqlite3.Connection,
    start_date: str | None = None,
    end_date: str | None = None,
) -> None:
    ensure_schema(db)
    clauses: list[str] = []
    params: list[str] = []
    if start_date:
        clauses.append("observation_date>=?")
        params.append(date.fromisoformat(start_date).isoformat())
    if end_date:
        clauses.append("observation_date<=?")
        params.append(date.fromisoformat(end_date).isoformat())
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    row = db.execute(
        """SELECT COUNT(*) AS days, MIN(observation_date) AS first_day,
                  MAX(observation_date) AS last_day
           FROM statewide_daily_observations""" + where,
        params,
    ).fetchone()
    print(f"Daily records: {row['days']}; date range: {row['first_day']} to {row['last_day']}")
    latest = db.execute(
        """SELECT * FROM statewide_daily_observations""" + where +
        " ORDER BY observation_date DESC LIMIT 1",
        params,
    ).fetchone()
    if latest:
        print(
            f"Latest: {latest['observation_date']} | "
            f"{latest['percent_full']:.1f}% full | "
            f"storage {latest['reservoir_storage_acre_feet']:,} acre-ft | "
            f"conservation {latest['conservation_storage_acre_feet']:,} acre-ft"
        )


def write_statewide_svg(db: sqlite3.Connection, output: Path,
                       start_date: str | None = None,
                       end_date: str | None = None) -> int:
    """Plot statewide storage, conservation storage, and percent full."""
    ensure_schema(db)
    clauses: list[str] = []
    params: list[str] = []
    if start_date:
        clauses.append("observation_date>=?")
        params.append(date.fromisoformat(start_date).isoformat())
    if end_date:
        clauses.append("observation_date<=?")
        params.append(date.fromisoformat(end_date).isoformat())
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = db.execute(
        "SELECT observation_date, reservoir_storage_acre_feet, "
        "conservation_storage_acre_feet, percent_full "
        "FROM statewide_daily_observations" + where +
        " ORDER BY observation_date",
        params,
    ).fetchall()
    if not rows:
        print("No statewide daily observations match the requested date range.", file=sys.stderr)
        return 1
    write_svg_chart(
        "Texas statewide reservoir conditions",
        rows,
        [
            ("Statewide storage (acre-ft)", [
                ("Total storage", "reservoir_storage_acre_feet", "#2563eb"),
                ("Conservation storage", "conservation_storage_acre_feet", "#16a34a"),
            ]),
            ("Statewide percent full", [
                ("Percent full", "percent_full", "#7c3aed"),
            ]),
        ],
        output,
    )
    print(f"SVG chart written to {output}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="download and import a TWDB CSV dataset")
    choices = imp.add_mutually_exclusive_group(required=True)
    choices.add_argument("--period-of-record", action="store_true")
    choices.add_argument("--one-year", action="store_true")
    choices.add_argument("--30-day", action="store_true")
    imp.add_argument("--timeout", type=int, default=60)
    summary = sub.add_parser("summary", help="show the imported statewide daily date range")
    summary.add_argument("--start", help="first date inclusive (YYYY-MM-DD)")
    summary.add_argument("--end", help="last date inclusive (YYYY-MM-DD)")
    summary.add_argument("--chart", type=Path, help="write a statewide SVG chart")
    args = parser.parse_args()

    with connect_db(args.db) as db:
        if args.command == "summary":
            if args.start:
                date.fromisoformat(args.start)
            if args.end:
                date.fromisoformat(args.end)
            if args.start and args.end and args.start > args.end:
                parser.error("--start must be on or before --end")
            show_summary(db, args.start, args.end)
            if args.chart:
                return write_statewide_svg(db, args.chart, args.start, args.end)
            return 0
        dataset = (
            "period-of-record" if args.period_of_record else
            "one-year" if args.one_year else "30-day"
        )
        return fetch_and_import(db, dataset, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
