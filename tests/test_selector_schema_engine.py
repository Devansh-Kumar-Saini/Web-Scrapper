"""Tests for flexible CSS/XPath selector engine, item repeaters, data cleaners, and table exports."""

import csv
import io
import json
import tempfile
import unittest
from pathlib import Path

from Backend.app import app
from Backend.exporter import export_dataset, extract_table_rows
from Backend.extractor import (
    apply_cleaners,
    clean_whitespace,
    extract_structured,
    normalize_date,
    normalize_price,
    parse_schema,
    remove_empty_rows,
)
from Backend.writer import OutputWriter

LISTING_HTML = """<!DOCTYPE html>
<html>
<head><title>Catalog</title></head>
<body>
  <main>
    <div class="product" data-sku="SKU-101">
      <h2 class="name">  Alpha   Widget  </h2>
      <span class="price">$1,299.50 USD</span>
      <time datetime="2026-12-16T08:00:00Z">Dec 16, 2026</time>
      <a href="/products/alpha">View</a>
      <img src="/img/alpha.png" alt="Alpha">
    </div>
    <div class="product" data-sku="SKU-102">
      <h2 class="name">Beta Widget</h2>
      <!-- Optional price and time intentionally missing -->
      <a href="/products/beta">View</a>
    </div>
    <div class="product empty-placeholder">
      <h2 class="name">   </h2>
    </div>
    <div class="product" data-sku="SKU-103">
      <h2 class="name">Gamma Widget</h2>
      <span class="price">€ 49,90</span>
      <time>12/15/2026</time>
      <a href="/products/gamma">View</a>
    </div>
  </main>
</body>
</html>"""


class TestCleaningHelpers(unittest.TestCase):
    def test_whitespace_price_date_and_empty_rows(self):
        self.assertEqual(clean_whitespace("  hello \n  world \t "), "hello world")
        self.assertEqual(normalize_price("  $1,299.50 USD "), "1299.50")
        self.assertEqual(normalize_price("€ 49,90"), "49.90")
        self.assertEqual(normalize_price("42"), "42")
        self.assertIsNone(normalize_price("Free"))

        self.assertEqual(normalize_date("2026-12-16T10:30:00Z"), "2026-12-16")
        self.assertEqual(normalize_date("Dec 16, 2026"), "2026-12-16")
        self.assertEqual(normalize_date("12/15/2026"), "2026-12-15")

        self.assertEqual(apply_cleaners(["  A ", " ", " B  "], ["trim", "lower"]), ["a", "b"])
        self.assertEqual(
            remove_empty_rows([{"a": "1", "b": None}, {"a": None, "b": ""}, {"a": "2"}]),
            [{"a": "1", "b": None}, {"a": "2"}],
        )


class TestSelectorEngineAndRepeaters(unittest.TestCase):
    def test_repeater_extraction_handles_missing_optional_fields_and_data_attrs(self):
        schema = {
            "page_title": {"selector": "title", "attr": "text"},
            "products": {
                "selector": ".product",
                "fields": {
                    "sku": {"attr": "data-sku"},
                    "name": {"selector": "h2.name", "clean": "trim"},
                    "price": {"selector": ".price", "clean": "price"},
                    "published": {"selector": "time", "attr": "datetime", "clean": "date"},
                    "published_fallback": {"selector": "time", "clean": "date"},
                    "url": {"selector": "a", "attr": "href"},
                    "image": {"xpath": ".//img", "attr": "src", "default": None},
                },
            },
        }
        doc = extract_structured(LISTING_HTML, url="https://shop.example.com/list", schema=schema)
        self.assertEqual(doc.schema["page_title"], "Catalog")
        products = doc.schema["products"]
        # Empty placeholder row was removed; 3 real products remain aligned.
        self.assertEqual(len(products), 3)

        self.assertEqual(products[0]["sku"], "SKU-101")
        self.assertEqual(products[0]["name"], "Alpha Widget")
        self.assertEqual(products[0]["price"], "1299.50")
        self.assertEqual(products[0]["published"], "2026-12-16")
        self.assertEqual(products[0]["url"], "https://shop.example.com/products/alpha")
        self.assertEqual(products[0]["image"], "https://shop.example.com/img/alpha.png")

        # Missing price/published/image on item 2 did NOT shift item 3's values!
        self.assertEqual(products[1]["sku"], "SKU-102")
        self.assertEqual(products[1]["name"], "Beta Widget")
        self.assertIsNone(products[1]["price"])
        self.assertIsNone(products[1]["published"])
        self.assertIsNone(products[1]["image"])
        self.assertEqual(products[1]["url"], "https://shop.example.com/products/beta")

        self.assertEqual(products[2]["sku"], "SKU-103")
        self.assertEqual(products[2]["name"], "Gamma Widget")
        self.assertEqual(products[2]["price"], "49.90")
        self.assertEqual(products[2]["published_fallback"], "2026-12-15")

    def test_xpath_repeater_and_validation(self):
        doc = extract_structured(
            LISTING_HTML,
            url="https://shop.example.com/list",
            schema={
                "items": {
                    "xpath": "//div[contains(@class, 'product')]",
                    "fields": {
                        "sku": {"attr": "data-sku"},
                        "name": {"xpath": ".//h2", "clean": "trim"},
                    },
                }
            },
        )
        self.assertEqual(len(doc.schema["items"]), 3)
        self.assertEqual(doc.schema["items"][2]["name"], "Gamma Widget")

        with self.assertRaises(ValueError):
            parse_schema({"items": {"selector": ".product", "fields": {}}})

    def test_flatten_repeater_export_to_csv_and_json_table_rows(self):
        doc = extract_structured(
            LISTING_HTML,
            url="https://shop.example.com/list",
            schema={
                "products": {
                    "selector": ".product",
                    "fields": {
                        "sku": {"attr": "data-sku"},
                        "name": {"selector": "h2.name", "clean": "trim"},
                        "price": {"selector": ".price", "clean": "price"},
                    },
                }
            },
        )
        cols, flat_rows = extract_table_rows([doc.to_dict()])
        self.assertEqual(cols, ["url", "title", "sku", "name", "price"])
        self.assertEqual(len(flat_rows), 3)
        self.assertEqual(flat_rows[1]["price"], "")
        self.assertEqual(flat_rows[2]["price"], "49.90")

        with tempfile.TemporaryDirectory() as tmp_dir:
            writer = OutputWriter(tmp_dir, output_format="json")
            writer.save_document(doc, depth=0)
            writer.finalize()

            csv_bytes, mime, ext = export_dataset(Path(tmp_dir), "csv", flatten=True)
            self.assertEqual(ext, "csv")
            self.assertIn("text/csv", mime)
            rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
            self.assertEqual(len(rows), 3)
            self.assertEqual([r["sku"] for r in rows], ["SKU-101", "SKU-102", "SKU-103"])

            client = app.test_client()
            resp = client.get(
                "/api/results/export",
                query_string={"output_dir": tmp_dir, "format": "json", "flatten": "true"},
            )
            self.assertEqual(resp.status_code, 200)
            data = json.loads(resp.get_data(as_text=True))
            self.assertEqual(data["total_records"], 3)
            self.assertEqual(data["records"][0]["price"], "1299.50")


if __name__ == "__main__":
    unittest.main()
