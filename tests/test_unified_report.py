"""Tests for the unified lake/statewide comparison report."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from individual_history import SCHEMA as INDIVIDUAL_SCHEMA
from statewide_history import SCHEMA as STATEWIDE_SCHEMA
from texas_reservoirs import SCHEMA as CORE_SCHEMA
from unified_report import (
    add_rolling_averages, build_trend_report, comparison_rows,
    resolve_reservoir, search_reservoirs, write_trend_svg,
)


class ComparisonReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(CORE_SCHEMA)
        self.db.executescript(INDIVIDUAL_SCHEMA)
        self.db.executescript(STATEWIDE_SCHEMA)
        self.db.execute(
            """INSERT INTO reservoirs (
                source_name, lake_url_name, first_seen_utc, last_seen_utc
            ) VALUES ('Amistad', 'amistad', '2026-01-01', '2026-01-01')"""
        )
        rid = self.db.execute("SELECT reservoir_id FROM reservoirs").fetchone()[0]
        self.db.executemany(
            """INSERT INTO reservoir_daily_observations (
                reservoir_id, observation_date, water_level_feet,
                reservoir_storage_acre_feet, conservation_storage_acre_feet,
                percent_full, first_imported_at_utc, last_fetched_at_utc,
                last_source_dataset
            ) VALUES (?, ?, ?, ?, ?, ?, '2026-01-01', '2026-01-01', 'period-of-record')""",
            [
                (rid, "2026-01-01", 1110.0, 1000000.0, 950000.0, 80.0),
                (rid, "2026-01-02", 1111.0, 1010000.0, 960000.0, 81.0),
            ],
        )
        self.db.executemany(
            """INSERT INTO statewide_daily_observations (
                observation_date, reservoir_storage_acre_feet,
                conservation_storage_acre_feet, percent_full,
                conservation_capacity_acre_feet, first_imported_at_utc,
                last_fetched_at_utc, last_source_dataset
            ) VALUES (?, ?, ?, ?, ?, '2026-01-01', '2026-01-01', 'period-of-record')""",
            [
                ("2026-01-01", 20000000, 18000000, 70.0, 25000000),
                ("2026-01-02", 19900000, 17900000, 69.5, 25000000),
            ],
        )
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()

    def test_joins_by_date_and_returns_chronological_rows(self) -> None:
        name, rows = comparison_rows(self.db, "amistad", limit=30)
        self.assertEqual(name, "Amistad")
        self.assertEqual([r["observation_date"] for r in rows],
                         ["2026-01-01", "2026-01-02"])
        self.assertEqual(rows[1]["statewide_storage_acre_feet"], 19900000)
        self.assertAlmostEqual(rows[0]["lake_share_of_statewide_percent"], 5.0)

    def test_date_range_and_limit(self) -> None:
        _, rows = comparison_rows(
            self.db, "amistad", start_date="2026-01-02", limit=1
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["observation_date"], "2026-01-02")

    def test_missing_statewide_day_is_preserved(self) -> None:
        self.db.execute(
            "DELETE FROM statewide_daily_observations WHERE observation_date='2026-01-02'"
        )
        _, rows = comparison_rows(self.db, "amistad")
        self.assertIsNone(rows[1]["statewide_storage_acre_feet"])
        self.assertIsNone(rows[1]["lake_share_of_statewide_percent"])

    def test_resolves_human_readable_name(self) -> None:
        row = resolve_reservoir(self.db, "amistad")
        self.assertEqual(row["lake_url_name"], "amistad")
        row = resolve_reservoir(self.db, "AMISTAD")
        self.assertEqual(row["source_name"], "Amistad")

    def test_partial_name_search(self) -> None:
        rows = search_reservoirs(self.db, "mist")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lake_url_name"], "amistad")

    def test_rolling_averages_use_calendar_days_and_skip_nulls(self) -> None:
        metrics = (
            "water_level_feet", "lake_storage_acre_feet", "lake_percent_full",
            "statewide_storage_acre_feet", "statewide_percent_full",
        )
        rows = [
            {"observation_date": day, **{
                key: value if key == "lake_storage_acre_feet" else None
                for key in metrics
            }}
            for day, value in (
                ("2026-01-01", 100.0),
                ("2026-01-02", None),
                ("2026-01-04", 160.0),
            )
        ]
        result = add_rolling_averages(rows, windows=(3,))
        self.assertAlmostEqual(result[-1]["lake_storage_acre_feet_3d_avg"], 160.0)
        self.assertEqual(result[-1]["lake_storage_acre_feet_3d_count"], 1)

    def test_trend_report_returns_requested_period_and_prior_period(self) -> None:
        name, current, previous = build_trend_report(
            self.db, "Amistad", start_date="2026-01-02", end_date="2026-01-02"
        )
        self.assertEqual(name, "Amistad")
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["lake_storage_acre_feet"], 1010000.0)
        self.assertEqual(len(previous), 1)
        self.assertEqual(previous[0]["observation_date"], "2026-01-01")


    def test_writes_svg_trend_chart(self) -> None:
        name, current, _ = build_trend_report(self.db, "amistad")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "charts" / "amistad.svg"
            write_trend_svg(name, current, output)
            svg = output.read_text(encoding="utf-8")
        self.assertIn("<svg ", svg)
        self.assertIn("Amistad reservoir trends", svg)
        self.assertIn("Lake storage (acre-ft)", svg)
        self.assertIn("Statewide reservoir storage (acre-ft)", svg)
        self.assertIn("Lake water level (ft)", svg)

    def test_unknown_reservoir_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "No reservoir matches"):
            comparison_rows(self.db, "not-a-lake")


if __name__ == "__main__":
    unittest.main()
