#!/usr/bin/env python3
"""Compare one reservoir's daily history with statewide reservoir storage."""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from datetime import date
from pathlib import Path

from individual_history import ensure_schema as ensure_individual_schema
from statewide_history import ensure_schema as ensure_statewide_schema
from texas_reservoirs import DEFAULT_DB, connect_db


def ensure_schema(db: sqlite3.Connection) -> None:
    ensure_individual_schema(db)
    ensure_statewide_schema(db)


def search_reservoirs(db: sqlite3.Connection, term: str) -> list[sqlite3.Row]:
    """Find catalog entries by partial display name, full name, or TWDB slug."""
    pattern = f"%{term.strip()}%"
    return db.execute(
        """SELECT reservoir_id, source_name, lake_full_name, lake_url_name
           FROM reservoirs
           WHERE lower(source_name) LIKE lower(?)
              OR lower(coalesce(lake_full_name, '')) LIKE lower(?)
              OR lower(lake_url_name) LIKE lower(?)
           ORDER BY source_name COLLATE NOCASE""",
        (pattern, pattern, pattern),
    ).fetchall()


def resolve_reservoir(db: sqlite3.Connection, term: str) -> sqlite3.Row:
    """Resolve an exact name/slug, or an unambiguous partial match."""
    value = term.strip()
    if not value:
        raise ValueError("Reservoir name or slug cannot be empty")
    exact = db.execute(
        """SELECT * FROM reservoirs
           WHERE lower(lake_url_name)=lower(?)
              OR lower(source_name)=lower(?)
              OR lower(coalesce(lake_full_name, ''))=lower(?)
           ORDER BY CASE WHEN lower(lake_url_name)=lower(?) THEN 0 ELSE 1 END
           LIMIT 2""",
        (value, value, value, value),
    ).fetchall()
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError(f"More than one reservoir matches {term!r}; use its TWDB slug")

    matches = search_reservoirs(db, value)
    if not matches:
        raise ValueError(
            f"No reservoir matches {term!r}. Try "
            f"'python3 unified_report.py search {term!r}'"
        )
    if len(matches) > 1:
        choices = ", ".join(
            f"{row['source_name']} ({row['lake_url_name']})" for row in matches
        )
        raise ValueError(
            f"'{term}' is ambiguous. Matches: {choices}. "
            "Run the search command and use the exact TWDB slug."
        )
    slug = matches[0]["lake_url_name"]
    return db.execute(
        "SELECT * FROM reservoirs WHERE lake_url_name=?", (slug,)
    ).fetchone()


