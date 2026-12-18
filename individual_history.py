#!/usr/bin/env python3
"""Import individual-reservoir daily history from Water Data for Texas."""
from __future__ import annotations

import argparse
import csv
import io
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from texas_reservoirs import DEFAULT_DB, USER_AGENT, connect_db
from reservoir_catalog import sync_catalog
from charting import write_svg_chart

BASE_URL = "https://www.waterdatafortexas.org/reservoirs/individual"
DATASETS = {
    "period-of-record": ".csv",
    "one-year": "-1year.csv",
    "30-day": "-30day.csv",
}
REQUIRED_COLUMNS = (
    "date", "water_level", "surface_area", "reservoir_storage",
    "conservation_storage", "percent_full", "conservation_capacity",
    "dead_pool_capacity",
)
NUMERIC_COLUMNS = REQUIRED_COLUMNS[1:]

SCHEMA = """
CREATE TABLE IF NOT EXISTS reservoir_daily_observations (
    reservoir_id INTEGER NOT NULL REFERENCES reservoirs(reservoir_id) ON DELETE CASCADE,
    observation_date TEXT NOT NULL,
    water_level_feet REAL,
    surface_area_acres REAL,
    reservoir_storage_acre_feet REAL,
    conservation_storage_acre_feet REAL,
    percent_full REAL,
    conservation_capacity_acre_feet REAL,
    dead_pool_capacity_acre_feet REAL,
    first_imported_at_utc TEXT NOT NULL,
    last_fetched_at_utc TEXT NOT NULL,
    last_source_dataset TEXT NOT NULL,
    PRIMARY KEY (reservoir_id, observation_date)
);
CREATE INDEX IF NOT EXISTS idx_reservoir_daily_date
    ON reservoir_daily_observations(observation_date DESC);
CREATE INDEX IF NOT EXISTS idx_reservoir_daily_reservoir_date
    ON reservoir_daily_observations(reservoir_id, observation_date DESC);
CREATE TABLE IF NOT EXISTS reservoir_daily_import_runs (
    import_id INTEGER PRIMARY KEY,
    reservoir_id INTEGER NOT NULL REFERENCES reservoirs(reservoir_id) ON DELETE CASCADE,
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


def source_url(slug: str, dataset: str) -> str:
    if dataset not in DATASETS:
        raise ValueError(f"Unknown dataset {dataset!r}; choose from {', '.join(DATASETS)}")
    if not slug or "/" in slug or slug in {".", ".."}:
        raise ValueError(f"Invalid reservoir slug: {slug!r}")
    return f"{BASE_URL}/{slug}{DATASETS[dataset]}"


def parse_rows(csv_text: str) -> list[dict[str, object]]:
    csv_text = csv_text.lstrip("\ufeff")
    lines = (
        line for line in io.StringIO(csv_text)
        if line.strip() and not line.lstrip().startswith("#")
    )
    reader = csv.DictReader(lines)
    if not reader.fieldnames or not set(REQUIRED_COLUMNS).issubset(reader.fieldnames):
        raise RuntimeError(
            "Unexpected individual-reservoir CSV columns. Expected at least: "
            + ", ".join(REQUIRED_COLUMNS)
        )

    parsed: list[dict[str, object]] = []
    for line_number, row in enumerate(reader, start=2):
        try:
            day = date.fromisoformat((row.get("date") or "").strip()).isoformat()
            values: dict[str, object] = {"observation_date": day}
            for column in NUMERIC_COLUMNS:
                raw = (row.get(column) or "").strip()
                values[column] = None if raw == "" else float(raw)
        except (TypeError, ValueError, KeyError) as exc:
            raise RuntimeError(
                f"Invalid individual-reservoir CSV data near data row "
                f"{line_number}: {row!r}"
            ) from exc
        parsed.append(values)
    if not parsed:
        raise RuntimeError("Individual-reservoir CSV contained no daily observations")
    return parsed


def import_csv_text(
    db: sqlite3.Connection,
    reservoir_id: int,
    csv_text: str,
    dataset: str,
) -> tuple[int, int, int]:
    if dataset not in DATASETS:
        raise ValueError(f"Unknown dataset: {dataset}")
    ensure_schema(db)
    rows = parse_rows(csv_text)
    fetched_at = utc_now()
    inserted = updated = 0
    columns = (
        "water_level", "surface_area", "reservoir_storage",
        "conservation_storage", "percent_full", "conservation_capacity",
        "dead_pool_capacity",
    )
    db_columns = (
        "water_level_feet", "surface_area_acres", "reservoir_storage_acre_feet",
        "conservation_storage_acre_feet", "percent_full",
        "conservation_capacity_acre_feet", "dead_pool_capacity_acre_feet",
    )
    insert_columns = (
        "reservoir_id", "observation_date", *db_columns,
        "first_imported_at_utc", "last_fetched_at_utc", "last_source_dataset",
    )
    placeholders = ", ".join("?" for _ in insert_columns)
    update_assignments = ", ".join(
        f"{column}=excluded.{column}" for column in db_columns
    )
    sql = (
        f"INSERT INTO reservoir_daily_observations ({', '.join(insert_columns)}) "
        f"VALUES ({placeholders}) ON CONFLICT(reservoir_id, observation_date) "
        f"DO UPDATE SET {update_assignments}, "
        "last_fetched_at_utc=excluded.last_fetched_at_utc, "
        "last_source_dataset=excluded.last_source_dataset"
    )
    with db:
        exists = db.execute(
            "SELECT 1 FROM reservoirs WHERE reservoir_id=?", (reservoir_id,)
        ).fetchone()
        if not exists:
            raise ValueError(f"Unknown reservoir_id: {reservoir_id}")
        for row in rows:
            old = db.execute(
                """SELECT 1 FROM reservoir_daily_observations
                   WHERE reservoir_id=? AND observation_date=?""",
                (reservoir_id, row["observation_date"]),
            ).fetchone()
            db.execute(
                sql,
                (
                    reservoir_id, row["observation_date"],
                    *(row[column] for column in columns),
                    fetched_at, fetched_at, dataset,
                ),
            )
            if old:
                updated += 1
            else:
                inserted += 1
    return len(rows), inserted, updated


class SourceUnavailableError(RuntimeError):
    """Raised when TWDB confirms that an individual-history URL does not exist."""


def download_csv(
    slug: str,
    dataset: str,
    timeout: int = 60,
    max_attempts: int = 3,
    retry_delay: float = 2.0,
) -> str:
    """Download a CSV, retrying transient server/network errors with backoff."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least one")
    if retry_delay < 0:
        raise ValueError("retry_delay cannot be negative")

    url = source_url(slug, dataset)
    request = Request(url, headers={"Accept": "text/csv", "User-Agent": USER_AGENT})
    for attempt in range(1, max_attempts + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8-sig")
        except HTTPError as exc:
            if exc.code == 404:
                raise SourceUnavailableError(
                    f"TWDB has no individual-history feed for {slug} (HTTP 404): {url}"
                ) from exc
            retryable = exc.code == 429 or 500 <= exc.code <= 599
            if not retryable or attempt == max_attempts:
                raise RuntimeError(
                    f"Unable to download {url} after {attempt} attempt(s): HTTP {exc.code}"
                ) from exc
            reason = f"HTTP {exc.code}"
        except (URLError, TimeoutError, OSError) as exc:
            if attempt == max_attempts:
                raise RuntimeError(
                    f"Unable to download {url} after {attempt} attempt(s): {exc}"
                ) from exc
            reason = str(exc)
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"Unable to decode CSV from {url}: {exc}") from exc

        delay = retry_delay * (2 ** (attempt - 1))
        print(
            f"{slug}: transient download error ({reason}); "
            f"retrying in {delay:g}s ({attempt}/{max_attempts}).",
            file=sys.stderr,
        )
        time.sleep(delay)

    raise RuntimeError(f"Unable to download {url}")


