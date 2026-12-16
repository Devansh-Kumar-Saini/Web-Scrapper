"""Tests for per-domain rate limiting, exponential backoff, UA rotation, and proxy pool."""

import logging
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from Backend.app import app
from Backend.crawler import Crawler
from Backend.fetcher import USER_AGENTS, Fetcher, FetchError, ProxyPool, parse_proxy_pool
from Backend.retry import AdaptiveRateLimiter


class TestProxyPoolAndRateLimiter(unittest.TestCase):
    def test_parse_proxy_pool_and_rotation_with_health(self):
        pool_list = parse_proxy_pool("http://p1:8080, http://p2:8080\nhttp://p1:8080", single_proxy="http://p0:8080")
        self.assertEqual(pool_list, ["http://p0:8080", "http://p1:8080", "http://p2:8080"])

        pool = ProxyPool(["http://p1:8080", "http://p2:8080"], cooldown_seconds=10.0)
        # Per-domain round robin
        self.assertEqual(pool.next_proxy("a.com"), "http://p1:8080")
        self.assertEqual(pool.next_proxy("a.com"), "http://p2:8080")
        self.assertEqual(pool.next_proxy("b.com"), "http://p1:8080")

        # Mark p1 unhealthy after 2 failures -> skipped for healthy p2
        pool.record_failure("http://p1:8080")
        pool.record_failure("http://p1:8080")
        self.assertEqual(pool.next_proxy("a.com"), "http://p2:8080")
        self.assertEqual(pool.next_proxy("a.com"), "http://p2:8080")
        snap = pool.snapshot()
        self.assertFalse(snap["http://p1:8080"]["healthy"])
        self.assertTrue(snap["http://p2:8080"]["healthy"])

        # Recovery on success
        pool.record_success("http://p1:8080")
        self.assertTrue(pool.snapshot()["http://p1:8080"]["healthy"])

    def test_adaptive_rate_limiter_backs_off_from_zero_delay(self):
        limiter = AdaptiveRateLimiter(base_delay=0.0, max_delay=5.0)
        self.assertEqual(limiter.delay_for("example.com"), 0.0)
        new_delay = limiter.record_throttle("example.com")
        self.assertGreater(new_delay, 0.0)


class TestFetcherRetryProxyAndConcurrency(unittest.TestCase):
    def test_retries_429_and_5xx_with_proxy_and_ua_rotation(self):
        session = MagicMock()
        seen_proxies = []
        seen_uas = []

        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "0.01"}, text="rate limited", url="https://api.example.com/1")
        resp_503 = MagicMock(status_code=503, headers={}, text="unavailable", url="https://api.example.com/1")
        resp_200 = MagicMock(status_code=200, headers={"Content-Type": "text/html"}, text="<html><body>OK</body></html>", url="https://api.example.com/1")
        responses = [resp_429, resp_503, resp_200]

        def _get(url, **kwargs):
            seen_proxies.append(kwargs.get("proxies", {}).get("http"))
            seen_uas.append(kwargs.get("headers", {}).get("User-Agent"))
            return responses.pop(0)

        session.get.side_effect = _get
        fetcher = Fetcher(
            logger=logging.getLogger("test_retry_proxy"),
            respect_robots=False,
            session=session,
            delay=0.0,
            proxies=["http://p1:8080", "http://p2:8080"],
            rotate_user_agent=True,
            max_retries=2,
            backoff_base=0.01,
            backoff_max=0.05,
        )
        result = fetcher.fetch("https://api.example.com/1")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(seen_proxies, ["http://p1:8080", "http://p2:8080", "http://p1:8080"])
        self.assertTrue(all(ua in USER_AGENTS for ua in seen_uas))

    def test_non_retryable_404_fails_immediately(self):
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=404, headers={}, text="not found", url="https://example.com/x")
        fetcher = Fetcher(
            logger=logging.getLogger("test_404"),
            respect_robots=False,
            session=session,
            delay=0.0,
            max_retries=3,
            backoff_base=0.01,
        )
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch("https://example.com/x")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(session.get.call_count, 1)

    def test_per_domain_concurrency_limit(self):
        session = MagicMock()
        lock = threading.Lock()
        in_flight = {"count": 0, "max": 0}

        def _get(url, **kwargs):
            with lock:
                in_flight["count"] += 1
                in_flight["max"] = max(in_flight["max"], in_flight["count"])
            time.sleep(0.03)
            with lock:
                in_flight["count"] -= 1
            return MagicMock(status_code=200, headers={"Content-Type": "text/html"}, text="<html><body>OK</body></html>", url=url)

        session.get.side_effect = _get
        fetcher = Fetcher(
            logger=logging.getLogger("test_domain_sem"),
            respect_robots=False,
            session=session,
            delay=0.0,
            per_domain_concurrency=1,
        )
        threads = [
            threading.Thread(target=fetcher.fetch, args=(f"https://example.com/{i}",))
            for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(in_flight["max"], 1)


class TestRateLimitProxyAPI(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_start_forwards_proxy_pool_ua_rotation_and_domain_concurrency(self):
        with patch("Backend.app.job_manager.start_crawl", return_value=(True, "ok")) as mock_start:
            resp = self.client.post(
                "/api/scrape/start",
                json={
                    "urls": ["https://example.com"],
                    "proxies": ["http://p1:8080", "http://p2:8080"],
                    "rotate_user_agent": True,
                    "per_domain_concurrency": 2,
                    "backoff_base": 0.5,
                    "backoff_max": 12.0,
                    "max_retries": 4,
                    "delay": 0.3,
                },
            )
        self.assertEqual(resp.status_code, 200)
        kwargs = mock_start.call_args.kwargs
        self.assertIn("http://p1:8080", kwargs["proxies"])
        self.assertIn("http://p2:8080", kwargs["proxies"])
        self.assertTrue(kwargs["rotate_user_agent"])
        self.assertEqual(kwargs["per_domain_concurrency"], 2)
        self.assertEqual(kwargs["backoff_base"], 0.5)
        self.assertEqual(kwargs["backoff_max"], 12.0)

    def test_crawler_initializes_fetcher_with_pool_and_ua_rotation(self):
        crawler = Crawler(
            max_depth=0,
            max_pages=2,
            same_domain=True,
            logger=logging.getLogger("test_c_init"),
            proxies=["http://p1:8080", "http://p2:8080"],
            rotate_user_agent=True,
            per_domain_concurrency=2,
        )
        self.assertEqual(len(crawler.fetcher.proxy_pool), 2)
        self.assertTrue(crawler.fetcher.rotate_user_agent)
        self.assertEqual(crawler.fetcher.per_domain_concurrency, 2)
        crawler.fetcher.close()


if __name__ == "__main__":
    unittest.main()
