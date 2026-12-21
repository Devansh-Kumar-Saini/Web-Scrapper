"""Tests for native folder picker and custom output directory support."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from Backend.app import (
    PROJECT_ROOT,
    JobManager,
    _download_folder_name,
    _ensure_download_dir,
    _pick_folder_native,
    _resolve_output_dir,
    app,
)
from Backend.writer import OutputWriter


class TestOutputDirectory(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_resolve_output_dir_relative(self):
        resolved = _resolve_output_dir("./output")
        expected = (PROJECT_ROOT / "output").resolve()
        self.assertEqual(resolved, expected)

    def test_resolve_output_dir_empty(self):
        resolved = _resolve_output_dir("")
        expected = (PROJECT_ROOT / "output").resolve()
        self.assertEqual(resolved, expected)

    def test_resolve_output_dir_absolute(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            resolved = _resolve_output_dir(tmp_dir)
            self.assertEqual(resolved, Path(tmp_dir).resolve())

    def test_resolve_output_dir_tilde(self):
        resolved = _resolve_output_dir("~/test_folder")
        expected = (Path.home() / "test_folder").resolve()
        self.assertEqual(resolved, expected)

    @patch("Backend.app.sys.platform", "darwin")
    @patch("Backend.app.subprocess.run")
    def test_pick_folder_darwin_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="/Users/test/OutputFolder/\n", stderr="")
        canceled, path, error = _pick_folder_native()
        self.assertFalse(canceled)
        self.assertEqual(path, "/Users/test/OutputFolder")
        self.assertEqual(error, "")

    @patch("Backend.app.sys.platform", "darwin")
    @patch("Backend.app.subprocess.run")
    def test_pick_folder_darwin_canceled(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="execution error: User canceled. (-128)")
        canceled, path, error = _pick_folder_native()
        self.assertTrue(canceled)
        self.assertEqual(path, "")
        self.assertEqual(error, "")

    @patch("Backend.app.sys.platform", "darwin")
    @patch("Backend.app.subprocess.run")
    def test_pick_folder_darwin_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="osascript: unexpected error")
        canceled, path, error = _pick_folder_native()
        self.assertFalse(canceled)
        self.assertEqual(path, "")
        self.assertIn("unexpected error", error)

    @patch("Backend.app.sys.platform", "win32")
    @patch("Backend.app.subprocess.run")
    def test_pick_folder_windows_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="C:\\Scrapes\n", stderr="")
        canceled, path, error = _pick_folder_native()
        self.assertFalse(canceled)
        self.assertEqual(path, "C:\\Scrapes")
        self.assertEqual(error, "")

    @patch("Backend.app.sys.platform", "win32")
    @patch("Backend.app.subprocess.run")
    def test_pick_folder_windows_cancel(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        canceled, path, error = _pick_folder_native()
        self.assertTrue(canceled)
        self.assertEqual(path, "")

    @patch("Backend.app.sys.platform", "linux")
    @patch("Backend.app.subprocess.run")
    def test_pick_folder_linux_zenity(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="/home/user/scrapes\n", stderr="")
        canceled, path, error = _pick_folder_native()
        self.assertFalse(canceled)
        self.assertEqual(path, "/home/user/scrapes")

    @patch("Backend.app.sys.platform", "darwin")
    @patch("Backend.app.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="osascript", timeout=300))
    def test_pick_folder_timeout(self, mock_run):
        canceled, path, error = _pick_folder_native()
        self.assertTrue(canceled)
        self.assertEqual(path, "")
        self.assertEqual(error, "")

    @patch("Backend.app._pick_folder_native")
    def test_api_pick_folder_canceled(self, mock_picker):
        mock_picker.return_value = (True, "", "")
        resp = self.client.post("/api/system/pick-folder")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("canceled"))

    @patch("Backend.app._pick_folder_native")
    def test_api_pick_folder_success(self, mock_picker):
        with tempfile.TemporaryDirectory() as tmp_dir:
            mock_picker.return_value = (False, tmp_dir, "")
            resp = self.client.post("/api/system/pick-folder")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertFalse(data.get("canceled"))
            self.assertEqual(data.get("path"), str(Path(tmp_dir).resolve()))

    @patch("Backend.app._pick_folder_native")
    def test_api_pick_folder_not_a_dir(self, mock_picker):
        with tempfile.NamedTemporaryFile() as tmp_file:
            mock_picker.return_value = (False, tmp_file.name, "")
            resp = self.client.post("/api/system/pick-folder")
            self.assertEqual(resp.status_code, 400)
            data = resp.get_json()
            self.assertIn("not a directory", data.get("error", ""))

    @patch("Backend.app._pick_folder_native")
    def test_api_pick_folder_error(self, mock_picker):
        mock_picker.return_value = (False, "", "Something failed")
        resp = self.client.post("/api/system/pick-folder")
        self.assertEqual(resp.status_code, 500)
        data = resp.get_json()
        self.assertEqual(data.get("error"), "Something failed")

    @patch.dict("os.environ", {"SCRAPER_CONTAINER": "1"})
    def test_api_pick_folder_container_environment(self):
        resp = self.client.post("/api/system/pick-folder")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("is_cloud"))
        self.assertTrue(data.get("container"))
        self.assertEqual(data.get("path"), "./output")

    def test_results_and_writer_with_custom_dir(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            writer = OutputWriter(tmp_dir)
            filename = writer.save_page("https://example.com/test", "Test Page", "Page text body", 1)
            writer.finalize()

            self.assertTrue((Path(tmp_dir) / filename).exists())
            self.assertTrue((Path(tmp_dir) / "index.json").exists())

            # Test api_results endpoint reading custom output_dir
            resp = self.client.get(f"/api/results?output_dir={tmp_dir}")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual(data["total_pages"], 1)
            self.assertEqual(data["pages"][0]["file"], filename)

            # Test api_results_file endpoint reading file from custom output_dir
            file_resp = self.client.get(f"/api/results/file?file={filename}&output_dir={tmp_dir}")
            self.assertEqual(file_resp.status_code, 200)
            file_data = file_resp.get_json()
            self.assertIn("Page text body", file_data["content"])

            # Test path traversal protection
            traversal_resp = self.client.get(f"/api/results/file?file=../etc/passwd&output_dir={tmp_dir}")
            self.assertEqual(traversal_resp.status_code, 403)

            # Test api_results_download
            dl_resp = self.client.get(f"/api/results/download?output_dir={tmp_dir}")
            self.assertEqual(dl_resp.status_code, 200)
            self.assertEqual(dl_resp.mimetype, "application/zip")

            # Test api_results_clear
            clear_resp = self.client.post("/api/results/clear", json={"output_dir": tmp_dir})
            self.assertEqual(clear_resp.status_code, 200)
            self.assertGreaterEqual(clear_resp.get_json()["deleted_files"], 2)

    def test_api_results_download_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            resp = self.client.get(f"/api/results/download?output_dir={tmp_dir}")
            self.assertEqual(resp.status_code, 404)
            data = resp.get_json()
            self.assertIn("No files found", data.get("error", ""))

    def test_api_results_clear_resets_job_manager(self):
        from Backend.app import job_manager
        with tempfile.TemporaryDirectory() as tmp_dir:
            job_manager.state.pages_crawled = 5
            job_manager.state.pages_saved = 3
            job_manager.state.status = "completed"
            job_manager.state.logs = [{"level": "INFO", "message": "done"}]

            resp = self.client.post("/api/results/clear", json={"output_dir": tmp_dir})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(job_manager.state.pages_crawled, 0)
            self.assertEqual(job_manager.state.pages_saved, 0)
            self.assertEqual(job_manager.state.status, "idle")
            self.assertEqual(job_manager.state.logs, [])

    def test_api_scrape_reset(self):
        from Backend.app import job_manager
        job_manager.state.pages_crawled = 42
        job_manager.state.status = "completed"

        resp = self.client.post("/api/scrape/reset")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "reset")
        self.assertEqual(data["snapshot"]["pages_crawled"], 0)
        self.assertEqual(job_manager.state.pages_crawled, 0)
        self.assertEqual(job_manager.state.status, "idle")


class TestDownloadsSubfolder(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_folder_name_from_url(self):
        self.assertEqual(_download_folder_name(["https://www.abc.com"]), "abc-web-scrapper")
        self.assertEqual(_download_folder_name(["https://example.com/page"]), "example-web-scrapper")
        self.assertEqual(
            _download_folder_name(["https://www.abc.com", "https://www.xyz.com"]),
            "multi-web-scrapper",
        )

    def test_ensure_download_dir_creates_and_reuses(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            urls = ["https://www.abc.com"]
            downloads = _ensure_download_dir(base, urls)
            self.assertEqual(downloads, (base / "abc-web-scrapper").resolve())
            self.assertTrue(downloads.is_dir())

            marker = downloads / "existing.txt"
            marker.write_text("keep me", encoding="utf-8")
            reused = _ensure_download_dir(base, urls)
            self.assertEqual(reused, downloads)
            self.assertTrue(marker.is_file())
            self.assertFalse((downloads / "abc-web-scrapper").exists())

    def test_ensure_download_dir_does_not_nest_inside_scrape_folder(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            downloads = Path(tmp_dir) / "abc-web-scrapper"
            downloads.mkdir()
            result = _ensure_download_dir(downloads, ["https://www.abc.com"])
            self.assertEqual(result, downloads.resolve())
            self.assertFalse((downloads / "abc-web-scrapper").exists())

    def test_pick_folder_creates_url_named_subfolder(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch("Backend.app._pick_folder_native", return_value=(False, tmp_dir, "")):
                resp = self.client.post(
                    "/api/system/pick-folder",
                    json={"urls": "https://www.abc.com"},
                )
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            expected = (Path(tmp_dir) / "abc-web-scrapper").resolve()
            self.assertEqual(data["path"], str(Path(tmp_dir).resolve()))
            self.assertEqual(data["download_dir"], str(expected))
            self.assertTrue(expected.is_dir())

    def test_pick_folder_with_multiple_urls_uses_multi_folder(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch("Backend.app._pick_folder_native", return_value=(False, tmp_dir, "")):
                resp = self.client.post(
                    "/api/system/pick-folder",
                    json={"urls": "https://www.abc.com\nhttps://www.xyz.com"},
                )
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            expected = (Path(tmp_dir) / "multi-web-scrapper").resolve()
            self.assertEqual(data["download_dir"], str(expected))
            self.assertTrue(expected.is_dir())

    def test_pick_folder_reports_error_when_subfolder_is_a_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            (Path(tmp_dir) / "abc-web-scrapper").write_text("not a folder", encoding="utf-8")
            with patch("Backend.app._pick_folder_native", return_value=(False, tmp_dir, "")):
                resp = self.client.post(
                    "/api/system/pick-folder",
                    json={"urls": ["https://www.abc.com"]},
                )
            self.assertEqual(resp.status_code, 400)
            self.assertIn("abc-web-scrapper", resp.get_json().get("error", ""))

    def test_start_rejects_invalid_download_folder_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            (Path(tmp_dir) / "abc-web-scrapper").write_text("not a folder", encoding="utf-8")
            resp = self.client.post(
                "/api/scrape/start",
                json={"urls": ["https://www.abc.com"], "output_dir": tmp_dir},
            )
            self.assertEqual(resp.status_code, 400)
            self.assertIn("abc-web-scrapper", resp.get_json().get("error", ""))

    @patch("Backend.app.Crawler")
    def test_worker_saves_pages_media_and_archives_in_url_folder(self, mock_crawler_cls):
        page = MagicMock()
        page.url = "https://example.com/one"
        page.depth = 0
        page.html = "<html><head><title>One</title></head><body><p>Hello</p><img src='/pic.png'></body></html>"
        page.status_code = 200
        page.unchanged = False
        page.extracted_document = None
        mock_inst = MagicMock()
        mock_inst.skipped_reasons = []
        mock_inst.crawl.return_value = [page]
        mock_crawler_cls.return_value = mock_inst

        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            manager = JobManager()
            manager._run_crawler_worker(
                urls=["https://www.example.com/one"],
                depth=0,
                max_pages=1,
                same_domain=True,
                output_dir_str=tmp_dir,
                output_format="json",
                extract_media=True,
                download_media=False,
                concurrency=1,
                delay=0.0,
            )

            downloads = base / "example-web-scrapper"
            self.assertTrue(downloads.is_dir())
            self.assertTrue((downloads / "index.json").is_file())
            self.assertTrue((downloads / "media_manifest.json").is_file())
            self.assertFalse((base / "index.json").exists())

            results = self.client.get(f"/api/results?output_dir={tmp_dir}").get_json()
            self.assertEqual(results["total_pages"], 1)
            self.assertEqual(results["download_dir"], str(downloads.resolve()))

            media_resp = self.client.get(f"/api/media?output_dir={tmp_dir}").get_json()
            self.assertEqual(media_resp["total_media"], 1)

            first = self.client.get(f"/api/results/download?output_dir={tmp_dir}")
            second = self.client.get(f"/api/results/download?output_dir={tmp_dir}")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(second.status_code, 200)
            archives = list((downloads / "archives").glob("*.zip"))
            self.assertEqual(len(archives), 2)

            manifest = downloads / "media_manifest.json"
            manifest.write_text(
                json.dumps([{
                    "page_url": "https://example.com/one",
                    "media_type": "image",
                    "media_url": "https://example.com/pic.png",
                    "filename": "pic.png",
                }]),
                encoding="utf-8",
            )
            with patch("Backend.media.download_media_file") as mock_dl:
                def _fake_dl(item, out_dir, session=None):
                    target = Path(out_dir) / "media" / item.media_type / item.filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"img")
                    item.download_status = "downloaded"
                    item.downloaded_path = f"media/{item.media_type}/{item.filename}"
                    return True

                mock_dl.side_effect = _fake_dl
                dl_resp = self.client.post(
                    "/api/media/download", json={"output_dir": tmp_dir}
                )
            self.assertEqual(dl_resp.status_code, 200)
            self.assertEqual(dl_resp.get_json()["download_dir"], str(downloads.resolve()))
            self.assertTrue((downloads / "media" / "image" / "pic.png").is_file())

    def test_folder_name_handles_bare_domain_and_string_input(self):
        self.assertEqual(_download_folder_name(["www.abc.com"]), "abc-web-scrapper")
        self.assertEqual(_download_folder_name("https://www.abc.com"), "abc-web-scrapper")
        self.assertEqual(_download_folder_name("www.abc.com"), "abc-web-scrapper")

    def test_pick_folder_keeps_legacy_output_root(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            (base / "index.json").write_text("[]", encoding="utf-8")
            with patch("Backend.app._pick_folder_native", return_value=(False, tmp_dir, "")):
                resp = self.client.post(
                    "/api/system/pick-folder",
                    json={"urls": ["https://www.abc.com"]},
                )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["download_dir"], str(base.resolve()))
            self.assertFalse((base / "abc-web-scrapper").exists())

    def test_scrape_logs_prefers_subfolder_over_stale_legacy_root(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            (base / "run_log.json").write_text(json.dumps({"job_id": "legacy"}), encoding="utf-8")
            subfolder = base / "abc-web-scrapper"
            subfolder.mkdir()
            (subfolder / "run_log.json").write_text(json.dumps({"job_id": "sub"}), encoding="utf-8")
            resp = self.client.get(f"/api/scrape/logs?output_dir={tmp_dir}")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["job_id"], "sub")

    def test_media_clear_only_clears_effective_download_dir(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            older = base / "old-web-scrapper"
            newer = base / "new-web-scrapper"
            (older / "media").mkdir(parents=True)
            (newer / "media").mkdir(parents=True)
            old_file = older / "media" / "keep.png"
            new_file = newer / "media" / "drop.png"
            old_file.write_bytes(b"keep")
            new_file.write_bytes(b"drop")
            import os
            os.utime(older, (1000, 1000))
            os.utime(newer, (2000, 2000))

            resp = self.client.post(
                "/api/media/clear",
                json={"output_dir": tmp_dir, "delete_files": True},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(new_file.exists())
            self.assertTrue(old_file.exists())

    def test_media_download_handles_string_urls_without_multi(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            resp = self.client.post(
                "/api/media/download",
                json={"output_dir": tmp_dir, "urls": "https://www.abc.com"},
            )
            self.assertEqual(resp.status_code, 404)
            self.assertTrue((base / "abc-web-scrapper").is_dir())
            self.assertFalse((base / "multi-web-scrapper").exists())


if __name__ == "__main__":
    unittest.main()
