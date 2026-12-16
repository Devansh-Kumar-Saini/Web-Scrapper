"""Polite breadth-first website crawling with optional durable checkpoints."""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

try:
    from .config import (
        DEFAULT_BACKOFF_BASE,
        DEFAULT_BACKOFF_MAX,
        DEFAULT_CIRCUIT_COOLDOWN,
        DEFAULT_CIRCUIT_THRESHOLD,
        DEFAULT_MAX_RETRIES,
        REQUEST_DELAY_SECONDS,
        SKIPPED_EXTENSIONS,
    )
    from .fetcher import Fetcher, FetchError, NonHtmlContent, RobotsDisallowed
    from .filters import URLFilter
    from .renderer import PlaywrightRenderer, is_js_shell_html
    from .retry import RetryPolicy, classify_error
    from .sitemap import discover_sitemap_urls, fetch_sitemap_entries, fetch_sitemap_urls
    from .state import CrawlStore, DeltaCache
except ImportError:  # pragma: no cover - direct script execution
    from config import (
        DEFAULT_BACKOFF_BASE,
        DEFAULT_BACKOFF_MAX,
        DEFAULT_CIRCUIT_COOLDOWN,
        DEFAULT_CIRCUIT_THRESHOLD,
        DEFAULT_MAX_RETRIES,
        REQUEST_DELAY_SECONDS,
        SKIPPED_EXTENSIONS,
    )
    from fetcher import Fetcher, FetchError, NonHtmlContent, RobotsDisallowed
    from filters import URLFilter
    from renderer import PlaywrightRenderer, is_js_shell_html
    from retry import RetryPolicy, classify_error
    from sitemap import discover_sitemap_urls, fetch_sitemap_entries, fetch_sitemap_urls
    from state import CrawlStore, DeltaCache


@dataclass
class Page:
    url: str
    depth: int
    title: str
    html: str
    extracted_document: Any = None
    status_code: int = 0
    content_hash: str = ""
    changed: bool = True
    unchanged: bool = False


def normalize_url(url: str) -> str:
    url, _ = urldefrag(url.strip())
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if (scheme == "http" and netloc.endswith(":80")) or (scheme == "https" and netloc.endswith(":443")):
        netloc = netloc.rsplit(":", 1)[0]
    path = parsed.path or "/"
    # Treat /about-us and /about-us/ as the same page so crawls do not duplicate content.
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query = parsed.query
    if "&" in query:
        query = urlencode(sorted(parse_qsl(query, keep_blank_values=True)))
    return urlunparse((scheme, netloc, path, parsed.params, query, ""))


def _root_domain(url: str) -> str:
    return urlparse(url).hostname or ""


def _is_html_candidate(url: str) -> bool:
    suffix = PurePosixPath(urlparse(url).path.lower()).suffix
    return suffix not in SKIPPED_EXTENSIONS


_RE_HREF = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))',
    re.IGNORECASE,
)
_RE_TITLE = re.compile(r'<title\b[^>]*>(.*?)</title>', re.IGNORECASE | re.DOTALL)


def _extract_title_fast(html_content: str) -> str:
    m = _RE_TITLE.search(html_content)
    if m:
        cleaned = html_lib.unescape(m.group(1)).strip()
        if cleaned:
            # Clean up whitespace/newlines within title
            return " ".join(cleaned.split())
    return "Untitled page"


def _extract_hrefs_fast(html_content: str) -> list[str]:
    hrefs: list[str] = []
    for m in _RE_HREF.finditer(html_content):
        val = m.group(1) or m.group(2) or m.group(3)
        if val:
            cleaned = html_lib.unescape(val.strip().strip("'\"\\"))
            if (
                cleaned
                and not cleaned.startswith(("#", "javascript:", "mailto:", "tel:", "data:", "${"))
                and "${" not in cleaned
            ):
                hrefs.append(cleaned)
    return hrefs


_PAGE_QUERY_PARAMS = ("page", "p", "pg", "paged", "page_num", "pagenum", "pageNumber", "pageNo", "pn")
_RE_PATH_PAGE = re.compile(r"(/(?:page|pages|p)[/-])(\d+)(?=/|$)", re.IGNORECASE)
_RE_ONCLICK_URL = re.compile(
    r"""(?:window\.)?location(?:\.href)?\s*(?:=|\.\s*assign\s*\()\s*['"]([^'"]+)['"]""",
    re.IGNORECASE,
)
_RE_NEXT_TEXT = re.compile(
    r"^(?:next(?:\s+page)?(?:\s*[>›»→])?|[>›»→]|older(?:\s+posts)?|more\s+results|load\s+more)$",
    re.IGNORECASE,
)
_RE_NEXT_TOKEN = re.compile(r"(?:^|[-_])next(?:$|[-_])|nextpage", re.IGNORECASE)
_RE_PREV_TOKEN = re.compile(r"\bprev(?:ious)?\b", re.IGNORECASE)


def _is_disabled_element(tag: Any) -> bool:
    if tag.has_attr("disabled"):
        return True
    if str(tag.get("aria-disabled", "")).strip().lower() == "true":
        return True
    classes = tag.get("class") or []
    return any(str(cls).strip().lower() == "disabled" for cls in classes)


