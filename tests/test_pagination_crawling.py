"""Tests for pagination, link crawling, depth/page limits, infinite scroll, and deduplication."""

import logging
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from Backend.app import JobManager, app
from Backend.crawler import (
    Crawler,
    find_next_page_urls,
    next_page_from_pattern,
    normalize_url,
)
from Backend.extractor import extract_structured
from Backend.fetcher import FetchError, FetchResult
from Backend.renderer import PlaywrightRenderer
from Backend.scraper import scrape_url
from Backend.state import CrawlStore, DeltaCache


def _make_fetcher(pages_map: dict[str, FetchResult | Exception]):
    fetcher = MagicMock()
    fetcher.session = MagicMock()

    def _fetch(url: str):
        norm = normalize_url(url)
        val = pages_map.get(url) or pages_map.get(norm)
        if val is None:
            raise FetchError(f"404 Not Found: {url}", url=url, status_code=404, error_type="http_404")
        if isinstance(val, Exception):
            raise val
        return val

    fetcher.fetch.side_effect = _fetch
    return fetcher


class TestPaginationHelpers(unittest.TestCase):
    def test_find_next_page_rel_button_and_disabled(self):
        html_rel = '<html><head><link rel="next" href="/list?page=2"></head><body></body></html>'
        self.assertEqual(
            find_next_page_urls(html_rel, "https://example.com/list?page=1"),
            ["https://example.com/list?page=2"],
        )

        html_btn = """
        <html><body>
          <nav class="pagination">
            <button data-href="/list?page=2">Next</button>
          </nav>
        </body></html>
        """
        self.assertEqual(
            find_next_page_urls(html_btn, "https://example.com/list?page=1"),
            ["https://example.com/list?page=2"],
        )

        html_disabled = """
        <html><body>
          <nav class="pagination">
            <a class="next disabled" href="/list?page=3" aria-disabled="true">Next</a>
            <button disabled data-href="/list?page=3">Next</button>
          </nav>
        </body></html>
        """
        self.assertEqual(
            find_next_page_urls(html_disabled, "https://example.com/list?page=2"),
            [],
        )

    def test_find_next_page_numbered_and_custom_selector(self):
        html_numbered = """
        <html><body>
          <div class="pagination">
            <span class="active">1</span>
            <a href="/catalog?page=2">2</a>
            <a href="/catalog?page=3">3</a>
          </div>
        </body></html>
        """
        self.assertEqual(
            find_next_page_urls(html_numbered, "https://example.com/catalog"),
            ["https://example.com/catalog?page=2"],
        )

        html_custom = '<html><body><a class="more-items" href="/items/p2">More</a></body></html>'
        self.assertEqual(
            find_next_page_urls(html_custom, "https://example.com/items", next_page_selector="a.more-items"),
            ["https://example.com/items/p2"],
        )

    def test_next_page_from_pattern(self):
        self.assertEqual(
            next_page_from_pattern("https://example.com/items", "?page={page}"),
            "https://example.com/items?page=2",
        )
        self.assertEqual(
            next_page_from_pattern("https://example.com/items?page=2", "?page={page}"),
            "https://example.com/items?page=3",
        )
        self.assertEqual(
            next_page_from_pattern("https://example.com/items?sort=asc", "page"),
            "https://example.com/items?page=2&sort=asc",
        )
        self.assertEqual(
            next_page_from_pattern("https://example.com/blog/page/2"),
            "https://example.com/blog/page/3",
        )

    def test_normalize_url_canonicalization(self):
        self.assertEqual(
            normalize_url("HTTPS://Example.COM:443/docs/?b=2&a=1#sec"),
            normalize_url("https://example.com/docs?a=1&b=2"),
        )
        self.assertEqual(
            normalize_url("http://example.com:80/"),
            "http://example.com/",
        )


