"""Tests for individual-reservoir daily-history imports."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
import unittest
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import patch

from individual_history import (SourceUnavailableError, download_csv, ensure_schema, fetch_and_import_all, import_csv_text, parse_rows, source_url)
from texas_reservoirs import SCHEMA as CORE_SCHEMA

SAMPLE = """# TWDB daily average data
# surface area may be unavailable on some days
date,water_level,surface_area,reservoir_storage,conservation_storage,percent_full,conservation_capacity,dead_pool_capacity
2026-12-07,83.03,,69568,69186,100.0,69186,73
2026-12-08,83.01,10220.5,69400,69018,99.8,69186,73
"""


class IndividualParseTests(unittest.TestCase):
    def test_parses_all_fields_and_blank_as_none(self) -> None:
        rows = parse_rows(SAMPLE)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["observation_date"], "2026-12-07")
        self.assertEqual(rows[0]["water_level"], 83.03)
        self.assertIsNone(rows[0]["surface_area"])
        self.assertEqual(rows[0]["reservoir_storage"], 69568.0)
        self.assertEqual(rows[1]["surface_area"], 10220.5)

    def test_accepts_bom(self) -> None:
        self.assertEqual(parse_rows("\ufeff" + SAMPLE)[0]["observation_date"], "2026-12-07")

    def test_rejects_unexpected_columns(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Unexpected individual-reservoir"):
            parse_rows("date,storage\n2026-12-07,123\n")

    def test_rejects_invalid_measurement(self) -> None:
        invalid = SAMPLE.replace("83.03,,69568", "not-a-number,,69568")
        with self.assertRaisesRegex(RuntimeError, "Invalid individual-reservoir"):
            parse_rows(invalid)

    def test_retries_temporary_http_500_then_succeeds(self) -> None:
        error = HTTPError('https://example.test/feed.csv', 500, 'server error', {}, None)
        response = BytesIO(SAMPLE.encode())
        with patch('individual_history.urlopen', side_effect=[error, response]), patch('individual_history.time.sleep') as sleep:
            result = download_csv('cedar-creek', '30-day', max_attempts=3)
        self.assertIn('2026-12-07', result)
        sleep.assert_called_once_with(2.0)

    def test_http_404_is_unavailable_without_retry(self) -> None:
        error = HTTPError('https://example.test/feed.csv', 404, 'not found', {}, None)
        with patch('individual_history.urlopen', side_effect=error) as request, patch('individual_history.time.sleep') as sleep:
            with self.assertRaises(SourceUnavailableError):
                download_csv('bois-d-arc', '30-day')
        request.assert_called_once()
        sleep.assert_not_called()

    def test_builds_dataset_urls(self) -> None:
        self.assertEqual(
            source_url("b-a-steinhagen", "30-day"),
            "https://www.waterdatafortexas.org/reservoirs/individual/b-a-steinhagen-30day.csv",
        )
        self.assertTrue(source_url("amistad", "period-of-record").endswith("/amistad.csv"))
        with self.assertRaises(ValueError):
            source_url("../bad", "30-day")


class IndividualImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(CORE_SCHEMA)
        ensure_schema(self.db)
        self.db.execute(
            """INSERT INTO reservoirs (
                source_name, lake_url_name, first_seen_utc, last_seen_utc
            ) VALUES (?, ?, ?, ?)""",
            ("B. A. Steinhagen Lake", "b-a-steinhagen", "2026-01-01", "2026-01-01"),
        )
        self.db.commit()
        self.reservoir_id = self.db.execute(
            "SELECT reservoir_id FROM reservoirs"
        ).fetchone()["reservoir_id"]

    def tearDown(self) -> None:
        self.db.close()

    def test_import_and_reimport_update_without_duplicates(self) -> None:
        self.assertEqual(
            import_csv_text(self.db, self.reservoir_id, SAMPLE, "30-day"),
            (2, 2, 0),
        )
        first_imported = self.db.execute(
            "SELECT first_imported_at_utc FROM reservoir_daily_observations "
            "WHERE observation_date='2026-12-07'"
        ).fetchone()["first_imported_at_utc"]

        revised = SAMPLE.replace("69568", "69500")
        self.assertEqual(
            import_csv_text(self.db, self.reservoir_id, revised, "period-of-record"),
            (2, 0, 2),
        )
        row = self.db.execute(
            "SELECT * FROM reservoir_daily_observations "
            "WHERE observation_date='2026-12-07'"
        ).fetchone()
        self.assertEqual(row["reservoir_storage_acre_feet"], 69500.0)
        self.assertIsNone(row["surface_area_acres"])
        self.assertEqual(row["last_source_dataset"], "period-of-record")
        self.assertEqual(row["first_imported_at_utc"], first_imported)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM reservoir_daily_observations").fetchone()[0],
            2,
        )

    def test_all_import_stops_between_reservoirs(self) -> None:
        self.db.execute(
            '''INSERT INTO reservoirs (source_name, lake_url_name, first_seen_utc, last_seen_utc)
               VALUES (?, ?, ?, ?)''',
            ('Cedar Creek Lake', 'cedar-creek', '2026-01-01', '2026-01-01'),
        )
        self.db.commit()
        import threading
        stop = threading.Event()
        calls = []

        def import_one(db, reservoir_id, slug, dataset, timeout):
            calls.append(slug)
            stop.set()
            return 0

        with patch('individual_history.fetch_and_import_reservoir', side_effect=import_one):
            self.assertEqual(fetch_and_import_all(self.db, '30-day', stop_event=stop), (1, 0))
        self.assertEqual(len(calls), 1)

    def test_recently_unavailable_feed_is_skipped(self) -> None:
        import threading
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.db.execute(
            '''INSERT INTO reservoir_daily_import_runs
               (reservoir_id, started_at_utc, completed_at_utc, source_dataset, source_url, status)
               VALUES (?, ?, ?, ?, ?, 'unavailable')''',
            (self.reservoir_id, now, now,
             '30-day', 'https://example.test/b-a-steinhagen-30day.csv'),
        )
        self.db.commit()
        with patch('individual_history.fetch_and_import_reservoir') as fetch:
            self.assertEqual(fetch_and_import_all(self.db, '30-day'), (0, 0))
        fetch.assert_not_called()

    def test_unknown_reservoir_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown reservoir_id"):
            import_csv_text(self.db, 9999, SAMPLE, "30-day")


if __name__ == "__main__":
    unittest.main()