def _extract_action_url(tag: Any, base_url: str) -> str | None:
    if _is_disabled_element(tag):
        return None
    raw = ""
    for attr in ("href", "data-href", "data-url", "data-next", "data-next-url", "formaction"):
        val = tag.get(attr)
        if val:
            candidate = str(val).strip()
            if candidate and not candidate.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
                raw = candidate
                break
    if not raw:
        onclick = str(tag.get("onclick") or "")
        match = _RE_ONCLICK_URL.search(onclick)
        if match:
            raw = match.group(1).strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:", "${")) or "${" in raw:
        return None
    resolved = normalize_url(urljoin(base_url, html_lib.unescape(raw)))
    parsed = urlparse(resolved)
    if parsed.scheme not in {"http", "https"} or not _is_html_candidate(resolved):
        return None
    return resolved


def _is_in_pagination_container(tag: Any) -> bool:
    for parent in tag.parents:
        name = getattr(parent, "name", "")
        if name == "nav":
            return True
        if str(parent.get("role", "")).lower() == "navigation":
            return True
        ident = " ".join([*(parent.get("class") or []), str(parent.get("id") or "")]).lower()
        if any(tok in ident for tok in ("paginat", "pager", "page-num", "pages")):
            return True
    return False


def _extract_page_number(url: str) -> int | None:
    parsed = urlparse(url)
    for key, val in parse_qsl(parsed.query, keep_blank_values=True):
        if key in _PAGE_QUERY_PARAMS and val.isdigit():
            return int(val)
    path_match = _RE_PATH_PAGE.search(parsed.path)
    if path_match:
        return int(path_match.group(2))
    return None


def find_next_page_urls(
    html_content: str,
    current_url: str,
    next_page_selector: str | None = None,
) -> list[str]:
    """Detect next-page link/button URLs from HTML markup."""
    if not html_content:
        return []
    current_norm = normalize_url(current_url)
    soup = BeautifulSoup(html_content, "lxml")

    def _dedup(urls: list[str]) -> list[str]:
        out: list[str] = []
        seen_local: set[str] = set()
        for u in urls:
            if u and u != current_norm and u not in seen_local:
                seen_local.add(u)
                out.append(u)
        return out

    # 1. Explicit user-supplied selector (CSS or XPath).
    if next_page_selector:
        matched_urls: list[str] = []
        sel = next_page_selector.strip()
        if sel.lower().startswith("xpath:") or sel.startswith(("//", ".//", "(//", "(.//", "./")):
            from lxml import etree

            expr = sel[6:].strip() if sel.lower().startswith("xpath:") else sel
            try:
                tree = etree.HTML(html_content)
                if tree is not None:
                    for node in tree.xpath(expr):
                        if not isinstance(node, etree._Element):
                            continue
                        frag = BeautifulSoup(etree.tostring(node, encoding="unicode", method="html"), "lxml")
                        el = frag.find()
                        if el is not None:
                            u = _extract_action_url(el, current_url)
                            if u:
                                matched_urls.append(u)
            except Exception:
                pass
        else:
            try:
                for el in soup.select(sel):
                    u = _extract_action_url(el, current_url)
                    if u:
                        matched_urls.append(u)
            except Exception:
                pass
        if matched_urls:
            return _dedup(matched_urls)

    # 2. Standard <link rel="next"> / <a rel="next">.
    rel_urls: list[str] = []
    for tag in soup.find_all(["link", "a"], rel=True):
        rels = [str(r).strip().lower() for r in (tag.get("rel") or [])]
        if "next" in rels:
            u = _extract_action_url(tag, current_url)
            if u:
                rel_urls.append(u)
    if rel_urls:
        return _dedup(rel_urls)

    # 3. Semantic "Next" links/buttons (prefer elements inside pagination containers).
    container_hits: list[str] = []
    page_hits: list[str] = []
    for tag in soup.find_all(["a", "button"]):
        label = " ".join(
            [str(tag.get("aria-label") or ""), str(tag.get("title") or "")]
        ).strip()
        tokens = [*list(tag.get("class") or []), str(tag.get("id") or "")]
        text = " ".join(tag.get_text(" ", strip=True).split())
        combined_meta = f"{label} {' '.join(str(t) for t in tokens)}"
        if _RE_PREV_TOKEN.search(combined_meta):
            continue
        is_next = bool(
            (label and re.search(r"\bnext\b", label, re.IGNORECASE))
            or any(_RE_NEXT_TOKEN.search(str(t)) for t in tokens)
            or (text and _RE_NEXT_TEXT.match(text))
        )
        if not is_next:
            continue
        u = _extract_action_url(tag, current_url)
        if not u:
            continue
        if _is_in_pagination_container(tag):
            container_hits.append(u)
        else:
            page_hits.append(u)
    if container_hits:
        return _dedup(container_hits)
    if page_hits:
        return _dedup(page_hits)

    # 4. Numbered pagination fallback (e.g. [1] 2 3 -> link to curr_num + 1).
    curr_num = _extract_page_number(current_url)
    if curr_num is None:
        for el in soup.find_all(["span", "a", "li", "strong", "em", "button"]):
            if not _is_in_pagination_container(el):
                continue
            classes = {str(c).lower() for c in (el.get("class") or [])}
            if str(el.get("aria-current", "")).lower() == "page" or classes & {"active", "current"}:
                txt = el.get_text(strip=True)
                if txt.isdigit():
                    curr_num = int(txt)
                    break
    if curr_num is not None:
        target_text = str(curr_num + 1)
        numbered_hits: list[str] = []
        for tag in soup.find_all(["a", "button"]):
            if tag.get_text(strip=True) != target_text:
                continue
            if not _is_in_pagination_container(tag):
                continue
            u = _extract_action_url(tag, current_url)
            if u:
                numbered_hits.append(u)
        if numbered_hits:
            return _dedup(numbered_hits)

    return []


def next_page_from_pattern(current_url: str, pattern: str | None = None) -> str | None:
    """Compute the next pagination URL using an explicit template/param or URL auto-detection."""
    parsed = urlparse(current_url)
    if parsed.scheme not in {"http", "https"}:
        return None

    if pattern:
        pat = pattern.strip()
        if "{page}" in pat:
            resolved = pat if pat.startswith(("http://", "https://")) else urljoin(current_url, pat)
            regex = "^" + re.escape(resolved).replace(r"\{page\}", r"(?P<page>\d+)") + "$"
            match = re.match(regex, current_url)
            if not match:
                # Also try matching normalized URL (handles sorted query params / trailing slashes).
                match = re.match(regex, normalize_url(current_url))
            next_num = int(match.group("page")) + 1 if match else 2
            return normalize_url(resolved.replace("{page}", str(next_num)))

        param_name = pat.lstrip("?").split("=", 1)[0].strip()
        if param_name:
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            updated = False
            new_pairs: list[tuple[str, str]] = []
            for k, v in pairs:
                if k == param_name and not updated:
                    next_val = str(int(v) + 1) if v.isdigit() else "2"
                    new_pairs.append((k, next_val))
                    updated = True
                else:
                    new_pairs.append((k, v))
            if not updated:
                new_pairs.append((param_name, "2"))
            new_query = urlencode(new_pairs)
            return normalize_url(
                urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.params, new_query, ""))
            )
        return None

    # Auto-detect common numeric page query param.
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    for param_name in _PAGE_QUERY_PARAMS:
        for idx, (k, v) in enumerate(pairs):
            if k == param_name and v.isdigit():
                new_pairs = list(pairs)
                new_pairs[idx] = (k, str(int(v) + 1))
                return normalize_url(
                    urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.params, urlencode(new_pairs), ""))
                )

    # Auto-detect numeric path page segment (e.g. /page/1, /p/2).
    path_match = _RE_PATH_PAGE.search(parsed.path)
    if path_match:
        new_path = (
            parsed.path[: path_match.start(2)]
            + str(int(path_match.group(2)) + 1)
            + parsed.path[path_match.end(2) :]
        )
        return normalize_url(
            urlunparse((parsed.scheme, parsed.netloc, new_path, parsed.params, parsed.query, ""))
        )

    return None


def _deduplicate_schema(schema: dict[str, Any], seen_keys: dict[str, set[Any]]) -> tuple[bool, bool]:
    """Deduplicate list-valued schema entries across pages; returns (had_items, has_remaining)."""
    if not isinstance(schema, dict):
        return False, False
    list_keys = [k for k, v in schema.items() if isinstance(v, list)]
    if not list_keys:
        return False, False

    had_items = any(bool(schema[k]) for k in list_keys)
    lengths = {len(schema[k]) for k in list_keys}

    # Parallel equal-length lists (e.g. titles + prices): deduplicate by row tuple.
    if len(list_keys) > 1 and len(lengths) == 1 and next(iter(lengths)) > 0:
        tuple_seen = seen_keys.setdefault("__rows__", set())
        keep_indices: list[int] = []
        row_count = len(schema[list_keys[0]])
        for idx in range(row_count):
            row_key = tuple(
                json_key if isinstance(val, (dict, list)) else val
                for val in (schema[k][idx] for k in list_keys)
                for json_key in ([repr(val)] if isinstance(val, (dict, list)) else [val])
            )
            if row_key not in tuple_seen:
                tuple_seen.add(row_key)
                keep_indices.append(idx)
        for k in list_keys:
            schema[k] = [schema[k][idx] for idx in keep_indices]
    else:
        for k in list_keys:
            seen_for_key = seen_keys.setdefault(k, set())
            deduped: list[Any] = []
            for item in schema[k]:
                key = repr(item) if isinstance(item, (dict, list)) else item
                if key not in seen_for_key:
                    seen_for_key.add(key)
                    deduped.append(item)
            schema[k] = deduped

    has_remaining = any(bool(schema[k]) for k in list_keys)
    return had_items, has_remaining


