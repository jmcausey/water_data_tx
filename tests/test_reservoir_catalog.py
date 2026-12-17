"""Tests for the independent TWDB reservoir catalog."""
from __future__ import annotations

import unittest

from reservoir_catalog import catalog_rows, slugify


class CatalogTests(unittest.TestCase):
    def test_slugify_human_readable_short_names(self) -> None:
        self.assertEqual(slugify("Cedar Creek"), "cedar-creek")
        self.assertEqual(slugify("B A Steinhagen"), "b-a-steinhagen")
        self.assertEqual(slugify("Bois d'Arc"), "bois-d-arc")

    def test_catalog_includes_lakes_independent_of_instantaneous_feed(self) -> None:
        payload = {
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [-96.14, 32.24]},
                    "properties": {
                        "short_name": "Cedar Creek",
                        "full_name": "Cedar Creek Reservoir",
                        "condensed_name": "CedarCreek",
                    },
                },
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [-94.18, 30.79]},
                    "properties": {
                        "short_name": "B A Steinhagen",
                        "full_name": "B. A. Steinhagen Lake",
                        "condensed_name": "BASteinhagen",
                    },
                },
            ]
        }
        rows = catalog_rows(payload)
        self.assertEqual([row["lake_url_name"] for row in rows],
                         ["cedar-creek", "b-a-steinhagen"])
        self.assertEqual(rows[0]["source_name"], "Cedar Creek")
        self.assertAlmostEqual(rows[1]["latitude"], 30.79)

    def test_empty_catalog_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no usable"):
            catalog_rows({"features": []})


if __name__ == "__main__":
    unittest.main()