def comparison_rows(
    db: sqlite3.Connection,
    reservoir_slug: str,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int | None = 30,
) -> tuple[str, list[sqlite3.Row]]:
    reservoir = resolve_reservoir(db, reservoir_slug)

    clauses = ["d.reservoir_id=?"]
    params: list[object] = [reservoir["reservoir_id"]]
    if start_date:
        clauses.append("d.observation_date>=?")
        params.append(date.fromisoformat(start_date).isoformat())
    if end_date:
        clauses.append("d.observation_date<=?")
        params.append(date.fromisoformat(end_date).isoformat())
    where = " AND ".join(clauses)
    sql = f"""
        SELECT d.observation_date,
               d.water_level_feet,
               d.surface_area_acres,
               d.reservoir_storage_acre_feet AS lake_storage_acre_feet,
               d.conservation_storage_acre_feet AS lake_conservation_storage_acre_feet,
               d.percent_full AS lake_percent_full,
               s.reservoir_storage_acre_feet AS statewide_storage_acre_feet,
               s.conservation_storage_acre_feet AS statewide_conservation_storage_acre_feet,
               s.percent_full AS statewide_percent_full,
               CASE WHEN s.reservoir_storage_acre_feet > 0
                    THEN 100.0 * d.reservoir_storage_acre_feet /
                         s.reservoir_storage_acre_feet
                    ELSE NULL END AS lake_share_of_statewide_percent
        FROM reservoir_daily_observations d
        LEFT JOIN statewide_daily_observations s
          ON s.observation_date=d.observation_date
        WHERE {where}
        ORDER BY d.observation_date DESC
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, limit))
    rows = db.execute(sql, params).fetchall()
    return reservoir["source_name"], list(reversed(rows))


def fmt(value: object, digits: int = 1) -> str:
    if value is None:
        return "-"
    if isinstance(value, (int, float)):
        return f"{value:,.{digits}f}"
    return str(value)


def print_report(name: str, rows: list[sqlite3.Row]) -> None:
    print(f"{name}: daily lake vs statewide comparison")
    if not rows:
        print("No daily observations match the requested date range.")
        return
    print(
        "Date        Level(ft)  Lake storage(ac-ft)  Lake full(%)  "
        "State storage(ac-ft)  State full(%)  Lake share(%)"
    )
    for row in rows:
        print(
            f"{row['observation_date']}  "
            f"{fmt(row['water_level_feet'], 2):>9}  "
            f"{fmt(row['lake_storage_acre_feet'], 0):>19}  "
            f"{fmt(row['lake_percent_full'], 1):>12}  "
            f"{fmt(row['statewide_storage_acre_feet'], 0):>20}  "
            f"{fmt(row['statewide_percent_full'], 1):>13}  "
            f"{fmt(row['lake_share_of_statewide_percent'], 3):>13}"
        )

    first, last = rows[0], rows[-1]
    print("\nChange across displayed dates (last minus first):")
    for label, key, digits in (
        ("Lake water level (ft)", "water_level_feet", 2),
        ("Lake storage (acre-ft)", "lake_storage_acre_feet", 0),
        ("Lake full (%)", "lake_percent_full", 2),
        ("Statewide storage (acre-ft)", "statewide_storage_acre_feet", 0),
        ("Statewide full (%)", "statewide_percent_full", 2),
    ):
        a, b = first[key], last[key]
        delta = None if a is None or b is None else b - a
        print(f"  {label}: {fmt(delta, digits)}")


def write_csv(rows: list[sqlite3.Row]) -> None:
    if not rows:
        return
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(dict(row) for row in rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help=f"SQLite database path (default: {DEFAULT_DB})")
    sub = parser.add_subparsers(dest="command", required=True)
    compare = sub.add_parser("compare", help="compare a lake's daily history with statewide trends")
    compare.add_argument("reservoir", help="lake name or TWDB URL slug, e.g. Cedar Creek Lake or amistad")
    compare.add_argument("--start", help="first date inclusive (YYYY-MM-DD)")
    compare.add_argument("--end", help="last date inclusive (YYYY-MM-DD)")
    compare.add_argument("--limit", type=int, default=30,
                         help="maximum daily rows (default: 30; use 0 for all dates in range)")
    compare.add_argument("--format", choices=("table", "csv"), default="table")
    search = sub.add_parser("search", help="search the local reservoir catalog by partial name or slug")
    search.add_argument("term", help="part of a lake name or TWDB URL slug")
    args = parser.parse_args()

    try:
        with connect_db(args.db) as db:
            ensure_schema(db)
            if args.command == "search":
                matches = search_reservoirs(db, args.term)
                if not matches:
                    print(f"No reservoirs match {args.term!r}. Run 'python3 texas_reservoirs.py fetch' to refresh the catalog.")
                    return 1
                print(f"{'Lake':32} {'TWDB slug':28} {'Full name'}")
                for row in matches:
                    print(f"{row['source_name'][:32]:32} {row['lake_url_name'][:28]:28} {row['lake_full_name'] or '-'}")
                return 0
            if args.start:
                date.fromisoformat(args.start)
            if args.end:
                date.fromisoformat(args.end)
            if args.start and args.end and args.start > args.end:
                raise ValueError("--start must be on or before --end")
            name, rows = comparison_rows(
                db, args.reservoir, args.start, args.end,
                None if args.limit == 0 else args.limit,
            )
            if args.format == "csv":
                write_csv(rows)
            else:
                print_report(name, rows)
    except (ValueError, sqlite3.Error) as exc:
        print(f"Report failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