class Crawler:
    def __init__(
        self,
        max_depth: int,
        max_pages: int,
        same_domain: bool,
        logger: logging.Logger,
        stop_event: threading.Event | None = None,
        on_page_crawled: Callable[[Page], None] | None = None,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        respect_robots: bool = True,
        fetcher: Fetcher | None = None,
        renderer: PlaywrightRenderer | None = None,
        concurrency: int = 5,
        delay: float = REQUEST_DELAY_SECONDS,
        sitemap: bool = False,
        sitemap_url: str | None = None,
        impersonate: str | bool | None = None,
        proxy: str | None = None,
        proxies: str | list[str] | None = None,
        rotate_user_agent: bool = False,
        per_domain_concurrency: int = 0,
        render_js: bool = False,
        wait_until: str = "domcontentloaded",
        wait_for_selector: str | None = None,
        wait_timeout_ms: int | None = None,
        render_timeout_ms: int | None = None,
        block_assets: bool = True,
        auto_render_js: bool = False,
        page_processor: Callable[[str, str, int], Any] | None = None,
        # --- Pagination & infinite scroll ---
        follow_pagination: bool = False,
        pagination_pattern: str | None = None,
        next_page_selector: str | None = None,
        max_pagination_pages: int = 0,
        infinite_scroll: bool = False,
        max_scrolls: int = 10,
        scroll_pause_ms: int = 800,
        deduplicate_records: bool = True,
        # --- Phase 6 ---
        store: CrawlStore | None = None,
        job_id: str | None = None,
        delta: DeltaCache | bool | None = None,
        resume: bool = False,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        circuit_threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        circuit_cooldown: float = DEFAULT_CIRCUIT_COOLDOWN,
        adaptive_delay: bool = True,
        worker_id: str = "",
        on_failure: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.max_depth = max(0, int(max_depth))
        self.max_pages = max(0, int(max_pages))
        self.same_domain = same_domain
        self.logger = logger
        self.stop_event = stop_event
        self.on_page_crawled = on_page_crawled
        self.url_filter = URLFilter(include_patterns, exclude_patterns)
        self.concurrency = max(1, concurrency)
        self.delay = max(0.0, float(delay))
        self.sitemap = sitemap
        self.sitemap_url = sitemap_url
        self.render_js = bool(render_js)
        self.wait_until = (wait_until or "domcontentloaded").strip().lower()
        self.wait_for_selector = (wait_for_selector or "").strip() or None
        self.wait_timeout_ms = int(wait_timeout_ms) if wait_timeout_ms is not None else None
        self.render_timeout_ms = int(render_timeout_ms) if render_timeout_ms is not None else None
        self.block_assets = bool(block_assets)
        self.auto_render_js = bool(auto_render_js)
        self.page_processor = page_processor
        self.pagination_pattern = (pagination_pattern or "").strip() or None
        self.next_page_selector = (next_page_selector or "").strip() or None
        self.follow_pagination = bool(
            follow_pagination or self.pagination_pattern or self.next_page_selector
        )
        self.max_pagination_pages = max(0, int(max_pagination_pages))
        self.infinite_scroll = bool(infinite_scroll)
        self.max_scrolls = max(1, int(max_scrolls))
        self.scroll_pause_ms = max(50, int(scroll_pause_ms))
        self.deduplicate_records = bool(deduplicate_records)
        self.store = store
        self.job_id = job_id
        if isinstance(delta, DeltaCache):
            self.delta_cache: DeltaCache | None = delta
        elif delta and store is not None:
            self.delta_cache = DeltaCache(store.db_path, logger=logger)
        else:
            self.delta_cache = None
        self.delta = self.delta_cache is not None
        self.resume = bool(resume)
        self.worker_id = worker_id or "local"
        self.on_failure = on_failure
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_max = max(0.1, float(backoff_max))
        self.circuit_threshold = max(1, int(circuit_threshold))
        self.circuit_cooldown = max(0.0, float(circuit_cooldown))
        self.adaptive_delay = bool(adaptive_delay)
        self.retry_policy = RetryPolicy(
            max_attempts=self.max_retries + 1,
            base_delay=self.backoff_base,
            max_delay=self.backoff_max,
        )
        self._sitemap_lastmods: dict[str, str] = {}
        self._stats_lock = threading.Lock()
        self.stats: dict[str, Any] = {
            "fetched": 0,
            "pages_changed": 0,
            "pages_unchanged": 0,
            "pages_skipped": 0,
            "pages_failed": 0,
            "pages_retried": 0,
            "links_discovered": 0,
            "job_id": job_id or "",
        }

        self._owns_fetcher = fetcher is None
        # With a durable queue, retries are scheduled across crawler iterations
        # (so they survive restarts); inline HTTP retries would double-count.
        inline_retries = 0 if (store is not None and job_id) else self.max_retries
        self.fetcher = fetcher or Fetcher(
            logger=logger,
            respect_robots=respect_robots,
            stop_event=stop_event,
            delay=self.delay,
            impersonate=impersonate,
            proxy=proxy,
            proxies=proxies,
            rotate_user_agent=rotate_user_agent,
            per_domain_concurrency=per_domain_concurrency,
            max_retries=inline_retries,
            backoff_base=self.backoff_base,
            backoff_max=self.backoff_max,
            circuit_threshold=self.circuit_threshold,
            circuit_cooldown=self.circuit_cooldown,
            cache=self.delta_cache,
            conditional=self.delta,
            adaptive_rate_limit=self.adaptive_delay,
        )
        self.session = self.fetcher.session
        self.renderer = renderer or PlaywrightRenderer(logger)
        self._render_lock = threading.Lock()
        self.skipped_reasons: list[str] = []
        self.failures: list[dict[str, Any]] = []
        self.status_codes: dict[str, int] = {}

    # --- bookkeeping ---------------------------------------------------------

    def _stat(self, name: str, amount: int = 1) -> None:
        with self._stats_lock:
            self.stats[name] = int(self.stats.get(name, 0)) + amount

    def _record_status_code(self, status_code: int | None) -> None:
        if not status_code:
            return
        key = str(int(status_code))
        with self._stats_lock:
            self.status_codes[key] = int(self.status_codes.get(key, 0)) + 1

    def _record_failure(self, outcome: dict[str, Any], attempts: int = 1) -> None:
        self._stat("pages_failed")
        entry = {
            "url": str(outcome.get("url") or ""),
            "depth": int(outcome.get("depth", 0) or 0),
            "error_category": str(outcome.get("error_type") or "unknown"),
            "status_code": outcome.get("status_code"),
            "message": str(outcome.get("message") or ""),
            "attempts": attempts,
        }
        with self._stats_lock:
            self.failures.append(entry)
        if self.on_failure is not None:
            try:
                self.on_failure(entry)
            except Exception as cb_exc:  # pragma: no cover - user callback
                self.logger.debug("Failure callback raised: %s", cb_exc)

    def _render(self, url: str) -> str | None:
        """Render a JavaScript page locally when its HTTP body has no text."""
        return self.renderer.render(url)

    def _seed_domains(self, seeds: list[str]) -> set[str]:
        return {_root_domain(seed) for seed in seeds}

    def _candidate_links(self, html: str, final_url: str, depth: int, seed_domains: set[str]) -> list[str]:
        """Extract normalized, same-domain HTML links from a page."""
        if depth >= self.max_depth or not html:
            return []
        links: list[str] = []
        seen_local: set[str] = set()
        for raw_href in _extract_hrefs_fast(html):
            candidate = normalize_url(urljoin(final_url, raw_href))
            parsed = urlparse(candidate)
            if parsed.scheme not in {"http", "https"} or not _is_html_candidate(candidate):
                continue
            if self.same_domain and _root_domain(candidate) not in seed_domains:
                continue
            if candidate in seen_local:
                continue
            seen_local.add(candidate)
            links.append(candidate)
        return links

    def _hash(self, html: str) -> str:
        return hashlib.sha256((html or "").encode("utf-8", errors="replace")).hexdigest()

    def _cached_links(self, cached: dict[str, Any] | None, depth: int, seed_domains: set[str]) -> list[str]:
        if not cached or depth >= self.max_depth:
            return []
        links: list[str] = []
        for raw in cached.get("links", []) or []:
            candidate = normalize_url(str(raw))
            parsed = urlparse(candidate)
            if parsed.scheme not in {"http", "https"} or not _is_html_candidate(candidate):
                continue
            if self.same_domain and _root_domain(candidate) not in seed_domains:
                continue
            links.append(candidate)
        return list(dict.fromkeys(links))

    def _pagination_candidates(
        self,
        html: str,
        final_url: str,
        seed_domains: set[str],
        *,
        via_html_pagination: bool = False,
    ) -> tuple[list[str], str]:
        """Discover next-page URLs from HTML markup or URL page-parameter patterns."""
        if not self.follow_pagination:
            return [], ""

        def _filter_allowed(candidates: list[str]) -> list[str]:
            allowed: list[str] = []
            for candidate in candidates:
                parsed = urlparse(candidate)
                if parsed.scheme not in {"http", "https"} or not _is_html_candidate(candidate):
                    continue
                if self.same_domain and _root_domain(candidate) not in seed_domains:
                    continue
                allowed.append(candidate)
            return list(dict.fromkeys(allowed))

        html_next = _filter_allowed(find_next_page_urls(html, final_url, self.next_page_selector))
        if html_next:
            return html_next, "html"

        if self.pagination_pattern:
            pattern_next = next_page_from_pattern(final_url, self.pagination_pattern)
            if pattern_next:
                filtered = _filter_allowed([pattern_next])
                if filtered:
                    return filtered, "pattern"
            return [], ""

        # Only auto-increment URL page parameters when this chain didn't come from HTML links
        # (otherwise reaching the last page of an HTML pagination chain would guess past the end).
        if not via_html_pagination:
            auto_next = next_page_from_pattern(final_url, None)
            if auto_next:
                filtered = _filter_allowed([auto_next])
                if filtered:
                    return filtered, "auto"

        return [], ""

    def _accept_outcome(
        self,
        outcome: dict[str, Any],
        *,
        is_pagination: bool,
        seen_final_urls: set[str],
        seen_content_hashes: set[str],
        seen_schema_keys: dict[str, set[Any]],
    ) -> bool:
        """Deduplicate redirect targets and repeated paginated records/content."""
        if outcome.get("kind") not in {"page", "unchanged"}:
            return True

        req_url = outcome.get("requested_url") or outcome.get("url") or ""
        final_url = outcome.get("url") or ""
        if final_url and final_url != req_url and final_url in seen_final_urls:
            outcome["duplicate_redirect"] = True
            self._stat("pages_skipped")
            with self._stats_lock:
                self.skipped_reasons.append(f"duplicate redirect target: {req_url} -> {final_url}")
            return False
        if final_url:
            seen_final_urls.add(final_url)

        if self.follow_pagination and self.deduplicate_records:
            content_hash = str(outcome.get("content_hash") or "")
            if is_pagination and content_hash and content_hash in seen_content_hashes:
                outcome["duplicate_content"] = True
                self._stat("pages_skipped")
                with self._stats_lock:
                    self.skipped_reasons.append(f"duplicate paginated content: {final_url}")
                return False
            if content_hash:
                seen_content_hashes.add(content_hash)

            page = outcome.get("page")
            doc = getattr(page, "extracted_document", None) if page is not None else None
            schema = getattr(doc, "schema", None) if doc is not None else None
            if isinstance(schema, dict) and schema:
                had_items, has_remaining = _deduplicate_schema(schema, seen_schema_keys)
                if is_pagination and had_items and not has_remaining:
                    outcome["duplicate_content"] = True
                    self._stat("pages_skipped")
                    with self._stats_lock:
                        self.skipped_reasons.append(f"duplicate paginated records: {final_url}")
                    return False

        return True

    def _record_cache(
        self,
        url: str,
        *,
        etag: str = "",
        last_modified: str = "",
        content_hash: str = "",
        status_code: int = 0,
        links: list[str] | None = None,
        title: str = "",
    ) -> None:
        if self.delta_cache is None:
            return
        self.delta_cache.record(
            url,
            hash_value=content_hash,
            etag=etag,
            last_modified=last_modified,
            status_code=status_code,
            sitemap_lastmod=self._sitemap_lastmods.get(url, ""),
            title=title,
            links=links or [],
        )

    def _sitemap_unchanged(self, url: str, seed_domains: set[str], lastmod: str | None = None) -> Page | None:
        """Skip a URL entirely when sitemap ``lastmod`` and the cache agree."""
        if not self.delta or self.delta_cache is None:
            return None
        effective_lastmod = lastmod or self._sitemap_lastmods.get(url)
        if not effective_lastmod:
            return None
        if not self.delta_cache.should_skip_before_fetch(url, effective_lastmod):
            return None
        cached = self.delta_cache.get(url)
        if not cached:
            return None
        return Page(
            url=url,
            depth=0,
            title="Unchanged (sitemap lastmod)",
            html="",
            status_code=304,
            content_hash=str(cached.get("content_hash", "")),
            changed=False,
            unchanged=True,
        )

    # --- per-URL pipeline ----------------------------------------------------

    def _fetch_outcome(
        self,
        url: str,
        depth: int,
        seed_domains: set[str],
        *,
        via_html_pagination: bool = False,
    ) -> dict[str, Any]:
        """Fetch, render, optionally delta-compare, and run the page processor."""
        req_url = normalize_url(url)
        try:
            result = self.fetcher.fetch(url)
        except RobotsDisallowed:
            with self._stats_lock:
                self.skipped_reasons.append(f"robots.txt: {url}")
            self.logger.info("Skipped disallowed by robots.txt: %s", url)
            self._stat("pages_skipped")
            return {"kind": "skip", "url": url, "requested_url": req_url, "reason": "robots.txt"}
        except NonHtmlContent:
            with self._stats_lock:
                self.skipped_reasons.append(f"non-HTML: {url}")
            self._stat("pages_skipped")
            return {"kind": "skip", "url": url, "requested_url": req_url, "reason": "non-HTML"}
        except FetchError as exc:
            if self.stop_event and self.stop_event.is_set():
                return {"kind": "stopped", "url": url, "requested_url": req_url}
            status_code = getattr(exc, "status_code", None)
            self._record_status_code(status_code)
            with self._stats_lock:
                self.skipped_reasons.append(f"request failure: {url}")
            self.logger.warning("Request failed for %s: %s", url, exc)
            return {
                "kind": "failed",
                "url": url,
                "requested_url": req_url,
                "depth": depth,
                "error_type": getattr(exc, "error_type", None) or classify_error(exc),
                "message": str(exc),
                "status_code": status_code,
                "retry_after": getattr(exc, "retry_after", None),
            }

        self._stat("fetched")
        final_url = normalize_url(result.final_url)
        status_code = int(getattr(result, "status_code", 0) or 0)
        self._record_status_code(status_code or 200)
        cached = self.delta_cache.get(final_url) if self.delta and self.delta_cache else None

        if getattr(result, "not_modified", False):
            self._stat("pages_unchanged")
            links = self._cached_links(cached, depth, seed_domains)
            self._record_cache(
                final_url,
                etag=getattr(result, "etag", ""),
                last_modified=getattr(result, "last_modified", ""),
                content_hash=getattr(result, "content_hash", "") or (cached or {}).get("content_hash", ""),
                status_code=304,
                links=links,
            )
            return {
                "kind": "unchanged",
                "url": final_url,
                "requested_url": req_url,
                "depth": depth,
                "status_code": 304,
                "content_hash": getattr(result, "content_hash", ""),
                "etag": getattr(result, "etag", ""),
                "last_modified": getattr(result, "last_modified", ""),
                "links": links,
                "pagination_links": [],
                "pagination_source": "",
                "page": Page(
                    url=final_url,
                    depth=depth,
                    title="Unchanged (HTTP 304)",
                    html="",
                    status_code=304,
                    content_hash=getattr(result, "content_hash", ""),
                    changed=False,
                    unchanged=True,
                ),
            }

        html = result.html
        needs_render = bool(
            self.infinite_scroll
            or self.render_js
            or (self.auto_render_js and is_js_shell_html(html))
        )
        if needs_render:
            has_custom_render = (
                self.infinite_scroll
                or self.wait_until != "domcontentloaded"
                or bool(self.wait_for_selector)
                or self.wait_timeout_ms is not None
                or self.render_timeout_ms is not None
                or not self.block_assets
            )
            with self._render_lock:
                if has_custom_render:
                    rendered_html = self.renderer.render(
                        final_url,
                        timeout_ms=self.render_timeout_ms,
                        wait_until=self.wait_until,
                        wait_for_selector=self.wait_for_selector,
                        wait_timeout_ms=self.wait_timeout_ms,
                        block_assets=self.block_assets,
                        infinite_scroll=self.infinite_scroll,
                        max_scrolls=self.max_scrolls,
                        scroll_pause_ms=self.scroll_pause_ms,
                        next_page_selector=self.next_page_selector,
                    )
                else:
                    rendered_html = self._render(final_url)
            if rendered_html:
                html = rendered_html
        content_hash = getattr(result, "content_hash", "") or self._hash(html)
        pagination_links, pagination_source = self._pagination_candidates(
            html,
            final_url,
            seed_domains,
            via_html_pagination=via_html_pagination,
        )

        if self.delta and cached and cached.get("content_hash") and cached["content_hash"] == content_hash:
            self._stat("pages_unchanged")
            links = self._candidate_links(html, final_url, depth, seed_domains)
            self._record_cache(
                final_url,
                etag=getattr(result, "etag", ""),
                last_modified=getattr(result, "last_modified", ""),
                content_hash=content_hash,
                status_code=status_code,
                links=links,
                title=_extract_title_fast(html),
            )
            self.logger.info("Unchanged content, skipping write: %s", final_url)
            return {
                "kind": "unchanged",
                "url": final_url,
                "requested_url": req_url,
                "depth": depth,
                "status_code": status_code,
                "content_hash": content_hash,
                "etag": getattr(result, "etag", ""),
                "last_modified": getattr(result, "last_modified", ""),
                "links": links,
                "pagination_links": pagination_links,
                "pagination_source": pagination_source,
                "page": Page(
                    url=final_url,
                    depth=depth,
                    title=_extract_title_fast(html),
                    html="",
                    status_code=status_code,
                    content_hash=content_hash,
                    changed=False,
                    unchanged=True,
                ),
            }

        title = _extract_title_fast(html)
        links = self._candidate_links(html, final_url, depth, seed_domains)
        self._stat("pages_changed")
        self._stat("links_discovered", len(links) + len(pagination_links))

        extracted_doc = None
        if self.page_processor is not None:
            try:
                extracted_doc = self.page_processor(final_url, html, depth)
            except Exception as proc_exc:
                self.logger.warning("Extraction error for %s: %s", final_url, proc_exc)

        self._record_cache(
            final_url,
            etag=getattr(result, "etag", ""),
            last_modified=getattr(result, "last_modified", ""),
            content_hash=content_hash,
            status_code=status_code,
            links=links,
            title=title,
        )
        page = Page(
            final_url,
            depth,
            title,
            html,
            extracted_document=extracted_doc,
            status_code=status_code,
            content_hash=content_hash,
        )
        return {
            "kind": "page",
            "page": page,
            "url": final_url,
            "requested_url": req_url,
            "depth": depth,
            "status_code": status_code,
            "content_hash": content_hash,
            "etag": getattr(result, "etag", ""),
            "last_modified": getattr(result, "last_modified", ""),
            "links": links,
            "pagination_links": pagination_links,
            "pagination_source": pagination_source,
        }

    def _retry_delay(self, attempt: int, retry_after: float | None = None) -> float:
        return self.retry_policy.next_delay(attempt, retry_after)

    # --- public crawl --------------------------------------------------------

    def crawl(self, seeds: list[str]) -> Iterator[Page]:
        if self.max_pages <= 0:
            return
        expanded_seeds: list[str] = []
        for seed in seeds:
            if "{page}" in seed:
                if not self.pagination_pattern:
                    self.pagination_pattern = seed
                    self.follow_pagination = True
                expanded_seeds.append(seed.replace("{page}", "1"))
            else:
                expanded_seeds.append(seed)
        seeds = expanded_seeds

        # Sitemap discovery and seed augmentation
        if self.sitemap or self.sitemap_url:
            sitemap_seeds: list[str] = []
            if self.sitemap_url:
                if self.delta:
                    entries = fetch_sitemap_entries(
                        self.sitemap_url, session=self.session, max_urls=self.max_pages
                    )
                else:
                    entries = [
                        {"url": u, "lastmod": ""}
                        for u in fetch_sitemap_urls(
                            self.sitemap_url, session=self.session, max_urls=self.max_pages
                        )
                    ]
                for entry in entries:
                    sitemap_seeds.append(entry["url"])
                    if entry.get("lastmod"):
                        self._sitemap_lastmods[normalize_url(entry["url"])] = entry["lastmod"]
            elif self.sitemap:
                for seed in seeds:
                    discovered = discover_sitemap_urls(seed, session=self.session)
                    for s_url in discovered:
                        if self.delta:
                            entries = fetch_sitemap_entries(
                                s_url,
                                session=self.session,
                                max_urls=self.max_pages - len(sitemap_seeds),
                            )
                        else:
                            entries = [
                                {"url": u, "lastmod": ""}
                                for u in fetch_sitemap_urls(
                                    s_url,
                                    session=self.session,
                                    max_urls=self.max_pages - len(sitemap_seeds),
                                )
                            ]
                        for entry in entries:
                            sitemap_seeds.append(entry["url"])
                            if entry.get("lastmod"):
                                self._sitemap_lastmods[normalize_url(entry["url"])] = entry["lastmod"]
                        if len(sitemap_seeds) >= self.max_pages:
                            break
                    if len(sitemap_seeds) >= self.max_pages:
                        break

            if sitemap_seeds:
                filtered_sitemap: list[str] = []
                for s_url in sitemap_seeds:
                    reason = self.url_filter.excluded_by(s_url)
                    if reason:
                        with self._stats_lock:
                            self.skipped_reasons.append(f"{reason}: {s_url}")
                        continue
                    filtered_sitemap.append(s_url)
                self.logger.info("Discovered %d URLs from sitemap(s)", len(sitemap_seeds))
                seeds = list(dict.fromkeys(seeds + filtered_sitemap))

        try:
            if self.store is not None and self.job_id:
                yield from self._crawl_persistent(seeds)
            elif self.concurrency > 1:
                yield from self._crawl_concurrent(seeds)
            else:
                yield from self._crawl_sequential(seeds)
        finally:
            self.renderer.close()
            if self._owns_fetcher:
                self.fetcher.close()

    def _collect_child_items(
        self,
        outcome: dict[str, Any],
        *,
        seen: set[str] | None,
        current_total: int,
        pagination_queued: int,
    ) -> tuple[list[tuple[str, int, str, bool, bool]], int, int]:
        """Filter and prioritize pagination links + depth-bounded child links."""
        if outcome.get("kind") not in {"page", "unchanged"}:
            return [], current_total, pagination_queued

        parent_depth = int(outcome.get("depth", 0))
        pagination_source = str(outcome.get("pagination_source") or "")
        via_html = pagination_source == "html"
        items: list[tuple[str, int, str, bool, bool]] = []

        def _allow(candidate: str) -> bool:
            if seen is not None:
                if candidate in seen:
                    return False
                seen.add(candidate)
            reason = self.url_filter.excluded_by(candidate)
            if reason:
                with self._stats_lock:
                    self.skipped_reasons.append(f"{reason}: {candidate}")
                self.logger.debug("Skipped %s (%s)", candidate, reason)
                return False
            return True

        for candidate in outcome.get("pagination_links", []):
            if self.stop_event and self.stop_event.is_set():
                break
            if self.max_pagination_pages > 0 and pagination_queued >= self.max_pagination_pages:
                break
            if seen is not None and current_total >= self.max_pages:
                break
            if not _allow(candidate):
                continue
            current_total += 1
            pagination_queued += 1
            items.append((candidate, parent_depth, _root_domain(candidate), True, via_html))

        if parent_depth < self.max_depth:
            for candidate in outcome.get("links", []):
                if self.stop_event and self.stop_event.is_set():
                    break
                if seen is not None and current_total >= self.max_pages:
                    break
                if not _allow(candidate):
                    continue
                current_total += 1
                items.append((candidate, parent_depth + 1, _root_domain(candidate), False, False))

        return items, current_total, pagination_queued

    # --- in-memory crawler (original behaviour) ------------------------------

    def _crawl_sequential(self, seeds: list[str]) -> Iterator[Page]:
        queue: deque[tuple[str, int, str, bool, bool]] = deque()
        seen: set[str] = set()
        seen_final_urls: set[str] = set()
        seen_content_hashes: set[str] = set()
        seen_schema_keys: dict[str, set[Any]] = {}
        seed_domains = self._seed_domains(seeds)
        for seed in seeds:
            if len(queue) >= self.max_pages:
                break
            normalized = normalize_url(seed)
            if normalized and normalized not in seen:
                queue.append((normalized, 0, _root_domain(normalized), False, False))
                seen.add(normalized)
        queued_count = len(queue)
        pagination_queued = 0
        yielded_count = 0

        while queue and yielded_count < self.max_pages:
            if self.stop_event and self.stop_event.is_set():
                self.logger.info("Crawl stopped by request.")
                break

            url, depth, _seed_domain, is_pagination, via_html = queue.popleft()
            outcome = self._fetch_outcome(url, depth, seed_domains, via_html_pagination=via_html)
            if outcome["kind"] == "stopped":
                break
            if outcome["kind"] == "failed":
                self._record_failure(outcome)
                continue
            accepted = self._accept_outcome(
                outcome,
                is_pagination=is_pagination,
                seen_final_urls=seen_final_urls,
                seen_content_hashes=seen_content_hashes,
                seen_schema_keys=seen_schema_keys,
            )
            if not accepted:
                continue
            page = outcome.get("page")
            if page is not None:
                yielded_count += 1
                if self.on_page_crawled:
                    self.on_page_crawled(page)
                yield page
            if outcome["kind"] not in {"page", "unchanged"} or yielded_count >= self.max_pages:
                continue

            child_items, queued_count, pagination_queued = self._collect_child_items(
                outcome,
                seen=seen,
                current_total=queued_count,
                pagination_queued=pagination_queued,
            )
            pag_items = [item for item in child_items if item[3]]
            reg_items = [item for item in child_items if not item[3]]
            for item in reversed(pag_items):
                queue.appendleft(item)
            for item in reg_items:
                queue.append(item)

    def _crawl_concurrent(self, seeds: list[str]) -> Iterator[Page]:
        import concurrent.futures
        import queue

        frontier: deque[tuple[str, int, str, bool, bool]] = deque()
        seen: set[str] = set()
        seen_final_urls: set[str] = set()
        seen_content_hashes: set[str] = set()
        seen_schema_keys: dict[str, set[Any]] = {}
        seed_domains = self._seed_domains(seeds)
        for seed in seeds:
            if len(frontier) >= self.max_pages:
                break
            normalized = normalize_url(seed)
            if normalized and normalized not in seen:
                frontier.append((normalized, 0, _root_domain(normalized), False, False))
                seen.add(normalized)
        queued_count = len(frontier)
        pagination_queued = 0

        state_lock = threading.Lock()
        active_futures: set[concurrent.futures.Future] = set()
        page_queue: queue.Queue[Page | None] = queue.Queue(maxsize=max(50, self.concurrency * 2))
        scheduler_done = threading.Event()

        def worker_task(
            url: str,
            depth: int,
            seed_domain: str,
            is_pagination: bool,
            via_html: bool,
        ) -> tuple[dict[str, Any], bool]:
            if self.stop_event and self.stop_event.is_set():
                return {"kind": "stopped", "url": url, "depth": depth}, is_pagination
            return self._fetch_outcome(url, depth, seed_domains, via_html_pagination=via_html), is_pagination

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=self.concurrency)
        nonlocal_queued = queued_count
        nonlocal_pag_queued = pagination_queued

        def schedule_workers() -> None:
            while frontier and len(active_futures) < self.concurrency and not (
                self.stop_event and self.stop_event.is_set()
            ):
                u, d, s, is_pag, via_html = frontier.popleft()
                fut = executor.submit(worker_task, u, d, s, is_pag, via_html)
                active_futures.add(fut)

        def scheduler_loop() -> None:
            nonlocal nonlocal_queued, nonlocal_pag_queued
            try:
                with state_lock:
                    schedule_workers()
                while not (self.stop_event and self.stop_event.is_set()):
                    with state_lock:
                        if not active_futures and not frontier:
                            break
                        current_active = list(active_futures)

                    done, _ = concurrent.futures.wait(
                        current_active,
                        timeout=0.02,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    with state_lock:
                        for fut in done:
                            active_futures.discard(fut)
                            try:
                                outcome, is_pagination = fut.result()
                            except Exception as exc:
                                self.logger.warning("Worker task error: %s", exc)
                                outcome = {"kind": "failed", "url": "", "error_type": "other", "message": str(exc)}
                                is_pagination = False

                            if outcome.get("kind") == "failed":
                                self._record_failure(outcome)
                                continue

                            accepted = self._accept_outcome(
                                outcome,
                                is_pagination=is_pagination,
                                seen_final_urls=seen_final_urls,
                                seen_content_hashes=seen_content_hashes,
                                seen_schema_keys=seen_schema_keys,
                            )
                            if not accepted:
                                continue

                            page = outcome.get("page")
                            if page is not None:
                                page_queue.put(page)

                            if outcome.get("kind") in {"page", "unchanged"} and not (
                                self.stop_event and self.stop_event.is_set()
                            ):
                                child_items, nonlocal_queued, nonlocal_pag_queued = self._collect_child_items(
                                    outcome,
                                    seen=seen,
                                    current_total=nonlocal_queued,
                                    pagination_queued=nonlocal_pag_queued,
                                )
                                pag_items = [item for item in child_items if item[3]]
                                reg_items = [item for item in child_items if not item[3]]
                                for item in reversed(pag_items):
                                    frontier.appendleft(item)
                                for item in reg_items:
                                    frontier.append(item)

                        schedule_workers()
            except Exception as exc:
                self.logger.warning("In-memory scheduler error: %s", exc)
            finally:
                scheduler_done.set()
                page_queue.put(None)

        scheduler_thread = threading.Thread(target=scheduler_loop, daemon=True)
        scheduler_thread.start()

        yielded_count = 0
        try:
            while yielded_count < self.max_pages:
                try:
                    page = page_queue.get(timeout=0.05)
                except queue.Empty:
                    if scheduler_done.is_set():
                        break
                    continue
                if page is None:
                    break
                yielded_count += 1
                if self.on_page_crawled:
                    self.on_page_crawled(page)
                yield page
        finally:
            if not scheduler_done.is_set():
                if self.stop_event:
                    self.stop_event.set()
            scheduler_thread.join(timeout=2.0)
            with state_lock:
                for fut in active_futures:
                    fut.cancel()
                active_futures.clear()
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=False)

    # --- persistent queue crawler (Phase 6) ----------------------------------

    def _crawl_persistent(self, seeds: list[str]) -> Iterator[Page]:
        store = self.store
        job_id = self.job_id
        assert store is not None and job_id
        config = {
            "urls": seeds,
            "depth": self.max_depth,
            "max_pages": self.max_pages,
            "same_domain": self.same_domain,
        }
        if store.get_job(job_id) is None:
            store.create_job(job_id, config=config, status="running")
        store.update_job(job_id, status="running", stats=self.stats)
        if self.resume:
            requeued = store.reset_claimed(job_id)
            if requeued:
                self.logger.info("Resumed job %s (%d in-flight URL(s) requeued)", job_id, requeued)

        seed_domains = self._seed_domains(seeds)
        seed_entries = []
        for seed in seeds:
            normalized = normalize_url(seed)
            if not normalized:
                continue
            seed_entries.append((
                normalized,
                0,
                _root_domain(normalized),
                self._sitemap_lastmods.get(normalized, ""),
            ))
        if seed_entries:
            store.enqueue_many(job_id, seed_entries, max_total=self.max_pages)

        queue = store.queue_stats(job_id)
        self.logger.info(
            "Persistent queue active: job=%s, queue=%d, delta=%s",
            job_id,
            queue.get("total", 0),
            self.delta,
        )
        self._persistent_pag_meta: dict[str, tuple[bool, bool]] = {}
        self._persistent_pag_queued = 0
        self._persistent_seen_final: set[str] = set()
        self._persistent_seen_hashes: set[str] = set()
        self._persistent_seen_schema: dict[str, set[Any]] = {}

        if self.concurrency > 1:
            yield from self._crawl_persistent_concurrent(seed_domains)
        else:
            yield from self._crawl_persistent_sequential(seed_domains)
        self.flush_saved_files()
        stopped = bool(self.stop_event and self.stop_event.is_set())
        store.update_job(job_id, status="stopped" if stopped else "completed", stats=self.stats)

    def _persistent_enqueue(self, outcome: dict[str, Any], seed_domains: set[str]) -> None:
        if self.store is None or not self.job_id:
            return
        if outcome["kind"] not in {"page", "unchanged"}:
            return
        child_items, _, self._persistent_pag_queued = self._collect_child_items(
            outcome,
            seen=None,
            current_total=0,
            pagination_queued=self._persistent_pag_queued,
        )
        entries: list[tuple[str, int, str, str, int]] = []
        for candidate, cand_depth, cand_domain, is_pag, via_html in child_items:
            if is_pag:
                prio = 80
                self._persistent_pag_meta[candidate] = (True, via_html)
            else:
                # Prioritize shallower hub/pagination pages so workers never starve waiting for links
                prio = max(0, 50 - cand_depth * 5)
                if re.search(r"(?:page[-_/]?\d+|p=\d+|index\.html?$|/category/)", candidate, re.IGNORECASE):
                    prio += 20
            entries.append((
                candidate,
                cand_depth,
                cand_domain,
                self._sitemap_lastmods.get(candidate, ""),
                prio,
            ))
        if entries:
            self.store.enqueue_many(self.job_id, entries, max_total=self.max_pages)

    def _persistent_finish(self, outcome: dict[str, Any], claimed: dict[str, Any]) -> None:
        """Persist completion, retry, or DLQ state for one claimed URL."""
        assert self.store is not None and self.job_id
        kind = outcome.get("kind")
        url = outcome.get("url") or claimed["url"]
        depth = int(outcome.get("depth", claimed.get("depth", 0)))
        if outcome.get("duplicate_redirect") or outcome.get("duplicate_content"):
            reason = "duplicate redirect" if outcome.get("duplicate_redirect") else "duplicate paginated content"
            self.store.mark_skipped(
                self.job_id,
                claimed["url"],
                reason,
                depth=depth,
                status_code=outcome.get("status_code"),
            )
            return
        if kind in {"page", "unchanged"}:
            page = outcome.get("page")
            self.store.complete(
                self.job_id,
                url,
                depth=depth,
                status="done" if kind == "page" else "unchanged",
                status_code=int(outcome.get("status_code", 0) or 0),
                hash_value=str(outcome.get("content_hash", "") or ""),
                etag=str(outcome.get("etag", "") or ""),
                last_modified=str(outcome.get("last_modified", "") or ""),
                title=str(getattr(page, "title", "") or ""),
                attempts=int(claimed.get("attempts", 0) or 0) + 1,
                queue_url=claimed["url"],
            )
            return
        if kind == "skip":
            self.store.mark_skipped(
                self.job_id,
                claimed["url"],
                str(outcome.get("reason", "skipped")),
                depth=depth,
                status_code=outcome.get("status_code"),
            )
            return
        if kind == "failed":
            attempts = int(claimed.get("attempts", 0) or 0) + 1
            error_type = str(outcome.get("error_type") or "unknown")
            retryable = self.retry_policy.should_retry(error_type, attempts)
            delay = self._retry_delay(attempts, outcome.get("retry_after")) if retryable else 0.0
            result = self.store.fail(
                self.job_id,
                claimed["url"],
                depth=depth,
                category=error_type,
                message=str(outcome.get("message", "")),
                status_code=outcome.get("status_code"),
                retryable=retryable,
                delay_seconds=delay,
            )
            if result.get("retry"):
                self._stat("pages_retried")
                self.logger.info(
                    "Retry %d/%d scheduled for %s in %.1fs (%s)",
                    attempts,
                    self.max_retries,
                    claimed["url"],
                    delay,
                    error_type,
                )
                return
            self._stat("pages_failed")
            self.logger.warning("Adding %s to the dead-letter queue (%s)", claimed["url"], error_type)
            page_entry = {
                "url": claimed["url"],
                "depth": depth,
                "error_category": error_type,
                "status_code": outcome.get("status_code"),
                "message": str(outcome.get("message", "")),
                "attempts": attempts,
            }
            with self._stats_lock:
                self.failures.append(page_entry)
            if self.on_failure is not None:
                try:
                    self.on_failure(page_entry)
                except Exception as cb_exc:  # pragma: no cover - user callback
                    self.logger.debug("Failure callback raised: %s", cb_exc)

    def _persistent_precheck(self, claimed: dict[str, Any], seed_domains: set[str]) -> dict[str, Any] | None:
        """Skip an unchanged sitemap URL without making an HTTP request."""
        cached_page = self._sitemap_unchanged(
            claimed["url"],
            seed_domains,
            lastmod=str(claimed.get("sitemap_lastmod") or ""),
        )
        if cached_page is None:
            return None
        cached = self.delta_cache.get(claimed["url"]) if self.delta_cache else None
        links = self._cached_links(cached, int(claimed.get("depth", 0)), seed_domains)
        self._stat("pages_unchanged")
        return {
            "kind": "unchanged",
            "url": claimed["url"],
            "requested_url": normalize_url(claimed["url"]),
            "depth": claimed["depth"],
            "status_code": 304,
            "content_hash": cached_page.content_hash,
            "links": links,
            "pagination_links": [],
            "pagination_source": "",
            "page": Page(
                url=claimed["url"],
                depth=claimed["depth"],
                title="Unchanged (sitemap lastmod)",
                html="",
                status_code=304,
                content_hash=cached_page.content_hash,
                changed=False,
                unchanged=True,
            ),
        }

    def _wait_for_retry(self, job_id: str) -> bool:
        """Wait for the next delayed retry. Return False when nothing is left."""
        if self.store is None:
            return False
        wait = self.store.next_available_in(job_id)
        if wait is None:
            return False
        seconds = min(max(wait, 0.01), 1.0)
        if self.stop_event:
            self.stop_event.wait(seconds)
        else:
            time.sleep(seconds)
        return True

    def _persistent_accept(self, outcome: dict[str, Any], is_pagination: bool) -> bool:
        final_url = outcome.get("url") or ""
        req_url = outcome.get("requested_url") or final_url
        if (
            self.store is not None
            and self.job_id
            and final_url
            and final_url != req_url
            and final_url not in self._persistent_seen_final
            and self.store.is_visited(self.job_id, final_url)
        ):
            self._persistent_seen_final.add(final_url)
        return self._accept_outcome(
            outcome,
            is_pagination=is_pagination,
            seen_final_urls=self._persistent_seen_final,
            seen_content_hashes=self._persistent_seen_hashes,
            seen_schema_keys=self._persistent_seen_schema,
        )

    def _crawl_persistent_sequential(self, seed_domains: set[str]) -> Iterator[Page]:
        assert self.store is not None
        job_id = self.job_id or ""
        last_stats_flush = time.monotonic()
        yielded_count = 0
        while yielded_count < self.max_pages:
            if self.stop_event and self.stop_event.is_set():
                self.logger.info("Crawl stopped by request.")
                self.store.reset_claimed(job_id)
                break
            claimed = self.store.claim(job_id, worker_id=self.worker_id)
            if claimed is None:
                if not self._wait_for_retry(job_id):
                    break
                continue
            is_pag, via_html = self._persistent_pag_meta.get(claimed["url"], (False, False))
            outcome = self._persistent_precheck(claimed, seed_domains)
            if outcome is None:
                outcome = self._fetch_outcome(
                    claimed["url"],
                    claimed["depth"],
                    seed_domains,
                    via_html_pagination=via_html,
                )
            if outcome["kind"] == "stopped":
                self.store.reset_claimed(job_id)
                break
            accepted = self._persistent_accept(outcome, is_pag)
            if accepted:
                self._persistent_enqueue(outcome, seed_domains)
            self._persistent_finish(outcome, claimed)
            now_mono = time.monotonic()
            if now_mono - last_stats_flush >= 1.0:
                self.store.update_job(job_id, stats=self.stats)
                last_stats_flush = now_mono
            if not accepted:
                continue
            page = outcome.get("page")
            if page is not None:
                yielded_count += 1
                if self.on_page_crawled:
                    self.on_page_crawled(page)
                yield page

    def _crawl_persistent_concurrent(self, seed_domains: set[str]) -> Iterator[Page]:
        import concurrent.futures
        import queue

        assert self.store is not None
        store = self.store
        job_id = self.job_id or ""
        state_lock = threading.Lock()
        active: dict[concurrent.futures.Future, dict[str, Any]] = {}
        page_queue: queue.Queue[Page | None] = queue.Queue(maxsize=max(50, self.concurrency * 2))
        scheduler_done = threading.Event()

        def worker_task(claimed: dict[str, Any], via_html: bool) -> dict[str, Any]:
            if self.stop_event and self.stop_event.is_set():
                return {"kind": "stopped", "url": claimed["url"], "depth": claimed["depth"]}
            prechecked = self._persistent_precheck(claimed, seed_domains)
            if prechecked is not None:
                return prechecked
            return self._fetch_outcome(
                claimed["url"],
                claimed["depth"],
                seed_domains,
                via_html_pagination=via_html,
            )

        def schedule() -> int:
            needed = self.concurrency - len(active)
            if needed <= 0 or (self.stop_event and self.stop_event.is_set()):
                return 0
            claimed_list = store.claim_many(job_id, worker_id=self.worker_id, limit=needed)
            for claimed in claimed_list:
                _, via_html = self._persistent_pag_meta.get(claimed["url"], (False, False))
                fut = executor.submit(worker_task, claimed, via_html)
                active[fut] = claimed
            return len(claimed_list)

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=self.concurrency)

        def scheduler_loop() -> None:
            last_stats_flush = time.monotonic()
            try:
                with state_lock:
                    schedule()
                while not (self.stop_event and self.stop_event.is_set()):
                    with state_lock:
                        if not active:
                            # No in-flight work: either delayed retries are waiting
                            # or the queue is exhausted.
                            if schedule() == 0:
                                if not self._wait_for_retry(job_id):
                                    break
                            continue
                        current = list(active.keys())

                    done, _ = concurrent.futures.wait(
                        current, timeout=0.02, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    with state_lock:
                        for fut in done:
                            claimed = active.pop(fut, None)
                            if claimed is None:
                                continue
                            try:
                                outcome = fut.result()
                            except Exception as exc:
                                self.logger.warning("Worker task error: %s", exc)
                                outcome = {
                                    "kind": "failed",
                                    "url": claimed["url"],
                                    "depth": claimed["depth"],
                                    "error_type": "unknown",
                                    "message": str(exc),
                                }
                            if outcome.get("kind") == "stopped":
                                continue
                            is_pag, _ = self._persistent_pag_meta.get(claimed["url"], (False, False))
                            accepted = self._persistent_accept(outcome, is_pag)
                            if accepted:
                                self._persistent_enqueue(outcome, seed_domains)
                            self._persistent_finish(outcome, claimed)
                            if accepted:
                                page = outcome.get("page")
                                if page is not None:
                                    page_queue.put(page)

                        now_mono = time.monotonic()
                        if now_mono - last_stats_flush >= 1.0:
                            store.update_job(job_id, stats=self.stats)
                            last_stats_flush = now_mono
                        schedule()
            except Exception as exc:
                self.logger.warning("Scheduler loop encountered error: %s", exc)
            finally:
                scheduler_done.set()
                page_queue.put(None)

        scheduler_thread = threading.Thread(target=scheduler_loop, daemon=True)
        scheduler_thread.start()

        yielded_count = 0
        try:
            while yielded_count < self.max_pages:
                try:
                    page = page_queue.get(timeout=0.05)
                except queue.Empty:
                    if scheduler_done.is_set():
                        break
                    continue
                if page is None:
                    break
                yielded_count += 1
                if self.on_page_crawled:
                    self.on_page_crawled(page)
                yield page
        finally:
            if not scheduler_done.is_set():
                if self.stop_event:
                    self.stop_event.set()
            scheduler_thread.join(timeout=2.0)
            with state_lock:
                for fut in active:
                    fut.cancel()
                active.clear()
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=False)
            if self.stop_event and self.stop_event.is_set():
                try:
                    store.reset_claimed(job_id)
                except Exception:
                    pass

    # --- checkpoint helpers --------------------------------------------------

    def flush_saved_files(self) -> None:
        """Batch flush any pending (url, filename) checkpoint writes to SQLite."""
        if not hasattr(self, "_pending_saved_files"):
            return
        with self._stats_lock:
            to_flush = self._pending_saved_files[:]
            self._pending_saved_files.clear()
        if not to_flush:
            return
        if self.store is not None and self.job_id:
            try:
                self.store.set_file_many(self.job_id, to_flush)
            except Exception as exc:
                self.logger.debug("Could not batch record saved files: %s", exc)
        if self.delta_cache is not None:
            for url, filename in to_flush:
                try:
                    self.delta_cache.set_file(url, filename)
                except Exception:
                    pass

    def record_page_saved(self, page: Page, filename: str) -> None:
        """Attach the saved filename to the durable checkpoint and delta cache."""
        url = getattr(page, "url", "")
        if not url or not filename:
            return
        if not hasattr(self, "_pending_saved_files"):
            self._pending_saved_files: list[tuple[str, str]] = []
        with self._stats_lock:
            self._pending_saved_files.append((url, filename))
            should_flush = len(self._pending_saved_files) >= 25
        if should_flush:
            self.flush_saved_files()

    def circuit_snapshot(self) -> dict[str, Any]:
        try:
            return dict(self.fetcher.circuit.snapshot())
        except Exception:
            return {}
