"""Tests for structured JSON/CSV exports, run metadata, failure summaries, and selector logs."""

import csv
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from Backend.app import JobManager, app
from Backend.exporter import build_results_zip, export_dataset, parse_saved_pages
from Backend.extractor import PageContent
from Backend.fetcher import FetchError, FetchResult
from Backend.writer import OutputWriter


class TestStructuredDatasetExport(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.temp_dir.name)
        self.client = app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_csv_and_json_export_escaping_headers_and_media(self):
        writer = OutputWriter(str(self.out_dir), output_format="json")
        doc1 = PageContent(
            url="https://example.com/item-1",
            title='Widget, "Pro"\nEdition',
            description="Line 1\nLine 2",
            text='Hello, "world"\nNext line',
            markdown='# Widget\n\nHello, "world"',
            schema={"price": "$19.99", "tags": ["a", "b"]},
            media=[{"media_type": "image", "media_url": "https://example.com/a.png"}],
            word_count=3,
            status_code=200,
            selector_matched=True,
        )
        doc2 = PageContent(
            url="https://example.com/item-2",
            title="Plain Item",
            text="Second item text",
            markdown="Second item text",
            schema={"price": None, "tags": []},
            word_count=3,
            status_code=200,
            selector_matched=False,
        )
        writer.save_document(doc1, depth=0)
        writer.save_document(doc2, depth=1)
        writer.finalize()

        (self.out_dir / "run_log.json").write_text(
            json.dumps({"job_id": "exp-1", "summary": {"pages_succeeded": 2}}),
            encoding="utf-8",
        )

        # CSV export via helper and HTTP endpoint
        csv_resp = self.client.get(
            "/api/results/export",
            query_string={"output_dir": str(self.out_dir), "format": "csv"},
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.content_type)
        self.assertIn(".csv", csv_resp.headers["Content-Disposition"])

        rows = list(csv.DictReader(io.StringIO(csv_resp.get_data(as_text=True))))
        self.assertEqual(len(rows), 2)
        self.assertIn("status_code", rows[0])
        self.assertIn("selector_matched", rows[0])
        self.assertIn("media", rows[0])
        self.assertEqual(rows[0]["title"], 'Widget, "Pro"\nEdition')
        self.assertEqual(json.loads(rows[0]["schema"])["price"], "$19.99")
        self.assertEqual(json.loads(rows[0]["media"])[0]["media_url"], "https://example.com/a.png")
        self.assertEqual(rows[1]["selector_matched"], "0")

        # JSON export via HTTP endpoint
        json_resp = self.client.get(
            "/api/results/export",
            query_string={"output_dir": str(self.out_dir), "format": "json"},
        )
        self.assertEqual(json_resp.status_code, 200)
        self.assertIn("application/json", json_resp.content_type)
        payload = json.loads(json_resp.get_data(as_text=True))
        self.assertEqual(payload["total_records"], 2)
        self.assertEqual(payload["run_metadata"]["job_id"], "exp-1")
        self.assertEqual(payload["records"][0]["title"], 'Widget, "Pro"\nEdition')
        self.assertEqual(payload["records"][0]["media"][0]["media_url"], "https://example.com/a.png")

        # Round-trip exported JSON file through parse_saved_pages
        exported_json_file = self.out_dir / "dataset_roundtrip.json"
        exported_json_file.write_bytes(json_resp.data)
        self.assertGreaterEqual(len(parse_saved_pages(self.out_dir)), 2)

    def test_sqlite_writer_upgrades_legacy_table_with_media(self):
        db_path = self.out_dir / "pages.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE pages (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, title TEXT)")
        conn.commit()
        conn.close()

        writer = OutputWriter(str(self.out_dir), output_format="sqlite")
        writer.save_document(
            PageContent(
                url="https://example.com/x",
                title="X",
                text="Body",
                media=[{"media_type": "pdf", "media_url": "https://example.com/x.pdf"}],
            ),
            depth=0,
        )
        writer.finalize()

        records = parse_saved_pages(self.out_dir)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["media"][0]["media_url"], "https://example.com/x.pdf")

    def test_export_errors(self):
        resp_bad = self.client.get(
            "/api/results/export",
            query_string={"output_dir": str(self.out_dir), "format": "xml"},
        )
        self.assertEqual(resp_bad.status_code, 400)

        resp_empty = self.client.get(
            "/api/results/export",
            query_string={"output_dir": str(self.out_dir), "format": "csv"},
        )
        self.assertEqual(resp_empty.status_code, 404)

        _, mime, ext = (b"", "", "")
        with self.assertRaises(FileNotFoundError):
            export_dataset(self.out_dir, "json")
        self.assertEqual((mime, ext), ("", ""))


