#!/usr/bin/env python3
"""Collect Texas reservoir instantaneous readings into a local SQLite database.

The collector uses only the Python standard library. It stores reservoir
metadata, timestamped observations, the complete source properties JSON, and
fetch-run status. Re-running a fetch is safe: observations are unique by
(reservoir, source timestamp).

Examples:
  python texas_reservoirs.py init
  python texas_reservoirs.py fetch
  python texas_reservoirs.py list
  python texas_reservoirs.py show amistad
  python texas_reservoirs.py history amistad --limit 20
  python texas_reservoirs.py --db data/reservoirs.sqlite3 fetch
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_URL = "https://www.waterdatafortexas.org/reservoirs/api/instantaneous"
DEFAULT_DB = Path(__file__).resolve().parent / "data" / "texas_reservoirs.sqlite3"
USER_AGENT = "water_data_tx/1.0 (+https://github.com/jmcausey/water_data_tx)"
NUMERIC_FIELDS = (
    "water_level",
    "flood_height_percent",
    "flood_pool_height",
    "water_level_into_flood_pool",
    "conservation_pool_elevation",
    "water_level_above_conservation_pool",
    "dead_pool_elevation",
    "dam_height_above_conservation_pool",
)

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS reservoirs (
    reservoir_id INTEGER PRIMARY KEY,
    source_name TEXT NOT NULL,
    lake_condensed_name TEXT,
    lake_full_name TEXT,
    lake_short_name TEXT,
    lake_url_name TEXT NOT NULL UNIQUE,
    longitude REAL,
    latitude REAL,
    vertical_datum TEXT,
    first_seen_utc TEXT NOT NULL,
    last_seen_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    observation_id INTEGER PRIMARY KEY,
    reservoir_id INTEGER NOT NULL REFERENCES reservoirs(reservoir_id) ON DELETE CASCADE,
    observed_at TEXT NOT NULL,
    fetched_at_utc TEXT NOT NULL,
    water_level REAL,
    flood_height_percent REAL,
    flood_pool_height REAL,
    water_level_into_flood_pool REAL,
    conservation_pool_elevation REAL,
    water_level_above_conservation_pool REAL,
    dead_pool_elevation REAL,
    dam_height_above_conservation_pool REAL,
    properties_json TEXT NOT NULL,
    UNIQUE (reservoir_id, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_observations_observed_at ON observations(observed_at);
CREATE INDEX IF NOT EXISTS idx_observations_reservoir_time
    ON observations(reservoir_id, observed_at DESC);
CREATE TABLE IF NOT EXISTS fetch_runs (
    fetch_id INTEGER PRIMARY KEY,
    started_at_utc TEXT NOT NULL,
    completed_at_utc TEXT,
    source_url TEXT NOT NULL,
    feature_count INTEGER NOT NULL DEFAULT 0,
    inserted_observations INTEGER NOT NULL DEFAULT 0,
    updated_observations INTEGER NOT NULL DEFAULT 0,
    skipped_features INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    error TEXT
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    return db


def fetch_geojson(timeout: int = 30) -> dict[str, Any]:
    request = Request(
        API_URL,
        headers={"Accept": "application/geo+json, application/json",
                 "User-Agent": USER_AGENT},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError,
            json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unable to fetch valid GeoJSON from {API_URL}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
        raise RuntimeError("API response is not a GeoJSON FeatureCollection")
    if not isinstance(payload.get("features"), list):
        raise RuntimeError("GeoJSON response has no valid features array")
    return payload


def as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def import_features(db: sqlite3.Connection, features: list[dict[str, Any]],
                    fetched_at: str) -> tuple[int, int, int]:
    inserted = updated = skipped = 0
    with db:
        for feature in features:
            if not isinstance(feature, dict) or feature.get("type") != "Feature":
                skipped += 1
                continue
            props = feature.get("properties") or {}
            if not isinstance(props, dict):
                skipped += 1
                continue
            name = feature.get("name") or props.get("lake_condensed_name")
            slug = props.get("lake_url_name")
            if not name or not slug:
                skipped += 1
                continue

            geometry = feature.get("geometry") or {}
            coords = geometry.get("coordinates") or []
            lon = lat = None
            if geometry.get("type") == "Point" and len(coords) >= 2:
                lon, lat = as_float(coords[0]), as_float(coords[1])

            row = db.execute(
                """INSERT INTO reservoirs (
                    source_name, lake_condensed_name, lake_full_name,
                    lake_short_name, lake_url_name, longitude, latitude,
                    vertical_datum, first_seen_utc, last_seen_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lake_url_name) DO UPDATE SET
                    source_name=excluded.source_name,
                    lake_condensed_name=excluded.lake_condensed_name,
                    lake_full_name=excluded.lake_full_name,
                    lake_short_name=excluded.lake_short_name,
                    longitude=excluded.longitude, latitude=excluded.latitude,
                    vertical_datum=excluded.vertical_datum,
                    last_seen_utc=excluded.last_seen_utc
                RETURNING reservoir_id""",
                (str(name), props.get("lake_condensed_name"),
                 props.get("lake_full_name"), props.get("lake_short_name"),
                 str(slug), lon, lat, props.get("vertical_datum"),
                 fetched_at, fetched_at),
            ).fetchone()
            reservoir_id = row["reservoir_id"]
            observed_at = str(props.get("timestamp") or fetched_at)
            values = [as_float(props.get(field)) for field in NUMERIC_FIELDS]
            exists = db.execute(
                "SELECT 1 FROM observations WHERE reservoir_id=? AND observed_at=?",
                (reservoir_id, observed_at),
            ).fetchone()

            db.execute(
                """INSERT INTO observations (
                    reservoir_id, observed_at, fetched_at_utc, water_level,
                    flood_height_percent, flood_pool_height,
                    water_level_into_flood_pool, conservation_pool_elevation,
                    water_level_above_conservation_pool, dead_pool_elevation,
                    dam_height_above_conservation_pool, properties_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(reservoir_id, observed_at) DO UPDATE SET
                    fetched_at_utc=excluded.fetched_at_utc,
                    water_level=excluded.water_level,
                    flood_height_percent=excluded.flood_height_percent,
                    flood_pool_height=excluded.flood_pool_height,
                    water_level_into_flood_pool=excluded.water_level_into_flood_pool,
                    conservation_pool_elevation=excluded.conservation_pool_elevation,
                    water_level_above_conservation_pool=excluded.water_level_above_conservation_pool,
                    dead_pool_elevation=excluded.dead_pool_elevation,
                    dam_height_above_conservation_pool=excluded.dam_height_above_conservation_pool,
                    properties_json=excluded.properties_json""",
                (reservoir_id, observed_at, fetched_at, *values,
                 json.dumps(props, separators=(",", ":"), ensure_ascii=False)),
            )
            if exists:
                updated += 1
            else:
                inserted += 1
    return inserted, updated, skipped


def do_fetch(db: sqlite3.Connection, timeout: int) -> int:
    started = utc_now()
    cur = db.execute(
        "INSERT INTO fetch_runs (started_at_utc, source_url, status) VALUES (?, ?, 'running')",
        (started, API_URL),
    )
    fetch_id = cur.lastrowid
    db.commit()
    try:
        features = fetch_geojson(timeout)["features"]
        inserted, updated, skipped = import_features(db, features, utc_now())
        with db:
            db.execute(
                """UPDATE fetch_runs SET completed_at_utc=?, feature_count=?,
                   inserted_observations=?, updated_observations=?,
                   skipped_features=?, status='success' WHERE fetch_id=?""",
                (utc_now(), len(features) - skipped, inserted, updated, skipped, fetch_id),
            )
        print(f"Fetch complete: {len(features) - skipped} reservoirs; "
              f"{inserted} new observations; {updated} refreshed; {skipped} skipped.")
        return 0
    except Exception as exc:
        with db:
            db.execute(
                "UPDATE fetch_runs SET completed_at_utc=?, status='error', error=? WHERE fetch_id=?",
                (utc_now(), str(exc), fetch_id),
            )
        print(f"Fetch failed: {exc}", file=sys.stderr)
        return 1


def command_list(db: sqlite3.Connection) -> None:
    rows = db.execute(
        """SELECT r.source_name, r.lake_url_name, r.latitude, r.longitude,
                  o.water_level, o.observed_at
           FROM reservoirs r LEFT JOIN observations o ON o.observation_id=(
             SELECT o2.observation_id FROM observations o2
             WHERE o2.reservoir_id=r.reservoir_id
             ORDER BY o2.observed_at DESC, o2.observation_id DESC LIMIT 1)
           ORDER BY r.source_name COLLATE NOCASE"""
    )
    print(f"{'Reservoir':28} {'Water level':>12} {'Observed':24} {'Latitude':>10} {'Longitude':>11}")
    for row in rows:
        level = f"{row['water_level']:.2f}" if row["water_level"] is not None else "-"
        print(f"{row['source_name'][:28]:28} {level:>12} "
              f"{(row['observed_at'] or '-')[:24]:24} "
              f"{str(row['latitude'] if row['latitude'] is not None else '-'):>10} "
              f"{str(row['longitude'] if row['longitude'] is not None else '-'):>11}")


def find_reservoir(db: sqlite3.Connection, term: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT * FROM reservoirs WHERE lower(lake_url_name)=lower(?)
           OR lower(source_name)=lower(?) OR lower(lake_full_name)=lower(?) LIMIT 1""",
        (term, term, term),
    ).fetchone()