class TestInfiniteScroll(unittest.TestCase):
    def test_renderer_infinite_scroll_stops_when_height_stabilizes(self):
        fake_page = MagicMock()
        heights = [1000, 1800, 1800, 2400, 2400, 2400]
        idx = {"i": 0}

        def _eval(script: str):
            if "scrollHeight" in script and "scrollTo" not in script:
                val = heights[min(idx["i"], len(heights) - 1)]
                idx["i"] += 1
                return val
            return None

        fake_page.evaluate.side_effect = _eval
        fake_page.content.return_value = "<html><body><div>Item 1</div><div>Item 2</div></body></html>"
        fake_browser = MagicMock()
        fake_browser.new_page.return_value = fake_page

        renderer = PlaywrightRenderer(logging.getLogger("test_scroll"))
        renderer._browser = fake_browser

        fake_playwright_mod = types.ModuleType("playwright")
        with patch.dict(sys.modules, {"playwright": fake_playwright_mod}):
            html = renderer.render(
                "https://example.com/feed",
                infinite_scroll=True,
                max_scrolls=10,
                scroll_pause_ms=50,
            )

        self.assertIn("Item 2", html)
        scroll_calls = [
            call for call in fake_page.evaluate.call_args_list if "window.scrollTo" in str(call)
        ]
        self.assertEqual(len(scroll_calls), 3)

    def test_scrape_url_passes_infinite_scroll(self):
        fetcher = _make_fetcher({
            "https://example.com/feed": FetchResult(
                requested_url="https://example.com/feed",
                final_url="https://example.com/feed",
                html="<html><body>Initial</body></html>",
                status_code=200,
                content_type="text/html",
            )
        })
        renderer = MagicMock()
        renderer.render.return_value = "<html><body><h1>Feed</h1><p>Scrolled item</p></body></html>"

        doc = scrape_url(
            "https://example.com/feed",
            infinite_scroll=True,
            max_scrolls=4,
            scroll_pause_ms=100,
            fetcher=fetcher,
            renderer=renderer,
        )
        renderer.render.assert_called_once_with(
            "https://example.com/feed",
            infinite_scroll=True,
            max_scrolls=4,
            scroll_pause_ms=100,
        )
        self.assertIn("Scrolled item", doc.text)


