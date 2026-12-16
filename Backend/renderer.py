"""Lazy, reusable Playwright renderer for JavaScript-heavy pages."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from urllib.parse import urlparse

try:
    from .config import RENDER_TIMEOUT_MS, USER_AGENT
except ImportError:  # pragma: no cover - direct script execution
    from config import RENDER_TIMEOUT_MS, USER_AGENT


VALID_WAIT_UNTIL = ("domcontentloaded", "load", "networkidle", "commit")
_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_ANALYTICS_DOMAINS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "googlesyndication.com",
    "connect.facebook.net",
    "analytics.facebook.com",
    "segment.io",
    "api.segment.io",
    "mixpanel.com",
    "hotjar.com",
    "clarity.ms",
    "amplitude.com",
    "plausible.io",
    "posthog.com",
    "sentry.io",
)
_RE_STRIP_TAGS = re.compile(r"<(?:script|style|noscript)\b[^>]*>.*?</(?:script|style|noscript)>", re.I | re.S)
_RE_HTML_TAGS = re.compile(r"<[^>]+>")
_RE_SPA_MARKERS = re.compile(
    r'id=["\'](?:root|app|__next|__nuxt)["\']|data-reactroot|ng-app|ng-version|'
    r"enable javascript|requires javascript|javascript is required",
    re.I,
)


def should_block_request(resource_type: str, url: str = "") -> bool:
    """Return True for heavy static assets and analytics/tracker endpoints."""
    if resource_type in _BLOCKED_RESOURCE_TYPES:
        return True
    if url:
        host = (urlparse(url).hostname or "").lower()
        if host and any(host == domain or host.endswith("." + domain) for domain in _ANALYTICS_DOMAINS):
            return True
    return False


def is_js_shell_html(html: str) -> bool:
    """Heuristic detecting empty SPA shells that likely require JS rendering."""
    if not html:
        return True
    cleaned = _RE_STRIP_TAGS.sub(" ", html)
    visible_text = " ".join(_RE_HTML_TAGS.sub(" ", cleaned).split())
    if len(visible_text) >= 160:
        return False
    return bool(_RE_SPA_MARKERS.search(html)) or len(visible_text) < 40


class PlaywrightRenderer:
    """Owns a single Chromium instance and reuses pages for each render.

    Playwright is imported lazily so the scraper keeps working without it, and
    the browser is only launched on the first render request.
    """

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self._playwright_ctx = None
        self._playwright = None
        self._browser = None

    def _get_browser(self):
        if self._browser is not None:
            return self._browser

        from playwright.sync_api import sync_playwright

        if self._playwright_ctx is None:
            self._playwright_ctx = sync_playwright()
            self._playwright = self._playwright_ctx.start()

        launch_args = [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ]

        try:
            self._browser = self._playwright.chromium.launch(headless=True, args=launch_args)
        except Exception as launch_exc:
            err_msg = str(launch_exc)
            if "Executable doesn't exist" in err_msg or "playwright install" in err_msg:
                self.logger.warning("Chromium executable missing. Attempting on-demand `playwright install chromium`...")
                result = subprocess.run(
                    [sys.executable, "-m", "playwright", "install", "chromium"],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if result.returncode == 0:
                    self.logger.info("Chromium successfully installed on-demand.")
                    self._browser = self._playwright.chromium.launch(headless=True, args=launch_args)
                else:
                    self.logger.error("Failed to install Chromium on-demand: %s", result.stderr)
                    raise
            else:
                raise
        return self._browser

    def render(
        self,
        url: str,
        timeout_ms: int | None = None,
        *,
        wait_until: str = "domcontentloaded",
        wait_for_selector: str | None = None,
        wait_timeout_ms: int | None = None,
        block_assets: bool = True,
        infinite_scroll: bool = False,
        max_scrolls: int = 10,
        scroll_pause_ms: int = 800,
        next_page_selector: str | None = None,
    ) -> str | None:
        """Return the rendered HTML for ``url``, or None when rendering fails."""
        try:
            import playwright  # noqa: F401
        except ImportError:
            self.logger.warning(
                "JavaScript rendering unavailable; install with "
                "`pip install playwright && playwright install chromium`."
            )
            return None

        normalized_wait = (wait_until or "domcontentloaded").strip().lower()
        if normalized_wait not in VALID_WAIT_UNTIL:
            normalized_wait = "domcontentloaded"
        effective_timeout = max(500, int(timeout_ms or RENDER_TIMEOUT_MS))
        selector_timeout = max(200, int(wait_timeout_ms or effective_timeout))

        try:
            browser = self._get_browser()
            page = browser.new_page(user_agent=USER_AGENT)
            try:
                if block_assets:
                    # Block heavy assets and analytics trackers to render fast and keep memory low.
                    page.route(
                        "**/*",
                        lambda route: route.abort()
                        if should_block_request(route.request.resource_type, getattr(route.request, "url", ""))
                        else route.continue_(),
                    )
                page.goto(
                    url,
                    wait_until=normalized_wait,
                    timeout=effective_timeout,
                )
                if normalized_wait != "networkidle":
                    try:
                        page.wait_for_load_state(
                            "networkidle",
                            timeout=min(effective_timeout, int(wait_timeout_ms or 1500)),
                        )
                    except Exception:
                        pass

                if wait_for_selector:
                    try:
                        page.wait_for_selector(wait_for_selector.strip(), timeout=selector_timeout)
                    except Exception as wait_exc:
                        self.logger.warning(
                            "wait_for_selector '%s' timed out on %s: %s",
                            wait_for_selector,
                            url,
                            wait_exc,
                        )

                if infinite_scroll:
                    pause_ms = max(50, int(scroll_pause_ms))
                    for _ in range(max(1, int(max_scrolls))):
                        prev_height = page.evaluate("document.body ? document.body.scrollHeight : 0") or 0
                        page.evaluate("window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
                        page.wait_for_timeout(pause_ms)
                        try:
                            page.wait_for_load_state("networkidle", timeout=1000)
                        except Exception:
                            pass

                        clicked = False
                        if next_page_selector:
                            try:
                                loc = page.locator(next_page_selector).first
                                if loc.is_visible() and loc.is_enabled():
                                    href = (loc.get_attribute("href") or "").strip()
                                    if not href or href.startswith(("#", "javascript:")):
                                        loc.click(timeout=2000)
                                        clicked = True
                                        page.wait_for_timeout(pause_ms)
                            except Exception:
                                pass

                        new_height = page.evaluate("document.body ? document.body.scrollHeight : 0") or 0
                        if new_height <= prev_height and not clicked:
                            break

                return page.content()
            finally:
                page.close()
        except Exception as exc:
            self.logger.warning("JavaScript rendering failed for %s: %s", url, exc)
            return None

    def close(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright_ctx is not None:
            try:
                self._playwright_ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._playwright_ctx = None
            self._playwright = None

    def __enter__(self) -> PlaywrightRenderer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