def command_show(db: sqlite3.Connection, term: str) -> None:
    reservoir = find_reservoir(db, term)
    if not reservoir:
        raise SystemExit(f"Reservoir not found: {term!r}. Run 'list' first.")
    print(f"{reservoir['source_name']} ({reservoir['lake_full_name'] or reservoir['lake_url_name']})")
    print(f"Coordinates: {reservoir['latitude']}, {reservoir['longitude']}")
    row = db.execute(
        "SELECT * FROM observations WHERE reservoir_id=? ORDER BY observed_at DESC LIMIT 1",
        (reservoir["reservoir_id"],),
    ).fetchone()
    if row is None:
        print("No observations stored.")
        return
    print(f"Observed: {row['observed_at']} (fetched {row['fetched_at_utc']})")
    for field in NUMERIC_FIELDS:
        print(f"{field}: {row[field]}")
    print("Source properties:")
    print(json.dumps(json.loads(row["properties_json"]), indent=2, ensure_ascii=False))


def command_history(db: sqlite3.Connection, term: str, limit: int) -> None:
    reservoir = find_reservoir(db, term)
    if not reservoir:
        raise SystemExit(f"Reservoir not found: {term!r}. Run 'list' first.")
    rows = db.execute(
        """SELECT observed_at, water_level, flood_height_percent,
                  water_level_above_conservation_pool
           FROM observations WHERE reservoir_id=? ORDER BY observed_at DESC LIMIT ?""",
        (reservoir["reservoir_id"], limit),
    )
    print(f"{reservoir['source_name']} history (newest first)")
    for row in rows:
        print(f"{row['observed_at']}  water_level={row['water_level']}  "
              f"flood_height_percent={row['flood_height_percent']}  "
              f"above_conservation_pool={row['water_level_above_conservation_pool']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help=f"SQLite database path (default: {DEFAULT_DB})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create the SQLite schema")
    fetch = sub.add_parser("fetch", help="fetch current readings and store them")
    fetch.add_argument("--timeout", type=int, default=30)
    sub.add_parser("list", help="list reservoirs and their latest readings")
    show = sub.add_parser("show", help="show latest details for a reservoir")
    show.add_argument("reservoir")
    history = sub.add_parser("history", help="show stored readings for a reservoir")
    history.add_argument("reservoir")
    history.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    with connect_db(args.db) as db:
        if args.command == "init":
            print(f"Database initialized: {args.db}")
        elif args.command == "fetch":
            return do_fetch(db, args.timeout)
        elif args.command == "list":
            command_list(db)
        elif args.command == "show":
            command_show(db, args.reservoir)
        elif args.command == "history":
            command_history(db, args.reservoir, max(1, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