class TestPaginationAndCrawling(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_pagination_crawl")

    def test_multi_page_pagination_and_record_dedup_at_depth_zero(self):
        pages = {
            "https://example.com/list?page=1": FetchResult(
                requested_url="https://example.com/list?page=1",
                final_url="https://example.com/list?page=1",
                html="""<html><body>
                    <div class="item">Alpha</div><span class="price">$10</span>
                    <div class="item">Beta</div><span class="price">$10</span>
                    <a rel="next" href="/list?page=2">Next</a>
                    <a href="/outside-link">Other</a>
                </body></html>""",
                status_code=200,
                content_type="text/html",
            ),
            "https://example.com/list?page=2": FetchResult(
                requested_url="https://example.com/list?page=2",
                final_url="https://example.com/list?page=2",
                html="""<html><body>
                    <div class="item">Beta</div><span class="price">$10</span>
                    <div class="item">Gamma</div><span class="price">$10</span>
                    <a rel="next" href="/list?page=3">Next</a>
                </body></html>""",
                status_code=200,
                content_type="text/html",
            ),
            # Page 3 repeats only already-seen records -> should stop cleanly without duplicating.
            "https://example.com/list?page=3": FetchResult(
                requested_url="https://example.com/list?page=3",
                final_url="https://example.com/list?page=3",
                html="""<html><body>
                    <div class="item">Alpha</div><span class="price">$10</span>
                    <div class="item">Gamma</div><span class="price">$10</span>
                </body></html>""",
                status_code=200,
                content_type="text/html",
            ),
            "https://example.com/outside-link": FetchResult(
                requested_url="https://example.com/outside-link",
                final_url="https://example.com/outside-link",
                html="<html><body>Should not crawl at depth 0</body></html>",
                status_code=200,
                content_type="text/html",
            ),
        }

        def proc(url, html, depth):
            return extract_structured(
                html,
                url=url,
                schema={
                    "items": {"selector": ".item", "all": True},
                    "prices": {"selector": ".price", "all": True},
                },
            )

        for concurrency in (1, 2):
            crawler = Crawler(
                max_depth=0,
                max_pages=10,
                same_domain=True,
                logger=self.logger,
                concurrency=concurrency,
                fetcher=_make_fetcher(pages),
                follow_pagination=True,
                deduplicate_records=True,
                page_processor=proc,
            )
            crawled = list(crawler.crawl(["https://example.com/list?page=1"]))
            self.assertEqual(
                [p.url for p in crawled],
                ["https://example.com/list?page=1", "https://example.com/list?page=2"],
            )
            self.assertEqual(crawled[0].extracted_document.schema["items"], ["Alpha", "Beta"])
            # Gamma shares price $10 with Beta, so row tuple ("Gamma", "$10") is preserved while ("Beta", "$10") is deduped.
            self.assertEqual(crawled[1].extracted_document.schema["items"], ["Gamma"])
            self.assertEqual(crawled[1].extracted_document.schema["prices"], ["$10"])

    def test_url_pattern_pagination_stops_on_404_and_max_pagination_pages(self):
        pages = {
            f"https://example.com/posts?page={i}": FetchResult(
                requested_url=f"https://example.com/posts?page={i}",
                final_url=f"https://example.com/posts?page={i}",
                html=f"<html><body><h1>Page {i}</h1><p>Post {i}</p></body></html>",
                status_code=200,
                content_type="text/html",
            )
            for i in range(1, 5)
        }
        crawler = Crawler(
            max_depth=0,
            max_pages=10,
            same_domain=True,
            logger=self.logger,
            concurrency=1,
            fetcher=_make_fetcher(pages),
            pagination_pattern="https://example.com/posts?page={page}",
        )
        crawled = list(crawler.crawl(["https://example.com/posts?page={page}"]))
        self.assertEqual(len(crawled), 4)

        crawler_capped = Crawler(
            max_depth=0,
            max_pages=10,
            same_domain=True,
            logger=self.logger,
            concurrency=1,
            fetcher=_make_fetcher(pages),
            pagination_pattern="?page={page}",
            max_pagination_pages=1,
        )
        crawled_capped = list(crawler_capped.crawl(["https://example.com/posts?page=1"]))
        self.assertEqual(
            [p.url for p in crawled_capped],
            ["https://example.com/posts?page=1", "https://example.com/posts?page=2"],
        )

    def test_redirect_loop_dedup_in_persistent_and_in_memory(self):
        pages = {
            "https://example.com/feed?page=1": FetchResult(
                requested_url="https://example.com/feed?page=1",
                final_url="https://example.com/feed?page=1",
                html='<html><body><a rel="next" href="/feed?page=2">Next</a></body></html>',
                status_code=200,
                content_type="text/html",
            ),
            # Page 2 redirects back to Page 1!
            "https://example.com/feed?page=2": FetchResult(
                requested_url="https://example.com/feed?page=2",
                final_url="https://example.com/feed?page=1",
                html='<html><body><a rel="next" href="/feed?page=2">Next</a></body></html>',
                status_code=200,
                content_type="text/html",
            ),
        }

        crawler = Crawler(
            max_depth=0,
            max_pages=10,
            same_domain=True,
            logger=self.logger,
            concurrency=1,
            fetcher=_make_fetcher(pages),
            follow_pagination=True,
        )
        crawled = list(crawler.crawl(["https://example.com/feed?page=1"]))
        self.assertEqual([p.url for p in crawled], ["https://example.com/feed?page=1"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = CrawlStore(Path(tmp_dir) / "state.db")
            try:
                pcrawler = Crawler(
                    max_depth=0,
                    max_pages=10,
                    same_domain=True,
                    logger=self.logger,
                    concurrency=1,
                    fetcher=_make_fetcher(pages),
                    follow_pagination=True,
                    store=store,
                    job_id="redir-job",
                )
                pcrawled = list(pcrawler.crawl(["https://example.com/feed?page=1"]))
                self.assertEqual([p.url for p in pcrawled], ["https://example.com/feed?page=1"])
                qstats = store.queue_stats("redir-job")
                self.assertEqual(qstats["pending"], 0)
                self.assertEqual(qstats["claimed"], 0)
            finally:
                store.close()

    def test_max_pages_max_depth_same_domain_and_filters(self):
        pages = {
            "https://example.com/": FetchResult(
                requested_url="https://example.com/",
                final_url="https://example.com/",
                html="""<html><body>
                    <a href="/docs/a">A</a>
                    <a href="/docs/secret">Secret</a>
                    <a href="/blog/post">Blog</a>
                    <a href="https://other.example.org/docs/ext">External</a>
                </body></html>""",
                status_code=200,
                content_type="text/html",
            ),
            "https://example.com/docs/a": FetchResult(
                requested_url="https://example.com/docs/a",
                final_url="https://example.com/docs/a",
                html='<html><body><a href="/docs/b">B</a></body></html>',
                status_code=200,
                content_type="text/html",
            ),
            "https://example.com/docs/b": FetchResult(
                requested_url="https://example.com/docs/b",
                final_url="https://example.com/docs/b",
                html="<html><body>Deep B</body></html>",
                status_code=200,
                content_type="text/html",
            ),
        }

        crawler = Crawler(
            max_depth=1,
            max_pages=5,
            same_domain=True,
            include_patterns=["*/docs/*"],
            exclude_patterns=["*secret*"],
            logger=self.logger,
            concurrency=2,
            fetcher=_make_fetcher(pages),
        )
        crawled = list(crawler.crawl(["https://example.com/"]))
        self.assertEqual(
            {p.url for p in crawled},
            {"https://example.com/", "https://example.com/docs/a"},
        )

        # Seed cap enforcement when seeds exceed max_pages
        capped = Crawler(
            max_depth=1,
            max_pages=1,
            same_domain=True,
            logger=self.logger,
            concurrency=1,
            fetcher=_make_fetcher(pages),
        )
        self.assertEqual(
            len(list(capped.crawl(["https://example.com/", "https://example.com/docs/a"]))),
            1,
        )

    def test_cached_links_respect_max_depth_on_304(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "state.db"
            delta = DeltaCache(db_path)
            delta.record(
                "https://example.com/",
                hash_value="h1",
                etag='"e1"',
                links=["https://example.com/sub"],
            )
            fetcher = _make_fetcher({
                "https://example.com/": FetchResult(
                    requested_url="https://example.com/",
                    final_url="https://example.com/",
                    html="",
                    status_code=304,
                    content_type="text/html",
                    not_modified=True,
                    etag='"e1"',
                    content_hash="h1",
                ),
            })
            try:
                crawler = Crawler(
                    max_depth=0,
                    max_pages=5,
                    same_domain=True,
                    logger=self.logger,
                    concurrency=2,
                    fetcher=fetcher,
                    delta=delta,
                )
                pages = list(crawler.crawl(["https://example.com/"]))
                self.assertEqual([p.url for p in pages], ["https://example.com/"])
            finally:
                delta.close()

    def test_stop_event_halts_pagination_cleanly(self):
        stop_event = threading.Event()
        pages = {
            f"https://example.com/list?page={i}": FetchResult(
                requested_url=f"https://example.com/list?page={i}",
                final_url=f"https://example.com/list?page={i}",
                html=f'<html><body>Page {i}<a rel="next" href="/list?page={i + 1}">Next</a></body></html>',
                status_code=200,
                content_type="text/html",
            )
            for i in range(1, 6)
        }

        def on_page(p):
            if p.url.endswith("page=2"):
                stop_event.set()

        crawler = Crawler(
            max_depth=0,
            max_pages=10,
            same_domain=True,
            logger=self.logger,
            stop_event=stop_event,
            on_page_crawled=on_page,
            concurrency=1,
            fetcher=_make_fetcher(pages),
            follow_pagination=True,
        )
        crawled = list(crawler.crawl(["https://example.com/list?page=1"]))
        self.assertEqual(
            [p.url for p in crawled],
            ["https://example.com/list?page=1", "https://example.com/list?page=2"],
        )


class TestPaginationAPI(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_api_scrape_passes_infinite_scroll(self):
        doc = extract_structured("<html><body><h1>Feed</h1></body></html>", url="https://example.com/feed")
        with patch("Backend.app.scrape_url", return_value=doc) as mock_scrape:
            resp = self.client.post(
                "/api/scrape",
                json={
                    "url": "https://example.com/feed",
                    "infinite_scroll": True,
                    "max_scrolls": 5,
                    "scroll_pause_ms": 250,
                },
            )
        self.assertEqual(resp.status_code, 200)
        kwargs = mock_scrape.call_args.kwargs
        self.assertTrue(kwargs["infinite_scroll"])
        self.assertEqual(kwargs["max_scrolls"], 5)
        self.assertEqual(kwargs["scroll_pause_ms"], 250)

    def test_api_start_passes_and_validates_pagination_options(self):
        bad_resp = self.client.post(
            "/api/scrape/start",
            json={"urls": ["https://example.com"], "next_page_selector": "a[[["},
        )
        self.assertEqual(bad_resp.status_code, 400)

        with patch("Backend.app.job_manager.start_crawl", return_value=(True, "ok")) as mock_start:
            resp = self.client.post(
                "/api/scrape/start",
                json={
                    "urls": ["https://example.com/list?page=1"],
                    "follow_pagination": True,
                    "pagination_pattern": "?page={page}",
                    "next_page_selector": "a.next",
                    "max_pagination_pages": 5,
                    "infinite_scroll": True,
                    "max_scrolls": 4,
                    "deduplicate_records": True,
                },
            )
        self.assertEqual(resp.status_code, 200)
        kwargs = mock_start.call_args.kwargs
        self.assertTrue(kwargs["follow_pagination"])
        self.assertEqual(kwargs["pagination_pattern"], "?page={page}")
        self.assertEqual(kwargs["next_page_selector"], "a.next")
        self.assertEqual(kwargs["max_pagination_pages"], 5)
        self.assertTrue(kwargs["infinite_scroll"])
        self.assertEqual(kwargs["max_scrolls"], 4)
        self.assertTrue(kwargs["deduplicate_records"])

    def test_job_manager_start_crawl_with_pagination_end_to_end(self):
        pages = {
            "https://example.com/items?page=1": FetchResult(
                requested_url="https://example.com/items?page=1",
                final_url="https://example.com/items?page=1",
                html='<html><head><title>P1</title></head><body><p>Page 1</p><a rel="next" href="/items?page=2">Next</a></body></html>',
                status_code=200,
                content_type="text/html",
            ),
            "https://example.com/items?page=2": FetchResult(
                requested_url="https://example.com/items?page=2",
                final_url="https://example.com/items?page=2",
                html="<html><head><title>P2</title></head><body><p>Page 2</p></body></html>",
                status_code=200,
                content_type="text/html",
            ),
        }
        fake_fetcher = _make_fetcher(pages)
        with tempfile.TemporaryDirectory() as tmp_dir, patch("Backend.crawler.Fetcher", return_value=fake_fetcher):
            manager = JobManager()
            ok, msg = manager.start_crawl(
                urls=["https://example.com/items?page=1"],
                depth=0,
                max_pages=5,
                same_domain=True,
                output_dir=tmp_dir,
                output_format="json",
                concurrency=1,
                delay=0.0,
                follow_pagination=True,
                checkpoint=False,
            )
            self.assertTrue(ok, msg)
            manager.worker_thread.join(timeout=5.0)
            snap = manager.get_snapshot()
            self.assertEqual(snap["status"], "completed")
            self.assertEqual(snap["pages_crawled"], 2)
            self.assertEqual(snap["pages_saved"], 2)


if __name__ == "__main__":
    unittest.main()