class TestRunLogsAndErrorDiagnostics(unittest.TestCase):
    def test_run_log_records_metadata_succeeded_failed_and_selector_warnings(self):
        fake_fetcher = MagicMock()
        fake_fetcher.session = MagicMock()

        def _fetch(url: str):
            if url == "https://example.com/good":
                return FetchResult(
                    requested_url=url,
                    final_url=url,
                    html=(
                        "<html><head><title>Good Page</title></head>"
                        "<body><h1>Heading</h1><a href='/missing'>Broken</a></body></html>"
                    ),
                    status_code=200,
                    content_type="text/html",
                )
            raise FetchError("404 Not Found", url=url, status_code=404, error_type="http_404")

        fake_fetcher.fetch.side_effect = _fetch

        with tempfile.TemporaryDirectory() as tmp_dir, patch("Backend.crawler.Fetcher", return_value=fake_fetcher):
            out_dir = Path(tmp_dir)
            manager = JobManager()
            ok, msg = manager.start_crawl(
                urls=["https://example.com/good"],
                depth=1,
                max_pages=5,
                same_domain=True,
                output_dir=tmp_dir,
                output_format="csv",
                target_selector=".does-not-exist",
                schema={"title": "h1", "price": ".missing-price"},
                concurrency=1,
                delay=0.0,
                max_retries=0,
                checkpoint=False,
                dlq=False,
            )
            self.assertTrue(ok, msg)
            manager.worker_thread.join(timeout=5.0)

            snap = manager.get_snapshot()
            self.assertEqual(snap["status"], "completed")
            self.assertEqual(snap["pages_crawled"], 1)
            self.assertEqual(snap["pages_saved"], 1)
            self.assertEqual(snap["pages_failed"], 1)
            self.assertEqual(snap["status_codes"].get("200"), 1)
            self.assertEqual(snap["status_codes"].get("404"), 1)
            self.assertEqual(len(snap["failures"]), 1)
            self.assertEqual(snap["failures"][0]["url"], "https://example.com/missing")
            self.assertEqual(snap["failures"][0]["error_category"], "http_404")
            self.assertGreaterEqual(len(snap["selector_warnings"]), 2)

            # Logs must live inside the URL-named download subfolder, not the root.
            data_dir = Path(snap["download_dir"])
            self.assertTrue(data_dir.is_dir())
            self.assertFalse((out_dir / "run_log.json").exists())
            self.assertFalse((out_dir / "scrape_log.txt").exists())

            # Verify run_log.json was written cleanly
            run_log_file = data_dir / "run_log.json"
            self.assertTrue(run_log_file.is_file())
            run_log = json.loads(run_log_file.read_text(encoding="utf-8"))
            self.assertTrue(run_log["started_at"])
            self.assertTrue(run_log["finished_at"])
            self.assertEqual(run_log["summary"]["pages_visited"], 1)
            self.assertEqual(run_log["summary"]["pages_succeeded"], 1)
            self.assertEqual(run_log["summary"]["pages_failed"], 1)
            self.assertEqual(run_log["summary"]["items_extracted"], 1)
            self.assertEqual(run_log["summary"]["status_codes"]["200"], 1)
            self.assertEqual(run_log["summary"]["status_codes"]["404"], 1)
            self.assertEqual(len(run_log["succeeded_urls"]), 1)
            self.assertEqual(len(run_log["failed_urls"]), 1)
            self.assertIn("selector_unmatched", run_log["summary"]["error_summary"])
            self.assertIn("schema_missing_fields", run_log["summary"]["error_summary"])

            # Verify scrape_log.txt clearly shows OK vs FAILED vs selector warnings
            log_text = (data_dir / "scrape_log.txt").read_text(encoding="utf-8")
            self.assertIn("OK (200) Saved https://example.com/good", log_text)
            self.assertIn("FAILED https://example.com/missing [http_404 HTTP 404]", log_text)
            self.assertIn("Selector '.does-not-exist' matched 0 elements", log_text)
            self.assertIn("Schema field(s) price matched nothing", log_text)

            # Verify /api/scrape/logs returns run_log and /api/results excludes run_log.json
            client = app.test_client()
            logs_resp = client.get("/api/scrape/logs", query_string={"output_dir": tmp_dir})
            self.assertEqual(logs_resp.status_code, 200)
            self.assertEqual(logs_resp.get_json()["summary"]["pages_failed"], 1)

            results_resp = client.get("/api/results", query_string={"output_dir": tmp_dir})
            self.assertEqual(results_resp.status_code, 200)
            result_files = [p["file"] for p in results_resp.get_json()["pages"]]
            self.assertNotIn("run_log.json", result_files)

            # Verify converted ZIP includes run_log.json and scrape_log.txt
            zip_bytes = build_results_zip(data_dir, "json")
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
                names = archive.namelist()
            self.assertIn("run_log.json", names)
            self.assertIn("scrape_log.txt", names)


if __name__ == "__main__":
    unittest.main()
