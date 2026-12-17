"""Tests for statewide daily-history CSV parsing and SQLite imports."""
from __future__ import annotations

import sqlite3
import unittest

from statewide_history import import_csv_text, parse_rows

SAMPLE = """# Water Data for Texas
# Values are provisional and subject to revision.
date,reservoir_storage,conservation_storage,percent_full,conservation_capacity
2026-12-14,26691407,22736080,71.9,31608267
2026-12-15,26635291,22695822,71.8,31608267
"""


class ParseRowsTests(unittest.TestCase):
    def test_skips_comments_and_parses_rows(self) -> None:
        rows = parse_rows(SAMPLE)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["observation_date"], "2026-12-14")
        self.assertEqual(rows[0]["reservoir_storage_acre_feet"], 26691407)
        self.assertAlmostEqual(rows[1]["percent_full"], 71.8)

    def test_accepts_utf8_bom(self) -> None:
        rows = parse_rows("\ufeff" + SAMPLE)
        self.assertEqual(rows[0]["observation_date"], "2026-12-14")

    def test_rejects_unexpected_columns(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Unexpected CSV columns"):
            parse_rows("date,storage\n2026-12-14,123\n")

    def test_rejects_invalid_data(self) -> None:
        invalid = (
            "date,reservoir_storage,conservation_storage,percent_full,conservation_capacity\n"
            "not-a-date,1,1,1.0,1\n"
        )
        with self.assertRaisesRegex(RuntimeError, "Invalid CSV data"):
            parse_rows(invalid)

    def test_rejects_empty_dataset(self) -> None:
        header = "date,reservoir_storage,conservation_storage,percent_full,conservation_capacity\n"
        with self.assertRaisesRegex(RuntimeError, "no daily observations"):
            parse_rows(header)


class ImportRowsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row

    def tearDown(self) -> None:
        self.db.close()

    def test_reimport_updates_revised_values_without_duplicates(self) -> None:
        self.assertEqual(import_csv_text(self.db, SAMPLE, "30-day"), (2, 2, 0))
        original = self.db.execute(
            "SELECT first_imported_at_utc FROM statewide_daily_observations "
            "WHERE observation_date='2026-12-14'"
        ).fetchone()["first_imported_at_utc"]

        revised = SAMPLE.replace("26691407", "26690000")
        self.assertEqual(
            import_csv_text(self.db, revised, "period-of-record"), (2, 0, 2)
        )
        row = self.db.execute(
            "SELECT * FROM statewide_daily_observations "
            "WHERE observation_date='2026-12-14'"
        ).fetchone()
        self.assertEqual(row["reservoir_storage_acre_feet"], 26690000)
        self.assertEqual(row["last_source_dataset"], "period-of-record")
        self.assertEqual(row["first_imported_at_utc"], original)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM statewide_daily_observations").fetchone()[0],
            2,
        )

    def test_rejects_unknown_dataset(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown dataset"):
            import_csv_text(self.db, SAMPLE, "not-a-dataset")


if __name__ == "__main__":
    unittest.main()
