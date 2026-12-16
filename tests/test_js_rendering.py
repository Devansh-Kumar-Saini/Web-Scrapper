"""Tests for dynamic JS rendering, configurable wait conditions, and asset/analytics blocking."""

import logging
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from Backend.app import app
from Backend.crawler import Crawler
from Backend.fetcher import FetchResult
from Backend.renderer import PlaywrightRenderer, is_js_shell_html, should_block_request
from Backend.scraper import scrape_url


class TestRendererWaitAndBlocking(unittest.TestCase):
    def test_should_block_request_assets_and_analytics(self):
        self.assertTrue(should_block_request("image", "https://example.com/a.png"))
        self.assertTrue(should_block_request("font", "https://example.com/font.woff2"))
        self.assertTrue(should_block_request("media", "https://example.com/video.mp4"))
        self.assertTrue(should_block_request("script", "https://www.google-analytics.com/analytics.js"))
        self.assertTrue(should_block_request("xhr", "https://api.mixpanel.com/track"))
        self.assertFalse(should_block_request("script", "https://example.com/app.js"))
        self.assertFalse(should_block_request("fetch", "https://example.com/api/items"))

    def test_is_js_shell_html_heuristic(self):
        self.assertTrue(is_js_shell_html('<html><body><div id="root"></div></body></html>'))
        self.assertTrue(
            is_js_shell_html("<html><body><noscript>You need to enable JavaScript to run this app.</noscript></body></html>")
        )
        rich_html = "<html><body><article><p>" + ("word " * 50) + "</p></article></body></html>"
        self.assertFalse(is_js_shell_html(rich_html))

    def test_renderer_waits_and_asset_blocking_toggle(self):
        fake_page = MagicMock()
        fake_page.content.return_value = "<html><body><div class='loaded'>Dynamic</div></body></html>"
        fake_browser = MagicMock()
        fake_browser.new_page.return_value = fake_page

        renderer = PlaywrightRenderer(logging.getLogger("test_js"))
        renderer._browser = fake_browser
        fake_pw = types.ModuleType("playwright")

        with patch.dict(sys.modules, {"playwright": fake_pw}):
            html = renderer.render(
                "https://spa.example.com",
                timeout_ms=8000,
                wait_until="networkidle",
                wait_for_selector=".loaded",
                wait_timeout_ms=3000,
                block_assets=True,
            )
        self.assertIn("Dynamic", html)
        fake_page.route.assert_called_once()
        fake_page.goto.assert_called_once_with(
            "https://spa.example.com", wait_until="networkidle", timeout=8000
        )
        fake_page.wait_for_selector.assert_called_once_with(".loaded", timeout=3000)

        # Verify block_assets=False skips route aborting
        fake_page.reset_mock()
        with patch.dict(sys.modules, {"playwright": fake_pw}):
            renderer.render("https://spa.example.com", block_assets=False)
        fake_page.route.assert_not_called()


class TestScraperAndCrawlerJSMode(unittest.TestCase):
    def test_fast_http_vs_auto_and_forced_browser_rendering(self):
        spa_shell = '<html><body><div id="root"></div><script src="/bundle.js"></script></body></html>'
        fetcher = MagicMock()
        fetcher.session = MagicMock()
        fetcher.fetch.return_value = FetchResult(
            requested_url="https://spa.example.com",
            final_url="https://spa.example.com",
            html=spa_shell,
            status_code=200,
            content_type="text/html",
        )
        renderer = MagicMock()
        renderer.render.return_value = "<html><body><h1>Rendered SPA</h1><p>Loaded via JS</p></body></html>"

        # Fast HTTP mode (render_js=False, auto_render_js=False)
        doc_fast = scrape_url("https://spa.example.com", render_js=False, fetcher=fetcher, renderer=renderer)
        renderer.render.assert_not_called()
        self.assertNotIn("Loaded via JS", doc_fast.text)

        # Auto-render mode detects SPA shell and renders with wait options
        doc_auto = scrape_url(
            "https://spa.example.com",
            auto_render_js=True,
            wait_until="networkidle",
            wait_for_selector="h1",
            fetcher=fetcher,
            renderer=renderer,
        )
        renderer.render.assert_called_once()
        self.assertIn("Loaded via JS", doc_auto.text)

        # Crawler per-job mode with wait_for_selector
        renderer.reset_mock()
        crawler = Crawler(
            max_depth=0,
            max_pages=2,
            same_domain=True,
            logger=logging.getLogger("test_js_crawler"),
            concurrency=1,
            fetcher=fetcher,
            renderer=renderer,
            render_js=True,
            wait_until="load",
            wait_for_selector="h1",
            wait_timeout_ms=2500,
            render_timeout_ms=9000,
            block_assets=False,
        )
        pages = list(crawler.crawl(["https://spa.example.com"]))
        self.assertEqual(len(pages), 1)
        self.assertIn("Loaded via JS", pages[0].html)
        renderer.render.assert_called_once_with(
            "https://spa.example.com/",
            timeout_ms=9000,
            wait_until="load",
            wait_for_selector="h1",
            wait_timeout_ms=2500,
            block_assets=False,
            infinite_scroll=False,
            max_scrolls=10,
            scroll_pause_ms=800,
            next_page_selector=None,
        )


class TestJSRenderingAPI(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_scrape_and_start_validate_and_forward_js_options(self):
        bad = self.client.post(
            "/api/scrape",
            json={"url": "https://example.com", "wait_until": "invalid_state"},
        )
        self.assertEqual(bad.status_code, 400)

        bad_start = self.client.post(
            "/api/scrape/start",
            json={"urls": ["https://example.com"], "wait_until": "bogus"},
        )
        self.assertEqual(bad_start.status_code, 400)

        with patch("Backend.app.job_manager.start_crawl", return_value=(True, "ok")) as mock_start:
            resp = self.client.post(
                "/api/scrape/start",
                json={
                    "urls": ["https://spa.example.com"],
                    "render_js": True,
                    "wait_until": "networkidle",
                    "wait_for_selector": ".ready",
                    "wait_timeout_ms": 4000,
                    "render_timeout_ms": 20000,
                    "block_assets": False,
                    "auto_render_js": True,
                },
            )
        self.assertEqual(resp.status_code, 200)
        kwargs = mock_start.call_args.kwargs
        self.assertTrue(kwargs["render_js"])
        self.assertEqual(kwargs["wait_until"], "networkidle")
        self.assertEqual(kwargs["wait_for_selector"], ".ready")
        self.assertEqual(kwargs["wait_timeout_ms"], 4000)
        self.assertEqual(kwargs["render_timeout_ms"], 20000)
        self.assertFalse(kwargs["block_assets"])
        self.assertTrue(kwargs["auto_render_js"])


if __name__ == "__main__":
    unittest.main()
