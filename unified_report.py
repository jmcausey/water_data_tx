#!/usr/bin/env python3
"""Compare daily lake history with statewide storage and report trends."""
from __future__ import annotations

import argparse
import csv
import html
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

from individual_history import ensure_schema as ensure_individual_schema
from charting import write_svg_chart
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
    return db.execute(
        "SELECT * FROM reservoirs WHERE lake_url_name=?",
        (matches[0]["lake_url_name"],),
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
    sql = f"""
        SELECT d.observation_date, d.water_level_feet, d.surface_area_acres,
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
        WHERE {" AND ".join(clauses)}
        ORDER BY d.observation_date DESC
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, limit))
    return reservoir["source_name"], list(reversed(db.execute(sql, params).fetchall()))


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
            f"{row['observation_date']}  {fmt(row['water_level_feet'], 2):>9}  "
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
        print(f"  {label}: {fmt(None if a is None or b is None else b - a, digits)}")


def _mean(values: list[float | int | None]) -> float | None:
    present = [float(value) for value in values if value is not None]
    return sum(present) / len(present) if present else None


def add_rolling_averages(
    rows: list[sqlite3.Row], windows: tuple[int, ...] = (7, 30)
) -> list[dict[str, object]]:
    """Add trailing calendar-day means; missing measurements are excluded, not zeroed."""
    by_day = {date.fromisoformat(row["observation_date"]): row for row in rows}
    output: list[dict[str, object]] = []
    metrics = (
        "water_level_feet", "lake_storage_acre_feet", "lake_percent_full",
        "statewide_storage_acre_feet", "statewide_percent_full",
    )
    for row in rows:
        day = date.fromisoformat(row["observation_date"])
        item = dict(row)
        for window in windows:
            window_rows = [
                by_day[day - timedelta(days=offset)]
                for offset in range(window)
                if day - timedelta(days=offset) in by_day
            ]
            for metric in metrics:
                values = [entry[metric] for entry in window_rows]
                item[f"{metric}_{window}d_avg"] = _mean(values)
                item[f"{metric}_{window}d_count"] = sum(v is not None for v in values)
        output.append(item)
    return output


def _period_delta(
    current: list[dict[str, object]],
    previous: list[dict[str, object]],
    key: str,
) -> tuple[float | None, float | None, float | None]:
    current_values = [r[key] for r in current if r[key] is not None]
    previous_values = [r[key] for r in previous if r[key] is not None]
    if not current_values or not previous_values:
        return None, None, None
    current_change = float(current_values[-1]) - float(current_values[0])
    previous_change = float(previous_values[-1]) - float(previous_values[0])
    difference = current_change - previous_change
    return current_change, previous_change, difference


def build_trend_report(
    db: sqlite3.Connection,
    reservoir: str,
    days: int = 30,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[str, list[dict[str, object]], list[dict[str, object]]]:
    """Return selected daily rows with averages and the preceding equal-length period."""
    if days < 1:
        raise ValueError("--days must be at least 1")
    resolved = resolve_reservoir(db, reservoir)
    latest = db.execute(
        "SELECT MAX(observation_date) FROM reservoir_daily_observations WHERE reservoir_id=?",
        (resolved["reservoir_id"],),
    ).fetchone()[0]
    if latest is None:
        raise ValueError(f"No daily observations stored for {resolved['source_name']!r}")
    if start_date:
        start = date.fromisoformat(start_date)
    else:
        end_for_default = date.fromisoformat(end_date) if end_date else date.fromisoformat(latest)
        start = end_for_default - timedelta(days=days - 1)
    if end_date:
        end = date.fromisoformat(end_date)
    elif start_date:
        end = date.fromisoformat(
            latest
        )
    else:
        end = end_for_default
    if start > end:
        raise ValueError("--start must be on or before --end")

    span = (end - start).days + 1
    previous_start = start - timedelta(days=span)
    name, all_rows = comparison_rows(db, reservoir, previous_start.isoformat(), end.isoformat(), None)
    enriched = add_rolling_averages(all_rows)
    current = [r for r in enriched if start <= date.fromisoformat(str(r["observation_date"])) <= end]
    previous = [r for r in enriched if previous_start <= date.fromisoformat(str(r["observation_date"])) < start]
    return name, current, previous


def print_trend_report(
    name: str, current: list[dict[str, object]], previous: list[dict[str, object]]
) -> None:
    print(f"{name}: reservoir and statewide trends")
    if not current:
        print("No daily observations match the requested date range.")
        return
    first, last = current[0], current[-1]
    print(f"Period: {first['observation_date']} through {last['observation_date']} ({len(current)} lake observations)")
    print("\nPeriod change (last minus first):")
    for label, key, digits in (
        ("Lake water level (ft)", "water_level_feet", 2),
        ("Lake storage (acre-ft)", "lake_storage_acre_feet", 0),
        ("Lake full (percentage points)", "lake_percent_full", 2),
        ("Statewide storage (acre-ft)", "statewide_storage_acre_feet", 0),
        ("Statewide full (percentage points)", "statewide_percent_full", 2),
    ):
        a, b = first[key], last[key]
        delta = None if a is None or b is None else float(b) - float(a)
        print(f"  {label}: {fmt(delta, digits)}")
    print("\nStorage movement versus preceding equal-length period:")
    for label, key in (
        ("Lake storage", "lake_storage_acre_feet"),
        ("Statewide storage", "statewide_storage_acre_feet"),
    ):
        current_change, previous_change, difference = _period_delta(current, previous, key)
        print(f"  {label} change in current period: {fmt(current_change, 0)} acre-ft")
        print(f"  {label} change in previous period: {fmt(previous_change, 0)} acre-ft")
        pct = (
            None if difference is None or previous_change in (None, 0)
            else 100.0 * difference / abs(previous_change)
        )
        suffix = "" if pct is None else f" ({pct:+.1f}% of prior change magnitude)"
        print(f"  Difference between period changes: {fmt(difference, 0)} acre-ft{suffix}")
    print("\nDaily trend (averages use trailing calendar days; * means fewer than window days available):")
    print("Date        Lake storage   7d avg       30d avg      Lake level  State storage   State 7d avg")
    for row in current:
        avg7 = fmt(row["lake_storage_acre_feet_7d_avg"], 0)
        avg30 = fmt(row["lake_storage_acre_feet_30d_avg"], 0)
        if row["lake_storage_acre_feet_7d_count"] < 7:
            avg7 += "*"
        if row["lake_storage_acre_feet_30d_count"] < 30:
            avg30 += "*"
        state7 = fmt(row["statewide_storage_acre_feet_7d_avg"], 0)
        if row["statewide_storage_acre_feet_7d_count"] < 7:
            state7 += "*"
        print(
            f"{row['observation_date']}  {fmt(row['lake_storage_acre_feet'], 0):>13}  "
            f"{avg7:>11}  {avg30:>12}  {fmt(row['water_level_feet'], 2):>10}  "
            f"{fmt(row['statewide_storage_acre_feet'], 0):>14}  {state7:>12}"
        )



def write_trend_svg(
    name: str, rows: list[dict[str, object]], output: Path
) -> None:
    """Write a multi-panel SVG covering storage, levels, and fullness."""
    write_svg_chart(
        f"{name} reservoir trends",
        rows,
        [
            ("Lake storage (acre-ft)", [
                ("Daily", "lake_storage_acre_feet", "#2563eb"),
                ("7-day average", "lake_storage_acre_feet_7d_avg", "#ea580c"),
                ("30-day average", "lake_storage_acre_feet_30d_avg", "#16a34a"),
            ]),
            ("Statewide reservoir storage (acre-ft)", [
                ("Daily", "statewide_storage_acre_feet", "#2563eb"),
                ("7-day average", "statewide_storage_acre_feet_7d_avg", "#ea580c"),
            ]),
            ("Lake water level (ft)", [
                ("Daily", "water_level_feet", "#7c3aed"),
            ]),
            ("Lake and statewide percent full", [
                ("Lake percent full", "lake_percent_full", "#0891b2"),
                ("Statewide percent full", "statewide_percent_full", "#9333ea"),
            ]),
            ("Lake share of statewide storage (%)", [
                ("Lake share", "lake_share_of_statewide_percent", "#c2410c"),
            ]),
        ],
        output,
        "Source: locally stored TWDB daily observations. Rolling averages use trailing calendar-day observations.",
    )


def write_csv(rows: list[sqlite3.Row] | list[dict[str, object]]) -> None:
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
    compare.add_argument("reservoir", help="lake name or TWDB URL slug")
    compare.add_argument("--start", help="first date inclusive (YYYY-MM-DD)")
    compare.add_argument("--end", help="last date inclusive (YYYY-MM-DD)")
    compare.add_argument("--limit", type=int, default=30,
                         help="maximum daily rows (default: 30; use 0 for all dates in range)")
    compare.add_argument("--format", choices=("table", "csv"), default="table")
    compare.add_argument("--chart", type=Path, help="also write a standalone SVG comparison chart")
    trend = sub.add_parser("trend", help="summarize reservoir trends and rolling averages")
    trend.add_argument("reservoir", help="lake name or TWDB URL slug")
    trend.add_argument("--days", type=int, default=30, help="calendar-day period ending on latest available date (default: 30)")
    trend.add_argument("--start", help="first date inclusive (YYYY-MM-DD)")
    trend.add_argument("--end", help="last date inclusive (YYYY-MM-DD)")
    trend.add_argument("--format", choices=("table", "csv"), default="table")
    trend.add_argument("--chart", type=Path, help="also write a standalone SVG trend chart to this path")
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
            if args.command == "trend":
                if args.start and args.days != 30:
                    raise ValueError("Use either --days or --start/--end, not both")
                if args.start and not args.end:
                    raise ValueError("--end is required when --start is supplied")
                name, current, previous = build_trend_report(
                    db, args.reservoir, args.days, args.start, args.end
                )
                if args.chart:
                    write_trend_svg(name, current, args.chart)
                    print(f"SVG chart written to {args.chart}")
                if args.format == "csv":
                    write_csv(current)
                else:
                    print_trend_report(name, current, previous)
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
            if args.chart:
                if not rows:
                    raise ValueError("Cannot create a comparison chart without observations")
                write_svg_chart(
                    f"{name}: lake vs statewide comparison",
                    rows,
                    [
                        ("Lake and statewide storage (acre-ft)", [
                            ("Lake storage", "lake_storage_acre_feet", "#2563eb"),
                            ("Statewide storage", "statewide_storage_acre_feet", "#16a34a"),
                        ]),
                        ("Lake and statewide percent full", [
                            ("Lake percent full", "lake_percent_full", "#0891b2"),
                            ("Statewide percent full", "statewide_percent_full", "#9333ea"),
                        ]),
                        ("Lake water level (ft)", [
                            ("Water level", "water_level_feet", "#7c3aed"),
                        ]),
                        ("Lake share of statewide storage (%)", [
                            ("Lake share", "lake_share_of_statewide_percent", "#c2410c"),
                        ]),
                    ],
                    args.chart,
                )
                print(f"SVG chart written to {args.chart}")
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