def fetch_and_import_reservoir(
    db: sqlite3.Connection,
    reservoir_id: int,
    slug: str,
    dataset: str,
    timeout: int = 60,
) -> int:
    ensure_schema(db)
    url = source_url(slug, dataset)
    started = utc_now()
    cur = db.execute(
        """INSERT INTO reservoir_daily_import_runs
           (reservoir_id, started_at_utc, source_dataset, source_url, status)
           VALUES (?, ?, ?, ?, 'running')""",
        (reservoir_id, started, dataset, url),
    )
    import_id = cur.lastrowid
    db.commit()
    try:
        text = download_csv(slug, dataset, timeout)
        read, inserted, updated = import_csv_text(db, reservoir_id, text, dataset)
        with db:
            db.execute(
                """UPDATE reservoir_daily_import_runs SET completed_at_utc=?,
                   rows_read=?, rows_inserted=?, rows_updated=?, status='success'
                   WHERE import_id=?""",
                (utc_now(), read, inserted, updated, import_id),
            )
        print(
            f"{slug}: {read} daily rows; {inserted} inserted; {updated} refreshed."
        )
        return 0
    except SourceUnavailableError as exc:
        with db:
            db.execute(
                """UPDATE reservoir_daily_import_runs SET completed_at_utc=?,
                   status='unavailable', error=? WHERE import_id=?""",
                (utc_now(), str(exc), import_id),
            )
        print(f"{slug}: history unavailable; {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        with db:
            db.execute(
                """UPDATE reservoir_daily_import_runs SET completed_at_utc=?,
                   status='error', error=? WHERE import_id=?""",
                (utc_now(), str(exc), import_id),
            )
        print(f"{slug}: daily history import failed: {exc}", file=sys.stderr)
        return 1


def fetch_and_import_all(
    db: sqlite3.Connection,
    dataset: str,
    timeout: int = 60,
    stop_event: threading.Event | None = None,
) -> tuple[int, int]:
    ensure_schema(db)
    reservoirs = db.execute(
        "SELECT reservoir_id, lake_url_name FROM reservoirs ORDER BY lake_url_name"
    ).fetchall()
    if not reservoirs:
        print("No reservoirs found. Run 'python3 texas_reservoirs.py fetch' first.",
              file=sys.stderr)
        return 0, 1

    succeeded = failed = skipped_unavailable = 0
    unavailable_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    for reservoir in reservoirs:
        if stop_event is not None and stop_event.is_set():
            print(
                "Individual daily history refresh stopped between reservoirs "
                f"({succeeded} succeeded; {failed} failed; "
                f"{len(reservoirs) - succeeded - failed} not attempted)."
            )
            break
        recent_unavailable = db.execute(
            """SELECT 1 FROM reservoir_daily_import_runs
               WHERE reservoir_id=? AND source_dataset=? AND status='unavailable'
                 AND completed_at_utc >= ?
               ORDER BY completed_at_utc DESC LIMIT 1""",
            (reservoir["reservoir_id"], dataset, unavailable_cutoff),
        ).fetchone()
        if recent_unavailable:
            skipped_unavailable += 1
            print(
                f"{reservoir['lake_url_name']}: skipped; source returned HTTP 404 "
                "within the last 7 days."
            )
            continue
        result = fetch_and_import_reservoir(
            db, reservoir["reservoir_id"], reservoir["lake_url_name"],
            dataset, timeout,
        )
        if result == 0:
            succeeded += 1
        else:
            failed += 1
    else:
        print(
            f"Individual daily history: {succeeded} succeeded; {failed} failed; "
            f"{skipped_unavailable} unavailable feeds skipped."
        )
    return succeeded, failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="download and import individual-lake daily history")
    target = imp.add_mutually_exclusive_group(required=True)
    target.add_argument("--all", action="store_true", help="import every known reservoir")
    target.add_argument("--reservoir", help="import one reservoir by TWDB URL slug")
    period = imp.add_mutually_exclusive_group(required=True)
    period.add_argument("--period-of-record", action="store_true")
    period.add_argument("--one-year", action="store_true")
    period.add_argument("--30-day", action="store_true")
    imp.add_argument("--timeout", type=int, default=60)

    history = sub.add_parser("history", help="show stored daily observations for one reservoir")
    history.add_argument("--reservoir", required=True, help="TWDB URL slug")
    history.add_argument("--limit", type=int, default=30,
                         help="maximum newest rows (default: 30; use 0 for all)")
    history.add_argument("--start", help="first date inclusive (YYYY-MM-DD)")
    history.add_argument("--end", help="last date inclusive (YYYY-MM-DD)")
    history.add_argument("--chart", type=Path, help="write an individual-reservoir SVG chart")

    args = parser.parse_args()

    with connect_db(args.db) as db:
        ensure_schema(db)
        if args.command == "history":
            reservoir = db.execute(
                """SELECT reservoir_id, source_name FROM reservoirs
                   WHERE lower(lake_url_name)=lower(?)""",
                (args.reservoir,),
            ).fetchone()
            if not reservoir:
                print(f"Reservoir slug not found: {args.reservoir!r}", file=sys.stderr)
                return 1
            try:
                if args.start:
                    date.fromisoformat(args.start)
                if args.end:
                    date.fromisoformat(args.end)
                if args.start and args.end and args.start > args.end:
                    raise ValueError("--start must be on or before --end")
            except ValueError as exc:
                parser.error(str(exc))
            clauses = ["reservoir_id=?"]
            params: list[object] = [reservoir["reservoir_id"]]
            if args.start:
                clauses.append("observation_date>=?")
                params.append(args.start)
            if args.end:
                clauses.append("observation_date<=?")
                params.append(args.end)
            sql = """SELECT observation_date, water_level_feet, surface_area_acres,
                            reservoir_storage_acre_feet, conservation_storage_acre_feet,
                            percent_full
                     FROM reservoir_daily_observations WHERE """ + " AND ".join(clauses)
            sql += " ORDER BY observation_date DESC"
            if args.limit:
                sql += " LIMIT ?"
                params.append(max(1, args.limit))
            rows = list(reversed(db.execute(sql, params).fetchall()))
            print(f"{reservoir['source_name']} daily history")
            print("Date        Level(ft)  Area(ac)  Storage(ac-ft)  Conservation(ac-ft)  Full(%)")
            for row in reversed(rows):
                print(
                    f"{row['observation_date']}  "
                    f"{row['water_level_feet'] if row['water_level_feet'] is not None else '-':>9}  "
                    f"{row['surface_area_acres'] if row['surface_area_acres'] is not None else '-':>8}  "
                    f"{row['reservoir_storage_acre_feet'] if row['reservoir_storage_acre_feet'] is not None else '-':>14}  "
                    f"{row['conservation_storage_acre_feet'] if row['conservation_storage_acre_feet'] is not None else '-':>19}  "
                    f"{row['percent_full'] if row['percent_full'] is not None else '-':>7}"
                )
            if not rows:
                print("No daily observations match the requested date range.")
                return 1 if args.chart else 0
            if args.chart:
                write_svg_chart(
                    f"{reservoir['source_name']} daily reservoir history",
                    rows,
                    [
                        ("Reservoir storage (acre-ft)", [
                            ("Total storage", "reservoir_storage_acre_feet", "#2563eb"),
                            ("Conservation storage", "conservation_storage_acre_feet", "#16a34a"),
                        ]),
                        ("Water level (ft)", [
                            ("Water level", "water_level_feet", "#7c3aed"),
                        ]),
                        ("Surface area (acres)", [
                            ("Surface area", "surface_area_acres", "#ea580c"),
                        ]),
                        ("Percent full", [
                            ("Percent full", "percent_full", "#0891b2"),
                        ]),
                    ],
                    args.chart,
                )
                print(f"SVG chart written to {args.chart}")
            return 0

        # Refresh catalog metadata independently before resolving or enumerating lakes.
        try:
            added, updated = sync_catalog(db, args.timeout)
            print(f"Reservoir catalog: {added} added; {updated} updated.")
        except (RuntimeError, sqlite3.Error, ValueError) as exc:
            print(f"Reservoir catalog refresh failed: {exc}", file=sys.stderr)
            return 1

        dataset = (
            "period-of-record" if args.period_of_record else
            "one-year" if args.one_year else "30-day"
        )
        if args.all:
            _, failed = fetch_and_import_all(db, dataset, args.timeout)
            return 1 if failed else 0

        reservoir = db.execute(
            "SELECT reservoir_id, lake_url_name FROM reservoirs WHERE lower(lake_url_name)=lower(?)",
            (args.reservoir,),
        ).fetchone()
        if not reservoir:
            print(f"Reservoir slug not found: {args.reservoir!r}", file=sys.stderr)
            return 1
        return fetch_and_import_reservoir(
            db, reservoir["reservoir_id"], reservoir["lake_url_name"],
            dataset, args.timeout,
        )


if __name__ == "__main__":
    raise SystemExit(main())
