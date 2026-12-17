#!/usr/bin/env python3
"""Maintain the TWDB reservoir catalog independently of instantaneous readings."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from texas_reservoirs import DEFAULT_DB, USER_AGENT, connect_db

CATALOG_URL = "https://www.waterdatafortexas.org/reservoirs/statewide/recent-conditions.geojson"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slugify(value: str) -> str:
    """Convert TWDB's human-readable short name to its individual-data URL slug."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = value.lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "-", value).strip("-")


def fetch_catalog(timeout: int = 60) -> dict[str, Any]:
    request = Request(CATALOG_URL, headers={
        "Accept": "application/geo+json, application/json",
        "User-Agent": USER_AGENT,
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unable to fetch TWDB reservoir catalog: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise RuntimeError("TWDB catalog response is not a valid GeoJSON FeatureCollection")
    return payload


def catalog_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for feature in payload["features"]:
        if not isinstance(feature, dict):
            continue
        props = feature.get("properties") or {}
        if not isinstance(props, dict):
            continue
        short_name = props.get("short_name")
        full_name = props.get("full_name")
        condensed_name = props.get("condensed_name")
        if not short_name or not full_name:
            continue
        slug = slugify(str(short_name))
        if not slug:
            continue
        if slug in seen and seen[slug] != str(full_name):
            raise RuntimeError(
                f"Catalog slug collision {slug!r}: {seen[slug]!r} and {full_name!r}"
            )
        seen[slug] = str(full_name)
        geometry = feature.get("geometry") or {}
        coords = geometry.get("coordinates") or []
        lon = lat = None
        if geometry.get("type") == "Point" and len(coords) >= 2:
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                pass
        rows.append({
            "source_name": str(short_name),
            "lake_condensed_name": str(condensed_name) if condensed_name else None,
            "lake_full_name": str(full_name),
            "lake_short_name": str(short_name),
            "lake_url_name": slug,
            "longitude": lon,
            "latitude": lat,
        })
    if not rows:
        raise RuntimeError("TWDB catalog contained no usable reservoir records")
    return rows


def sync_catalog(db: sqlite3.Connection, timeout: int = 60) -> tuple[int, int]:
    """Upsert the complete TWDB monitored-reservoir catalog; never delete rows."""
    rows = catalog_rows(fetch_catalog(timeout))
    now = utc_now()
    inserted = updated = 0
    with db:
        for row in rows:
            existing = db.execute(
                "SELECT reservoir_id FROM reservoirs WHERE lake_url_name=?",
                (row["lake_url_name"],),
            ).fetchone()
            db.execute(
                """INSERT INTO reservoirs (
                    source_name, lake_condensed_name, lake_full_name,
                    lake_short_name, lake_url_name, longitude, latitude,
                    vertical_datum, first_seen_utc, last_seen_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(lake_url_name) DO UPDATE SET
                    source_name=excluded.source_name,
                    lake_condensed_name=excluded.lake_condensed_name,
                    lake_full_name=excluded.lake_full_name,
                    lake_short_name=excluded.lake_short_name,
                    longitude=excluded.longitude,
                    latitude=excluded.latitude,
                    last_seen_utc=excluded.last_seen_utc""",
                (row["source_name"], row["lake_condensed_name"], row["lake_full_name"],
                 row["lake_short_name"], row["lake_url_name"], row["longitude"],
                 row["latitude"], now, now),
            )
            if existing:
                updated += 1
            else:
                inserted += 1
    return inserted, updated


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    try:
        with connect_db(args.db) as db:
            inserted, updated = sync_catalog(db, args.timeout)
        print(f"Catalog sync complete: {inserted} added; {updated} updated.")
    except (RuntimeError, sqlite3.Error, ValueError) as exc:
        print(f"Catalog sync failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
