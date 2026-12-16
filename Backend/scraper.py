"""Single-URL scrape service shared by the REST API and Python callers."""

from __future__ import annotations

import logging
from typing import Any

try:
    from .extractor import _DEFAULT_CHUNK_OVERLAP, PageContent, extract_structured, validate_selectors
    from .fetcher import Fetcher
    from .renderer import PlaywrightRenderer, is_js_shell_html
except ImportError:  # pragma: no cover - direct script execution
    from extractor import _DEFAULT_CHUNK_OVERLAP, PageContent, extract_structured, validate_selectors
    from fetcher import Fetcher
    from renderer import PlaywrightRenderer, is_js_shell_html


def scrape_url(
    url: str,
    *,
    render_js: bool = False,
    target_selector: str | None = None,
    exclude_selectors: list[str] | None = None,
    schema: dict[str, Any] | str | None = None,
    respect_robots: bool = True,
    chunk_size: int = 0,
    chunk_overlap: int = _DEFAULT_CHUNK_OVERLAP,
    extract_media: bool = False,
    download_media: bool = False,
    media_types: set[str] | list[str] | None = None,
    output_dir: str | None = None,
    impersonate: str | bool | None = None,
    proxy: str | None = None,
    proxies: str | list[str] | None = None,
    rotate_user_agent: bool = False,
    delay: float = 0.0,
    wait_until: str = "domcontentloaded",
    wait_for_selector: str | None = None,
    wait_timeout_ms: int | None = None,
    render_timeout_ms: int | None = None,
    block_assets: bool = True,
    auto_render_js: bool = False,
    infinite_scroll: bool = False,
    max_scrolls: int = 10,
    scroll_pause_ms: int = 800,
    logger: logging.Logger | None = None,
    fetcher: Fetcher | None = None,
    renderer: PlaywrightRenderer | None = None,
) -> PageContent:
    """Fetch and extract a single URL immediately.

    Raises :class:`Backend.fetcher.FetchError` subclasses on network, robots,
    or content-type failures so callers can map them to HTTP status codes.
    """
    logger = logger or logging.getLogger(__name__)
    validate_selectors(target_selector, exclude_selectors)
    owns_fetcher = fetcher is None
    fetcher = fetcher or Fetcher(
        logger=logger,
        respect_robots=respect_robots,
        delay=delay,
        impersonate=impersonate,
        proxy=proxy,
        proxies=proxies,
        rotate_user_agent=rotate_user_agent,
    )
    owns_renderer = False

    try:
        result = fetcher.fetch(url)
        html = result.html
        final_url = result.final_url or url
        should_render = bool(render_js or infinite_scroll or (auto_render_js and is_js_shell_html(html)))

        if should_render:
            if renderer is None:
                renderer = PlaywrightRenderer(logger)
                owns_renderer = True
            render_kwargs: dict[str, Any] = {}
            if render_timeout_ms is not None:
                render_kwargs["timeout_ms"] = render_timeout_ms
            if wait_until != "domcontentloaded":
                render_kwargs["wait_until"] = wait_until
            if wait_for_selector:
                render_kwargs["wait_for_selector"] = wait_for_selector
            if wait_timeout_ms is not None:
                render_kwargs["wait_timeout_ms"] = wait_timeout_ms
            if not block_assets:
                render_kwargs["block_assets"] = False
            if infinite_scroll:
                render_kwargs["infinite_scroll"] = True
                render_kwargs["max_scrolls"] = max_scrolls
                render_kwargs["scroll_pause_ms"] = scroll_pause_ms
            rendered_html = renderer.render(final_url, **render_kwargs) if render_kwargs else renderer.render(final_url)
            if rendered_html:
                html = rendered_html

        document = extract_structured(
            html,
            url=final_url,
            target_selector=target_selector,
            exclude_selectors=exclude_selectors,
            schema=schema,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            extract_media=extract_media,
            media_types=media_types,
        )
        if download_media and output_dir and document.media:
            try:
                from .media import MediaItem, download_media_file
            except ImportError:
                from media import MediaItem, download_media_file
            from pathlib import Path
            out_p = Path(output_dir)
            for m_dict in document.media:
                m_item = MediaItem(
                    page_url=m_dict.get("page_url", final_url),
                    media_type=m_dict.get("media_type", "image"),
                    media_url=m_dict.get("media_url", ""),
                    filename=m_dict.get("filename", ""),
                    extension=m_dict.get("extension", ""),
                    alt=m_dict.get("alt", ""),
                )
                if download_media_file(m_item, out_p, session=fetcher.session):
                    m_dict["downloaded_path"] = m_item.downloaded_path
                    m_dict["download_status"] = m_item.download_status
                    m_dict["size_bytes"] = m_item.size_bytes
        document.status_code = result.status_code
        return document
    finally:
        if owns_renderer and renderer is not None:
            renderer.close()
        if owns_fetcher:
            fetcher.close()
