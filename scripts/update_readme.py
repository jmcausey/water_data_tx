#!/usr/bin/env python3
"""Build the live statewide and per-reservoir data snapshot at the top of README."""
from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from individual_history import (  # noqa: E402
    SourceUnavailableError,
    ensure_schema as ensure_individual_schema,
    download_csv as download_individual_csv,
    import_csv_text as import_individual_csv_text,
)
from reservoir_catalog import sync_catalog  # noqa: E402
from statewide_history import (  # noqa: E402
    download_csv as download_statewide_csv,
    ensure_schema as ensure_statewide_schema,
    import_csv_text as import_statewide_csv_text,
)
from texas_reservoirs import connect_db  # noqa: E402

BEGIN = "<!-- BEGIN AUTO-GENERATED DATA SNAPSHOT -->"
END = "<!-- END AUTO-GENERATED DATA SNAPSHOT -->"


def markdown_number(value: object, decimals: int = 0) -> str:
    if value is None:
        return "—"
    number = float(value)
    return f"{number:,.{decimals}f}"


def safe_cell(value: object) -> str:
    return str(value or "—").replace("|", "\\|").replace("\n", " ")


def load_snapshot(db: sqlite3.Connection) -> tuple[sqlite3.Row, list[sqlite3.Row]]:
    statewide = db.execute(
        """SELECT COUNT(*) AS days, MIN(observation_date) AS first_day,
                  MAX(observation_date) AS last_day
           FROM statewide_daily_observations"""
    ).fetchone()
    latest_statewide = db.execute(
        """SELECT * FROM statewide_daily_observations
           ORDER BY observation_date DESC LIMIT 1"""
    ).fetchone()
    if latest_statewide is None:
        raise RuntimeError("Statewide import completed but produced no observations")

    reservoirs = db.execute(
        """SELECT r.source_name, r.lake_full_name, r.lake_url_name,
                  COUNT(d.observation_date) AS days,
                  MIN(d.observation_date) AS first_day,
                  MAX(d.observation_date) AS last_day,
                  latest.water_level_feet,
                  latest.reservoir_storage_acre_feet,
                  latest.percent_full
           FROM reservoirs r
           LEFT JOIN reservoir_daily_observations d
             ON d.reservoir_id=r.reservoir_id
           LEFT JOIN reservoir_daily_observations latest
             ON latest.reservoir_id=r.reservoir_id
            AND latest.observation_date=(
                SELECT MAX(d2.observation_date)
                FROM reservoir_daily_observations d2
                WHERE d2.reservoir_id=r.reservoir_id
            )
           GROUP BY r.reservoir_id
           ORDER BY r.source_name COLLATE NOCASE"""
    ).fetchall()
    return latest_statewide, reservoirs


def build_markdown(
    latest_statewide: sqlite3.Row,
    statewide_days: int,
    statewide_first: str,
    statewide_last: str,
    reservoirs: list[sqlite3.Row],
    statuses: dict[str, tuple[str, str]],
) -> str:
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"> **Data snapshot updated:** {generated}",
        "",
        "## Statewide daily reservoir conditions",
        "",
        f"- **Daily records:** {statewide_days:,}",
        f"- **Historical coverage:** {statewide_first} to {statewide_last}",
        (
            f"- **Latest ({latest_statewide['observation_date']}):** "
            f"{latest_statewide['percent_full']:.1f}% full; "
            f"storage {int(latest_statewide['reservoir_storage_acre_feet']):,} acre-ft; "
            f"conservation storage "
            f"{int(latest_statewide['conservation_storage_acre_feet']):,} acre-ft"
        ),
        "",
        "## Individual-reservoir latest data and historical coverage",
        "",
        "Each row reflects the latest available daily record in the TWDB "
        "period-of-record feed fetched for this update. Coverage counts "
        "calendar dates with records in that feed.",
        "",
        "| Reservoir | Latest date | Level (ft) | Storage (acre-ft) | Full | Historical coverage | Daily records | Feed |",
        "| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |",
    ]
    unavailable = errors = 0
    for row in reservoirs:
        slug = row["lake_url_name"]
        status, _detail = statuses.get(slug, ("not fetched", ""))
        if status == "404":
            unavailable += 1
        elif status == "error":
            errors += 1
        coverage = (
            f"{row['first_day']} to {row['last_day']}"
            if row["first_day"] else "—"
        )
        feed = {"ok": "OK", "404": "No feed (404)", "error": "Fetch error"}.get(
            status, status
        )
        lines.append(
            f"| {safe_cell(row['source_name'])} "
            f"| {row['last_day'] or '—'} "
            f"| {markdown_number(row['water_level_feet'], 2)} "
            f"| {markdown_number(row['reservoir_storage_acre_feet'])} "
            f"| {markdown_number(row['percent_full'], 1)} "
            f"| {coverage} "
            f"| {row['days']:,} "
            f"| {feed} |"
        )
    lines.extend([
        "",
        (
            f"**Feed results:** {len(reservoirs) - unavailable - errors} successful; "
            f"{unavailable} unavailable (HTTP 404); {errors} fetch or parse errors."
        ),
        "",
        "TWDB daily values may be provisional or revised. A missing feed or "
        "measurement is shown as unavailable rather than interpreted as zero.",
    ])
    if errors:
        lines.extend(["", "**Feeds with errors:**"])
        for slug, (status, detail) in sorted(statuses.items()):
            if status == "error":
                lines.append(f"- `{slug}`: {safe_cell(detail)}")
    return "\n".join(lines)


