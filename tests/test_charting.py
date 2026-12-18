"""Tests for the shared SVG time-series chart writer."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from charting import write_svg_chart


class ChartWriterTests(unittest.TestCase):
    def test_writes_multi_panel_svg_and_preserves_missing_values_as_gaps(self) -> None:
        rows = [
            {"observation_date": "2026-01-01", "storage": 100, "level": 10.0},
            {"observation_date": "2026-01-02", "storage": None, "level": 11.0},
            {"observation_date": "2026-01-03", "storage": 120, "level": None},
        ]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "charts" / "sample.svg"
            write_svg_chart(
                "Sample reservoir",
                rows,
                [
                    ("Storage (acre-ft)", [("Storage", "storage", "#2563eb")]),
                    ("Level (ft)", [("Level", "level", "#7c3aed")]),
                ],
                output,
            )
            svg = output.read_text(encoding="utf-8")
        self.assertIn("<svg", svg)
        self.assertIn("Sample reservoir", svg)
        self.assertIn("2026-01-01", svg)
        self.assertIn("Storage (acre-ft)", svg)
        self.assertIn("Level (ft)", svg)
        self.assertEqual(svg.count("<polyline"), 0)

    def test_rejects_empty_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "without observations"):
                write_svg_chart("Empty", [], [], Path(directory) / "empty.svg")


if __name__ == "__main__":
    unittest.main()