def replace_snapshot(readme: Path, generated: str) -> None:
    content = readme.read_text(encoding="utf-8")
    if content.count(BEGIN) != 1 or content.count(END) != 1:
        raise RuntimeError(
            f"README must contain exactly one {BEGIN!r} and one {END!r} marker"
        )
    before, remainder = content.split(BEGIN, 1)
    _old, after = remainder.split(END, 1)
    readme.write_text(
        before + BEGIN + "\n\n" + generated + "\n\n" + END + after,
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--readme", type=Path, default=ROOT / "README.md",
        help="README file to update",
    )
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument(
        "--delay", type=float, default=0.2,
        help="seconds to pause between individual-reservoir requests",
    )
    args = parser.parse_args()
    if args.timeout < 1 or args.delay < 0:
        parser.error("--timeout must be positive and --delay cannot be negative")

    statuses: dict[str, tuple[str, str]] = {}
    try:
        with tempfile.TemporaryDirectory(prefix="water-data-readme-") as temp_dir:
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            with connect_db(db_path) as db:
                added, updated = sync_catalog(db, args.timeout)
                print(f"Catalog loaded: {added} added, {updated} updated.")
                ensure_statewide_schema(db)
                ensure_individual_schema(db)

                statewide_text = download_statewide_csv("period-of-record", args.timeout)
                read, inserted, refreshed = import_statewide_csv_text(
                    db, statewide_text, "period-of-record"
                )
                print(
                    f"Statewide history: {read:,} records "
                    f"({inserted:,} inserted, {refreshed:,} refreshed)."
                )

                catalog = db.execute(
                    "SELECT reservoir_id, lake_url_name FROM reservoirs "
                    "ORDER BY lake_url_name"
                ).fetchall()
                for index, reservoir in enumerate(catalog, start=1):
                    slug = reservoir["lake_url_name"]
                    try:
                        csv_text = download_individual_csv(
                            slug, "period-of-record", timeout=args.timeout
                        )
                        count, inserted, refreshed = import_individual_csv_text(
                            db, reservoir["reservoir_id"], csv_text, "period-of-record"
                        )
                        statuses[slug] = ("ok", "")
                        print(
                            f"[{index}/{len(catalog)}] {slug}: {count:,} records "
                            f"({inserted:,} inserted, {refreshed:,} refreshed)"
                        )
                    except SourceUnavailableError as exc:
                        statuses[slug] = ("404", str(exc))
                        print(f"[{index}/{len(catalog)}] {slug}: no feed (404)")
                    except (RuntimeError, sqlite3.Error, ValueError) as exc:
                        statuses[slug] = ("error", str(exc))
                        print(f"[{index}/{len(catalog)}] {slug}: ERROR: {exc}", file=sys.stderr)
                    if args.delay and index < len(catalog):
                        import time
                        time.sleep(args.delay)

                latest_statewide, reservoirs = load_snapshot(db)
                statewide = db.execute(
                    """SELECT COUNT(*) AS days, MIN(observation_date) AS first_day,
                              MAX(observation_date) AS last_day
                       FROM statewide_daily_observations"""
                ).fetchone()
                generated = build_markdown(
                    latest_statewide, statewide["days"], statewide["first_day"],
                    statewide["last_day"], reservoirs, statuses,
                )

        replace_snapshot(args.readme, generated)
        print(
            f"README snapshot updated: {len(reservoirs)} reservoirs; "
            f"{sum(1 for value in statuses.values() if value[0] == 'ok')} successful; "
            f"{sum(1 for value in statuses.values() if value[0] == '404')} unavailable; "
            f"{sum(1 for value in statuses.values() if value[0] == 'error')} errors."
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        print(f"README snapshot failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
