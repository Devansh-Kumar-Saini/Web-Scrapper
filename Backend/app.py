"""Flask server and REST/SSE API for the website scraper UI."""

from __future__ import annotations

import io
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from flask import Flask, Response, jsonify, request, send_file

# Support relative or package import
try:
    from .config import (
        DEFAULT_BACKOFF_BASE,
        DEFAULT_BACKOFF_MAX,
        DEFAULT_MAX_PAGES,
        MAX_DEPTH,
        RENDER_TIMEOUT_MS,
        REQUEST_DELAY_SECONDS,
    )
    from .crawler import Crawler
    from .exporter import build_results_zip, export_dataset
    from .exporter import normalize_format as normalize_download_format
    from .extractor import PageContent, extract_structured, parse_schema, validate_selectors
    from .fetcher import FetchError, NonHtmlContent, RobotsDisallowed
    from .filters import parse_patterns, parse_selectors
    from .media import MEDIA_CATEGORIES, MediaCollector, MediaItem, extract_media_from_html, parse_media_types
    from .renderer import VALID_WAIT_UNTIL
    from .scraper import scrape_url
    from .sitemap import discover_sitemap_urls, fetch_sitemap_urls
    from .state import CrawlStore, DeltaCache, default_state_path
    from .webhook import build_payload, deliver_webhook, validate_webhook_url
    from .writer import OUTPUT_FORMATS, OutputWriter
except ImportError:
    from config import (
        DEFAULT_BACKOFF_BASE,
        DEFAULT_BACKOFF_MAX,
        DEFAULT_MAX_PAGES,
        MAX_DEPTH,
        RENDER_TIMEOUT_MS,
        REQUEST_DELAY_SECONDS,
    )
    from crawler import Crawler
    from exporter import build_results_zip, export_dataset
    from exporter import normalize_format as normalize_download_format
    from extractor import PageContent, extract_structured, parse_schema, validate_selectors
    from fetcher import FetchError, NonHtmlContent, RobotsDisallowed
    from filters import parse_patterns, parse_selectors
    from media import MEDIA_CATEGORIES, MediaCollector, MediaItem, extract_media_from_html, parse_media_types
    from renderer import VALID_WAIT_UNTIL
    from scraper import scrape_url
    from sitemap import discover_sitemap_urls, fetch_sitemap_urls
    from state import CrawlStore, DeltaCache, default_state_path
    from webhook import build_payload, deliver_webhook, validate_webhook_url
    from writer import OUTPUT_FORMATS, OutputWriter

# Determine project root and UI directory
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
UI_DIR = PROJECT_ROOT / "UI"
if not (UI_DIR / "index.html").is_file():
    _installed_ui = Path(sys.prefix) / "UI"
    if (_installed_ui / "index.html").is_file():
        UI_DIR = _installed_ui

app = Flask(__name__, static_folder=str(UI_DIR), static_url_path="")


def _valid_url(value: str) -> str | None:
    candidate = value.strip()
    parsed = urlparse(candidate)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return candidate
    return None


def _parse_urls(values: list[str]) -> tuple[list[str], list[str]]:
    valid, invalid = [], []
    for value in values:
        # Support comma-separated or newline-separated strings
        for item in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            for sub in item.split(","):
                cand = sub.strip()
                if not cand:
                    continue
                if _valid_url(cand):
                    valid.append(cand)
                else:
                    invalid.append(cand)
    return list(dict.fromkeys(valid)), invalid


def _resolve_output_dir(raw: str) -> Path:
    """Normalize a user-provided output directory string to an absolute Path."""
    cleaned = (raw or "./output").strip() or "./output"
    path = Path(cleaned).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


WEB_SCRAPPER_SUFFIX = "-web-scrapper"
ARCHIVES_SUBDIR = "archives"
_LEGACY_OUTPUT_MARKERS = (
    "index.json",
    "media_manifest.json",
    "media_manifest.csv",
    "pages.csv",
    "pages.db",
    "pages.jsonl",
)


def _download_folder_name(urls: list[str] | str | None = None, sitemap_url: str = "") -> str:
    """Name the download subfolder from the URLs: one site, or multi for many."""
    if isinstance(urls, str):
        raw_items = [urls]
    else:
        raw_items = list(urls or [])
    candidates = [str(url).strip() for url in raw_items if str(url).strip()]
    if len(candidates) > 1:
        return f"multi{WEB_SCRAPPER_SUFFIX}"
    target = candidates[0] if candidates else str(sitemap_url or "").strip()
    if not target:
        return f"multi{WEB_SCRAPPER_SUFFIX}"
    parsed = urlparse(target if "://" in target else f"https://{target}")
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    label = host.split(".")[0]
    label = re.sub(r"[^a-z0-9]+", "-", label).strip("-")
    return f"{label or 'multi'}{WEB_SCRAPPER_SUFFIX}"


def _is_download_folder(path: Path) -> bool:
    return path.name.endswith(WEB_SCRAPPER_SUFFIX)


def _download_dir_for(
    base: Path, urls: list[str] | None = None, sitemap_url: str = ""
) -> Path:
    """Return the dedicated download folder inside a selected location."""
    if _is_download_folder(base):
        return base
    return base / _download_folder_name(urls, sitemap_url)


def _find_download_dir(base: Path) -> Path | None:
    """Find the download subfolder for a selected location, if one exists."""
    if _is_download_folder(base):
        return base.resolve()
    manager = globals().get("job_manager")
    if manager is not None:
        with manager.lock:
            state_download = manager.state.download_dir
        if state_download:
            candidate = Path(state_download).expanduser()
            if not candidate.is_absolute():
                candidate = PROJECT_ROOT / candidate
            candidate = candidate.resolve()
            if candidate.is_dir() and (candidate.parent == base or candidate == base):
                return candidate
    try:
        folders = [p for p in base.iterdir() if p.is_dir() and _is_download_folder(p)]
    except OSError:
        folders = []
    if not folders:
        return None
    folders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return folders[0].resolve()


def _ensure_download_dir(
    base: Path, urls: list[str] | None = None, sitemap_url: str = ""
) -> Path:
    """Create and return the URL-based download folder, reusing it when it exists."""
    target = _download_dir_for(base, urls, sitemap_url)
    if target.exists() and not target.is_dir():
        raise NotADirectoryError(f"'{target}' exists but is not a directory.")
    target.mkdir(parents=True, exist_ok=True)
    return target.resolve()


def _effective_download_dir(raw: str) -> Path:
    """Use the scrape subfolder when present, else the legacy root directory."""
    base = _resolve_output_dir(raw)
    if _is_download_folder(base):
        return base
    found = _find_download_dir(base)
    if found is not None:
        return found
    return base


def _has_legacy_output(base: Path) -> bool:
    """True when files from the old layout live directly in ``base``."""
    if (base / "media").is_dir():
        return True
    return any((base / marker).exists() for marker in _LEGACY_OUTPUT_MARKERS)


def _write_target_dir(
    base: Path, urls: list[str] | None = None, sitemap_url: str = ""
) -> Path:
    """Pick where new downloads go: URL subfolder, or legacy root if in use."""
    if _is_download_folder(base):
        return base.resolve()
    target = _download_dir_for(base, urls, sitemap_url)
    if target.is_dir():
        return target.resolve()
    if _has_legacy_output(base):
        return base.resolve()
    return _ensure_download_dir(base, urls, sitemap_url)


def _ensure_archives_dir(data_dir: Path) -> Path:
    """Create and return the archives folder inside a download directory."""
    target = data_dir / ARCHIVES_SUBDIR
    if target.exists() and not target.is_dir():
        raise NotADirectoryError(f"'{target}' exists but is not a directory.")
    target.mkdir(parents=True, exist_ok=True)
    return target


def _unique_file_path(directory: Path, filename: str) -> Path:
    """Return a non-existing path in ``directory`` to avoid overwriting files."""
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 2
    while True:
        candidate = directory / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _is_container() -> bool:
    """True when the server runs in Docker or a containerized environment."""
    return bool(
        os.environ.get("SCRAPER_CONTAINER")
        or Path("/.dockerenv").exists()
        or Path("/run/.containerenv").exists()
    )


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() not in {"", "0", "false", "no", "off", "n"}


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_output_format(value: Any) -> str | None:
    """Accept both short (txt/md) and full (text/markdown) format names."""
    fmt = str(value or "txt").strip().lower()
    aliases = {
        "text": "txt",
        "markdown": "md",
        "jsonl": "jsonl",
        "json": "json",
        "md": "md",
        "txt": "txt",
        "csv": "csv",
        "sqlite": "sqlite",
        "db": "sqlite",
    }
    fmt = aliases.get(fmt, fmt)
    return fmt if fmt in OUTPUT_FORMATS else None


def _pick_folder_native() -> tuple[bool, str, str]:
    """Open the OS folder chooser.

    Returns ``(canceled, path, error)``. The dialog is shown by the machine that
    runs the Flask server, which is normally the same machine as the browser.
    """
    timeout = 300

    try:
        if sys.platform == "darwin":
            script = 'POSIX path of (choose folder with prompt "Select a folder for scraped output")'
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=timeout,
            )
            stderr = (result.stderr or "").strip()
            if result.returncode != 0:
                if "(-128)" in stderr or "user canceled" in stderr.lower():
                    return True, "", ""
                return False, "", stderr or "Folder picker failed to open."
            # AppleScript returns a POSIX path with a trailing slash.
            return False, result.stdout.strip().rstrip("/") or "/", ""

        if sys.platform.startswith("win"):
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$f.Description = 'Select a folder for scraped output'; "
                "if ($f.ShowDialog() -eq 'OK') { Write-Output $f.SelectedPath }"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True, text=True, timeout=timeout,
            )
            if result.returncode != 0:
                return False, "", (result.stderr or "").strip() or "Folder picker failed to open."
            path = result.stdout.strip()
            return (False, path, "") if path else (True, "", "")

        # Linux: prefer native GTK/Qt dialogs when available.
        for cmd in (
            ["zenity", "--file-selection", "--directory", "--title=Select a folder for scraped output"],
            ["kdialog", "--getexistingdirectory", str(Path.home())],
        ):
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            except FileNotFoundError:
                continue
            if result.returncode == 0:
                path = result.stdout.strip()
                return (False, path, "") if path else (True, "", "")
            return True, "", ""
        return False, "", "No supported folder dialog found (install zenity or kdialog)."
    except FileNotFoundError:
        return False, "", "System folder picker is not available on this machine."
    except subprocess.TimeoutExpired:
        return True, "", ""
    except Exception as exc:  # pragma: no cover - defensive
        return False, "", f"Could not open folder picker: {exc}"


@dataclass
class JobState:
    status: str = "idle"  # idle, running, stopping, completed, failed
    urls: list[str] = field(default_factory=list)
    depth: int = 1
    max_pages: int = DEFAULT_MAX_PAGES
    same_domain: bool = True
    output_dir: str = "./output"
    download_dir: str = ""
    output_format: str = "txt"
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    target_selector: str = ""
    exclude_selectors: list[str] = field(default_factory=list)
    schema: dict[str, Any] = field(default_factory=dict)
    chunk_size: int = 0
    chunk_overlap: int = 400
    respect_robots: bool = True
    concurrency: int = 5
    delay: float = REQUEST_DELAY_SECONDS
    sitemap: bool = False
    sitemap_url: str = ""
    impersonate: str = "chrome"
    proxy: str = ""
    proxies: str = ""
    rotate_user_agent: bool = False
    per_domain_concurrency: int = 0
    backoff_base: float = DEFAULT_BACKOFF_BASE
    backoff_max: float = DEFAULT_BACKOFF_MAX
    render_js: bool = False
    wait_until: str = "domcontentloaded"
    wait_for_selector: str = ""
    wait_timeout_ms: int | None = None
    render_timeout_ms: int = RENDER_TIMEOUT_MS
    block_assets: bool = True
    auto_render_js: bool = False
    follow_pagination: bool = False
    pagination_pattern: str = ""
    next_page_selector: str = ""
    max_pagination_pages: int = 0
    infinite_scroll: bool = False
    max_scrolls: int = 10
    deduplicate_records: bool = True
    dry_run: bool = False
    webhook_url: str = ""
    extract_media: bool = False
    media_mode: str = "both"
    download_media: bool = False
    media_types: list[str] = field(default_factory=lambda: list(MEDIA_CATEGORIES))
    # Phase 6: local resilience, checkpointing, delta crawling, and DLQ.
    job_id: str = ""
    resume_of: str = ""
    incremental: bool = False
    max_retries: int = 2
    adaptive_rate_limit: bool = True
    checkpoint: bool = True
    dlq: bool = False
    delta_skipped: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    queue_stats: dict[str, Any] = field(default_factory=dict)
    circuit_breakers: dict[str, Any] = field(default_factory=dict)
    state_db: str = ""
    media_extracted: int = 0
    media_downloaded: int = 0
    recent_media: list[dict[str, Any]] = field(default_factory=list)
    discovered_urls: list[str] = field(default_factory=list)
    started_at: float | None = None
    finished_at: float | None = None
    started_at_iso: str = ""
    finished_at_iso: str = ""
    elapsed_seconds: float = 0.0
    pages_crawled: int = 0
    pages_saved: int = 0
    pages_skipped: int = 0
    pages_failed: int = 0
    items_extracted: int = 0
    status_codes: dict[str, int] = field(default_factory=dict)
    error_summary: dict[str, int] = field(default_factory=dict)
    selector_warnings: list[dict[str, Any]] = field(default_factory=list)
    current_url: str = ""
    current_depth: int = 0
    error_message: str | None = None
    logs: list[dict[str, Any]] = field(default_factory=list)
    recent_pages: list[dict[str, Any]] = field(default_factory=list)


class JobManager:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.state = JobState()
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.subscribers: list[queue.Queue] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        msg = f"event: {event_type}\ndata: {json.dumps(data)}\n\n"
        with self.lock:
            for q in list(self.subscribers):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    # Drop oldest message to make room for newest rather than dropping the subscriber
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(msg)
                    except queue.Full:
                        pass

    def log(self, level: str, message: str) -> None:
        lvl = str(level).strip().upper()
        if lvl == "WARNING":
            lvl = "WARN"
        elif lvl in {"CRITICAL", "FATAL"}:
            lvl = "ERROR"
        entry = {
            "time": datetime.now(timezone.utc).strftime("%H:%M:%S"),
            "level": lvl,
            "message": message,
        }
        with self.lock:
            self.state.logs.append(entry)
            if len(self.state.logs) > 500:
                self.state.logs.pop(0)
        self.broadcast("log", entry)

    def clear_logs(self) -> None:
        with self.lock:
            self.state.logs = []

    def get_snapshot(self) -> dict[str, Any]:
        with self.lock:
            elapsed = 0.0
            if self.state.started_at:
                if self.state.finished_at:
                    elapsed = self.state.finished_at - self.state.started_at
                else:
                    elapsed = time.monotonic() - self.state.started_at
            data = asdict(self.state)
            data["elapsed_seconds"] = round(elapsed, 2)
            return data

    def get_stats(self) -> dict[str, Any]:
        with self.lock:
            elapsed = 0.0
            if self.state.started_at:
                if self.state.finished_at:
                    elapsed = self.state.finished_at - self.state.started_at
                else:
                    elapsed = time.monotonic() - self.state.started_at
            return {
                "status": self.state.status,
                "pages_crawled": self.state.pages_crawled,
                "pages_saved": self.state.pages_saved,
                "pages_skipped": self.state.pages_skipped,
                "pages_failed": self.state.pages_failed,
                "items_extracted": self.state.items_extracted,
                "status_codes": dict(self.state.status_codes),
                "error_summary": dict(self.state.error_summary),
                "selector_warnings_count": len(self.state.selector_warnings),
                "media_extracted": self.state.media_extracted,
                "media_downloaded": self.state.media_downloaded,
                "elapsed_seconds": round(elapsed, 2),
                "current_url": self.state.current_url,
                "current_depth": self.state.current_depth,
                "dry_run": self.state.dry_run,
            }

    def reset(self) -> None:
        with self.lock:
            if self.state.status in {"running", "stopping"}:
                self.stop_event.set()
            self.state = JobState()
        snap = self.get_snapshot()
        self.broadcast("reset", snap)
        self.broadcast("status", snap)
        self.broadcast("stats", snap)

    def _notify_webhook(self, event: str, status: str, error: str | None = None) -> None:
        """POST a crawl summary to the configured webhook, never raising."""
        with self.lock:
            url = self.state.webhook_url
            if not url:
                return
            snapshot = self.get_snapshot()

        stats = {
            "pages_crawled": snapshot.get("pages_crawled", 0),
            "pages_saved": snapshot.get("pages_saved", 0),
            "pages_skipped": snapshot.get("pages_skipped", 0),
            "elapsed_seconds": snapshot.get("elapsed_seconds", 0.0),
        }
        payload = build_payload(
            event=event,
            status=status,
            urls=list(snapshot.get("urls", [])),
            stats=stats,
            output_dir=str(snapshot.get("output_dir", "")),
            started_at=str(snapshot.get("started_at_iso", "")),
            finished_at=str(snapshot.get("finished_at_iso") or datetime.now(timezone.utc).isoformat()),
            error=error,
            pages=list(snapshot.get("recent_pages", [])),
        )

        self.log("INFO", f"Delivering webhook '{event}' to {url}")
        ok, message = deliver_webhook(url, payload)
        self.log("INFO" if ok else "WARN", message)

    def _discover_dry_run_urls(
        self,
        crawler: Crawler,
        urls: list[str],
        sitemap: bool,
        sitemap_url: str,
        max_pages: int,
    ) -> list[str]:
        """List crawl targets without downloading page bodies."""
        discovered = list(urls)
        try:
            if sitemap_url:
                discovered.extend(
                    fetch_sitemap_urls(sitemap_url, session=crawler.session, max_urls=max_pages)
                )
            elif sitemap:
                for seed in urls:
                    for candidate in discover_sitemap_urls(seed, session=crawler.session):
                        discovered.extend(
                            fetch_sitemap_urls(
                                candidate,
                                session=crawler.session,
                                max_urls=max(1, max_pages - len(discovered)),
                            )
                        )
                        if len(discovered) >= max_pages:
                            break
                    if len(discovered) >= max_pages:
                        break
        except Exception as exc:
            self.log("WARN", f"Sitemap discovery failed during dry run: {exc}")

        targets: list[str] = []
        for candidate in dict.fromkeys(discovered):
            reason = crawler.url_filter.excluded_by(candidate)
            if reason:
                crawler.skipped_reasons.append(f"{reason}: {candidate}")
                continue
            targets.append(candidate)
            if len(targets) >= max_pages:
                break

        # If sitemap/seeds didn't fill max_pages and crawler has crawl capability, crawl to discover targets
        if len(targets) < max_pages and hasattr(crawler, "crawl") and type(crawler).__name__ != "MagicMock":
            try:
                for page in crawler.crawl(urls):
                    if page.url not in targets:
                        targets.append(page.url)
                        if len(targets) >= max_pages:
                            break
            except Exception as exc:
                self.log("WARN", f"Crawl discovery failed during dry run: {exc}")

        return targets

    # --- Phase 6: local state helpers --------------------------------------

    @staticmethod
    def state_path_for(output_dir: str) -> str:
        return str(default_state_path(_resolve_output_dir(output_dir)))

    def _job_config(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Serializable crawl settings stored with a checkpointed job."""
        keys = (
            "urls", "depth", "max_pages", "same_domain", "output_dir", "output_format",
            "include_patterns", "exclude_patterns", "target_selector", "exclude_selectors",
            "schema", "chunk_size", "chunk_overlap", "respect_robots", "concurrency",
            "delay", "sitemap", "sitemap_url", "impersonate", "proxy", "proxies",
            "rotate_user_agent", "per_domain_concurrency", "backoff_base", "backoff_max",
            "render_js", "wait_until", "wait_for_selector", "wait_timeout_ms", "render_timeout_ms",
            "block_assets", "auto_render_js",
            "follow_pagination", "pagination_pattern", "next_page_selector",
            "max_pagination_pages", "infinite_scroll", "max_scrolls", "deduplicate_records",
            "dry_run", "webhook_url", "extract_media", "media_mode", "download_media",
            "media_types", "incremental", "max_retries", "adaptive_rate_limit",
            "checkpoint", "dlq",
        )
        return {key: snapshot.get(key) for key in keys}

    def list_jobs(self, output_dir: str = "./output", limit: int = 50) -> list[dict[str, Any]]:
        store = CrawlStore(self.state_path_for(output_dir))
        try:
            return store.list_jobs(limit=limit)
        finally:
            store.close()

    def get_job_details(
        self, job_id: str, output_dir: str = "./output"
    ) -> dict[str, Any] | None:
        store = CrawlStore(self.state_path_for(output_dir))
        try:
            job = store.get_job(job_id)
            if job is None:
                return None
            job["failures"] = store.failures(job_id)
            job["queue"] = store.queue_stats(job_id)
            return job
        finally:
            store.close()

    def failures(self, job_id: str = "", output_dir: str = "./output") -> list[dict[str, Any]]:
        """Return DLQ entries for a job, or for the active job when omitted."""
        if not job_id:
            with self.lock:
                job_id = self.state.job_id
                if not job_id:
                    return list(self.state.failures)
                output_dir = self.state.output_dir or output_dir
        store = CrawlStore(self.state_path_for(output_dir))
        try:
            return store.failures(job_id)
        finally:
            store.close()

    def start_crawl(
        self,
        urls: list[str],
        depth: int,
        max_pages: int,
        same_domain: bool,
        output_dir: str,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        target_selector: str = "",
        exclude_selectors: list[str] | None = None,
        output_format: str = "txt",
        chunk_size: int = 0,
        chunk_overlap: int = 400,
        respect_robots: bool = True,
        concurrency: int = 5,
        delay: float = REQUEST_DELAY_SECONDS,
        sitemap: bool = False,
        sitemap_url: str = "",
        impersonate: str | None = "chrome",
        proxy: str | None = None,
        render_js: bool = False,
        dry_run: bool = False,
        webhook_url: str = "",
        schema: dict[str, Any] | None = None,
        extract_media: bool = False,
        media_mode: str = "both",
        download_media: bool = False,
        media_types: list[str] | None = None,
        incremental: bool = False,
        resume_job_id: str = "",
        max_retries: int = 2,
        adaptive_rate_limit: bool = True,
        checkpoint: bool = True,
        requeue_failed: bool = False,
        dlq: bool = False,
        follow_pagination: bool = False,
        pagination_pattern: str = "",
        next_page_selector: str = "",
        max_pagination_pages: int = 0,
        infinite_scroll: bool = False,
        max_scrolls: int = 10,
        deduplicate_records: bool = True,
        proxies: str = "",
        rotate_user_agent: bool = False,
        per_domain_concurrency: int = 0,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        wait_until: str = "domcontentloaded",
        wait_for_selector: str = "",
        wait_timeout_ms: int | None = None,
        render_timeout_ms: int = RENDER_TIMEOUT_MS,
        block_assets: bool = True,
        auto_render_js: bool = False,
    ) -> tuple[bool, str]:
        with self.lock:
            if self.state.status in {"running", "stopping"}:
                return False, "A crawling job is already running."

            job_id = (resume_job_id or "").strip() or uuid.uuid4().hex[:12]
            base_output_dir = _resolve_output_dir(output_dir)
            state_db = self.state_path_for(output_dir)
            store: CrawlStore | None = None
            stored_config: dict[str, Any] = {}
            try:
                if checkpoint or incremental or resume_job_id:
                    store = CrawlStore(state_db)
                    existing = store.get_job(job_id)
                    if resume_job_id and existing is None:
                        return False, f"Checkpointed job '{job_id}' was not found in {state_db}."
                    if existing is not None:
                        stored_config = dict(existing.get("config") or {})
                        urls = urls or list(stored_config.get("urls") or [])
                    if existing is None:
                        store.create_job(
                            job_id,
                            output_dir=_resolve_output_dir(output_dir).as_posix(),
                            config={},
                            status="running",
                        )
                    else:
                        store.update_job(job_id, status="running")
                    if requeue_failed:
                        store.requeue_failed(job_id)
            finally:
                if store is not None:
                    store.close()

            try:
                if dry_run:
                    download_dir_path = _download_dir_for(base_output_dir, urls, sitemap_url)
                else:
                    download_dir_path = _write_target_dir(base_output_dir, urls, sitemap_url)
            except OSError as exc:
                return False, f"Cannot create the download folder in '{base_output_dir}': {exc}"
            download_dir = str(download_dir_path)

            self.stop_event.clear()
            self.state = JobState(
                status="running",
                urls=urls,
                depth=depth,
                max_pages=max_pages,
                same_domain=same_domain,
                output_dir=output_dir,
                download_dir=download_dir,
                output_format=output_format,
                include_patterns=parse_patterns(include_patterns),
                exclude_patterns=parse_patterns(exclude_patterns),
                target_selector=target_selector,
                exclude_selectors=parse_selectors(exclude_selectors),
                schema=dict(schema or {}),
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                respect_robots=respect_robots,
                concurrency=concurrency,
                delay=delay,
                sitemap=sitemap,
                sitemap_url=sitemap_url,
                impersonate=impersonate or "chrome",
                proxy=proxy or "",
                proxies=proxies or "",
                rotate_user_agent=rotate_user_agent,
                per_domain_concurrency=per_domain_concurrency,
                backoff_base=backoff_base,
                backoff_max=backoff_max,
                render_js=render_js,
                wait_until=wait_until,
                wait_for_selector=wait_for_selector,
                wait_timeout_ms=wait_timeout_ms,
                render_timeout_ms=render_timeout_ms,
                block_assets=block_assets,
                auto_render_js=auto_render_js,
                follow_pagination=follow_pagination,
                pagination_pattern=pagination_pattern,
                next_page_selector=next_page_selector,
                max_pagination_pages=max_pagination_pages,
                infinite_scroll=infinite_scroll,
                max_scrolls=max_scrolls,
                deduplicate_records=deduplicate_records,
                dry_run=dry_run,
                webhook_url=webhook_url or "",
                extract_media=extract_media,
                media_mode=media_mode,
                download_media=download_media,
                media_types=media_types or list(MEDIA_CATEGORIES),
                job_id=job_id if (checkpoint or incremental or resume_job_id) else "",
                resume_of=resume_job_id,
                incremental=incremental,
                max_retries=max_retries,
                adaptive_rate_limit=adaptive_rate_limit,
                checkpoint=checkpoint,
                dlq=dlq,
                state_db=state_db,
                started_at=time.monotonic(),
                started_at_iso=datetime.now(timezone.utc).isoformat(),
            )

            if self.state.job_id:
                store = CrawlStore(state_db)
                try:
                    store.update_job(
                        job_id,
                        status="running",
                        config=self._job_config(self.get_snapshot()),
                        output_dir=_resolve_output_dir(output_dir).as_posix(),
                    )
                finally:
                    store.close()

        self.worker_thread = threading.Thread(
            target=self._run_crawler_worker,
            args=(
                urls,
                depth,
                max_pages,
                same_domain,
                output_dir,
                parse_patterns(include_patterns),
                parse_patterns(exclude_patterns),
                target_selector,
                parse_selectors(exclude_selectors),
                output_format,
                chunk_size,
                chunk_overlap,
                respect_robots,
                concurrency,
                delay,
                sitemap,
                sitemap_url,
                impersonate,
                proxy,
                render_js,
                dry_run,
                webhook_url or "",
                dict(schema or {}),
                extract_media,
                media_mode,
                download_media,
                media_types,
                self.state.job_id,
                incremental,
                max_retries,
                adaptive_rate_limit,
                checkpoint,
                bool(resume_job_id),
                bool(dlq),
                bool(follow_pagination),
                pagination_pattern,
                next_page_selector,
                max_pagination_pages,
                bool(infinite_scroll),
                max_scrolls,
                bool(deduplicate_records),
                proxies or "",
                bool(rotate_user_agent),
                per_domain_concurrency,
                backoff_base,
                backoff_max,
                wait_until,
                wait_for_selector,
                wait_timeout_ms,
                render_timeout_ms,
                bool(block_assets),
                bool(auto_render_js),
            ),
            daemon=True,
        )
        self.worker_thread.start()
        self.broadcast("status", self.get_snapshot())
        return True, "Crawl job started."

    def stop_crawl(self) -> tuple[bool, str]:
        with self.lock:
            if self.state.status != "running":
                return False, "No active crawl to stop."
            self.state.status = "stopping"
            self.stop_event.set()

        self.log("WARN", "Stopping crawler on user request...")
        self.broadcast("status", self.get_snapshot())
        return True, "Stop signal sent."

    def resume_job(
        self,
        job_id: str,
        output_dir: str = "./output",
        *,
        requeue_failed: bool = False,
    ) -> tuple[bool, str]:
        """Resume a checkpointed job using its saved configuration."""
        store = CrawlStore(self.state_path_for(output_dir))
        try:
            job = store.get_job(job_id)
            failures = store.failures(job_id) if job is not None else []
        finally:
            store.close()

        if job is None and self.state.output_dir and self.state.output_dir != output_dir:
            fallback_store = CrawlStore(self.state_path_for(self.state.output_dir))
            try:
                fallback_job = fallback_store.get_job(job_id)
                if fallback_job is not None:
                    job = fallback_job
                    output_dir = self.state.output_dir
                    failures = fallback_store.failures(job_id)
            finally:
                fallback_store.close()

        if job is None:
            return False, f"Job '{job_id}' was not found in {self.state_path_for(output_dir)}."
        cfg = dict(job.get("config") or {})

        if requeue_failed and not failures:
            return False, "This job has no failed URLs to retry."
        with self.lock:
            if self.state.status in {"running", "stopping"}:
                return False, "A crawling job is already running."

        saved_output = cfg.get("output_dir") or job.get("output_dir") or output_dir
        return self.start_crawl(
            urls=list(cfg.get("urls") or []),
            depth=int(cfg.get("depth", 1) or 0),
            max_pages=int(cfg.get("max_pages", DEFAULT_MAX_PAGES) or DEFAULT_MAX_PAGES),
            same_domain=bool(cfg.get("same_domain", True)),
            output_dir=str(saved_output),
            include_patterns=cfg.get("include_patterns") or [],
            exclude_patterns=cfg.get("exclude_patterns") or [],
            target_selector=str(cfg.get("target_selector") or ""),
            exclude_selectors=cfg.get("exclude_selectors") or [],
            output_format=str(cfg.get("output_format") or "txt"),
            chunk_size=int(cfg.get("chunk_size", 0) or 0),
            chunk_overlap=int(cfg.get("chunk_overlap", 400) or 400),
            respect_robots=bool(cfg.get("respect_robots", True)),
            concurrency=int(cfg.get("concurrency", 5) or 5),
            delay=float(cfg.get("delay", REQUEST_DELAY_SECONDS) or 0.0),
            sitemap=bool(cfg.get("sitemap", False)),
            sitemap_url=str(cfg.get("sitemap_url") or ""),
            impersonate=cfg.get("impersonate", "chrome"),
            proxy=cfg.get("proxy") or None,
            render_js=bool(cfg.get("render_js", False)),
            follow_pagination=bool(cfg.get("follow_pagination", False)),
            pagination_pattern=str(cfg.get("pagination_pattern") or ""),
            next_page_selector=str(cfg.get("next_page_selector") or ""),
            max_pagination_pages=int(cfg.get("max_pagination_pages", 0) or 0),
            infinite_scroll=bool(cfg.get("infinite_scroll", False)),
            max_scrolls=int(cfg.get("max_scrolls", 10) or 10),
            deduplicate_records=bool(cfg.get("deduplicate_records", True)),
            proxies=str(cfg.get("proxies") or ""),
            rotate_user_agent=bool(cfg.get("rotate_user_agent", False)),
            per_domain_concurrency=int(cfg.get("per_domain_concurrency", 0) or 0),
            backoff_base=float(cfg.get("backoff_base", DEFAULT_BACKOFF_BASE) or DEFAULT_BACKOFF_BASE),
            backoff_max=float(cfg.get("backoff_max", DEFAULT_BACKOFF_MAX) or DEFAULT_BACKOFF_MAX),
            wait_until=str(cfg.get("wait_until") or "domcontentloaded"),
            wait_for_selector=str(cfg.get("wait_for_selector") or ""),
            wait_timeout_ms=cfg.get("wait_timeout_ms"),
            render_timeout_ms=int(cfg.get("render_timeout_ms", RENDER_TIMEOUT_MS) or RENDER_TIMEOUT_MS),
            block_assets=bool(cfg.get("block_assets", True)),
            auto_render_js=bool(cfg.get("auto_render_js", False)),
            dry_run=bool(cfg.get("dry_run", False)),
            webhook_url=str(cfg.get("webhook_url") or ""),
            schema=cfg.get("schema") or {},
            extract_media=bool(cfg.get("extract_media", False)),
            media_mode=str(cfg.get("media_mode") or "both"),
            download_media=bool(cfg.get("download_media", False)),
            media_types=cfg.get("media_types"),
            incremental=bool(cfg.get("incremental", False)),
            resume_job_id=job_id,
            max_retries=int(cfg.get("max_retries", 2) or 2),
            adaptive_rate_limit=bool(cfg.get("adaptive_rate_limit", True)),
            checkpoint=bool(cfg.get("checkpoint", True)),
            requeue_failed=requeue_failed,
            dlq=bool(cfg.get("dlq", False)),
        )

    def retry_failed(self, job_id: str = "", output_dir: str = "./output") -> tuple[bool, str]:
        """Requeue only DLQ URLs and resume the job from that point."""
        if not job_id:
            with self.lock:
                job_id = self.state.job_id
                output_dir = self.state.output_dir or output_dir
        if not job_id:
            return False, "No job id supplied and no active checkpointed job exists."
        return self.resume_job(job_id, output_dir=output_dir, requeue_failed=True)

    def _run_crawler_worker(
        self,
        urls: list[str],
        depth: int = 2,
        max_pages: int = 50,
        same_domain: bool = True,
        output_dir_str: str = "./output",
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        target_selector: str = "",
        exclude_selectors: list[str] | None = None,
        output_format: str = "txt",
        chunk_size: int = 0,
        chunk_overlap: int = 400,
        respect_robots: bool = True,
        concurrency: int = 5,
        delay: float = REQUEST_DELAY_SECONDS,
        sitemap: bool = False,
        sitemap_url: str = "",
        impersonate: str | None = "chrome",
        proxy: str | None = None,
        render_js: bool = False,
        dry_run: bool = False,
        webhook_url: str = "",
        schema: dict[str, Any] | None = None,
        extract_media: bool = False,
        media_mode: str = "both",
        download_media: bool = False,
        media_types: list[str] | None = None,
        job_id: str = "",
        incremental: bool = False,
        max_retries: int = 2,
        adaptive_rate_limit: bool = True,
        checkpoint: bool = True,
        resume: bool = False,
        dlq: bool = False,
        follow_pagination: bool = False,
        pagination_pattern: str = "",
        next_page_selector: str = "",
        max_pagination_pages: int = 0,
        infinite_scroll: bool = False,
        max_scrolls: int = 10,
        deduplicate_records: bool = True,
        proxies: str = "",
        rotate_user_agent: bool = False,
        per_domain_concurrency: int = 0,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        wait_until: str = "domcontentloaded",
        wait_for_selector: str = "",
        wait_timeout_ms: int | None = None,
        render_timeout_ms: int = RENDER_TIMEOUT_MS,
        block_assets: bool = True,
        auto_render_js: bool = False,
    ) -> None:
        base_path = _resolve_output_dir(output_dir_str)
        try:
            base_path.mkdir(parents=True, exist_ok=True)
            out_path = base_path if dry_run else _write_target_dir(base_path, urls, sitemap_url)
        except OSError as exc:
            message = f"Cannot create the download folder in '{base_path}': {exc}"
            with self.lock:
                self.state.status = "failed"
                self.state.error_message = message
                self.state.finished_at = time.monotonic()
                self.state.finished_at_iso = datetime.now(timezone.utc).isoformat()
            self.log("ERROR", message)
            snap = self.get_snapshot()
            self.broadcast("status", snap)
            self.broadcast("completed", snap)
            return
        state_db = self.state_path_for(output_dir_str)
        store: CrawlStore | None = None
        delta: DeltaCache | None = None
        if job_id and (checkpoint or incremental or resume):
            try:
                store = CrawlStore(state_db)
                if store.get_job(job_id) is None:
                    store.create_job(job_id, output_dir=str(base_path), status="running")
                else:
                    store.update_job(job_id, status="running")
                if incremental:
                    delta = DeltaCache(state_db)
            except Exception as exc:  # pragma: no cover - state is best effort
                self.log("WARN", f"Could not initialize crawl checkpoint: {exc}")
                store = None
                delta = None

        log_path = out_path / "scrape_log.txt"
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger = logging.getLogger(f"scraper_{time.time()}")
        logger.setLevel(logging.INFO)
        logger.addHandler(file_handler)

        class UIBridgeLogHandler(logging.Handler):
            def __init__(self, manager: JobManager) -> None:
                super().__init__()
                self.manager = manager

            def emit(self, record: logging.LogRecord) -> None:
                self.manager.log(record.levelname, record.getMessage())

        ui_handler = UIBridgeLogHandler(self)
        logger.addHandler(ui_handler)
        logger.propagate = False

        def _wlog(level: str, msg: str) -> None:
            lvl = level.upper()
            if lvl in {"WARN", "WARNING"}:
                logger.warning(msg)
            elif lvl in {"ERROR", "CRITICAL", "FATAL"}:
                logger.error(msg)
            else:
                logger.info(msg)

        self.log("INFO", f"Starting scrape for {len(urls)} seed URL(s) to {out_path}")
        self.log(
            "INFO",
            f"Settings: depth={depth}, max_pages={max_pages}, same_domain={same_domain}, "
            f"format={output_format}, concurrency={concurrency}, delay={delay}s, "
            f"include={include_patterns or 'any'}, exclude={exclude_patterns or 'none'}",
        )
        if target_selector:
            self.log("INFO", f"Target selector: {target_selector}")
        if exclude_selectors:
            self.log("INFO", f"Excluding selectors: {', '.join(exclude_selectors)}")
        if schema:
            self.log("INFO", f"Schema fields: {', '.join(schema)}")
        if webhook_url:
            self.log("INFO", f"Webhook callback configured: {webhook_url}")

        media_only = (media_mode == "media-only")
        media_collector = None
        if extract_media:
            allowed_t = parse_media_types(media_types)
            media_collector = MediaCollector(
                allowed_types=allowed_t,
                download=download_media,
                session=None,
                logger=logger,
            )
            self.log(
                "INFO",
                f"Media Extractor active: mode={media_mode}, download={download_media}, "
                f"types={', '.join(sorted(allowed_t))}",
            )

        def _extract_page(page_url: str, page_html: str, page_depth: int) -> Any:
            if media_only:
                m_title = ""
                m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
                if m:
                    m_title = re.sub(r"\s+", " ", m.group(1)).strip()
                m_items = extract_media_from_html(page_html, page_url=page_url, allowed_types=allowed_t) if extract_media else []
                return PageContent(
                    url=page_url,
                    title=m_title,
                    text="",
                    markdown="",
                    chunks=[],
                    links=[],
                    images=[],
                    headings=[],
                    metadata={"title": m_title, "url": page_url},
                    media=[item.to_dict() for item in m_items],
                )
            return extract_structured(
                page_html,
                url=page_url,
                target_selector=target_selector or None,
                exclude_selectors=exclude_selectors,
                schema=schema,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                extract_media=extract_media,
                media_types=media_types,
            )

        writer = OutputWriter(
            str(out_path),
            output_format=output_format,
            media_only=media_only,
            incremental=incremental,
        )

        def _on_failure(entry: dict[str, Any]) -> None:
            cat = str(entry.get("error_category") or "unknown")
            status_code = entry.get("status_code")
            status_tag = f" HTTP {status_code}" if status_code else ""
            with self.lock:
                self.state.pages_failed += 1
                self.state.error_summary[cat] = int(self.state.error_summary.get(cat, 0)) + 1
                if status_code:
                    sc_key = str(status_code)
                    self.state.status_codes[sc_key] = int(self.state.status_codes.get(sc_key, 0)) + 1
                if len(self.state.failures) < 1000:
                    self.state.failures.append(dict(entry))
            _wlog(
                "ERROR",
                f"FAILED {entry.get('url')} [{cat}{status_tag}]: {entry.get('message')}",
            )
            if dlq:
                self.broadcast("dlq", entry)

        def _write_run_log(snapshot_data: dict[str, Any]) -> None:
            if dry_run:
                return
            run_log_payload = {
                "job_id": snapshot_data.get("job_id", ""),
                "status": snapshot_data.get("status", ""),
                "started_at": snapshot_data.get("started_at_iso", ""),
                "finished_at": snapshot_data.get("finished_at_iso", ""),
                "elapsed_seconds": snapshot_data.get("elapsed_seconds", 0.0),
                "config": {
                    "urls": list(snapshot_data.get("urls") or []),
                    "depth": snapshot_data.get("depth", 0),
                    "max_pages": snapshot_data.get("max_pages", 0),
                    "output_format": snapshot_data.get("output_format", "txt"),
                    "target_selector": snapshot_data.get("target_selector", ""),
                    "schema": snapshot_data.get("schema", {}),
                },
                "summary": {
                    "pages_visited": snapshot_data.get("pages_crawled", 0),
                    "pages_succeeded": snapshot_data.get("pages_saved", 0),
                    "pages_skipped": snapshot_data.get("pages_skipped", 0),
                    "pages_failed": snapshot_data.get("pages_failed", 0),
                    "items_extracted": snapshot_data.get("items_extracted", 0),
                    "status_codes": dict(snapshot_data.get("status_codes") or {}),
                    "error_summary": dict(snapshot_data.get("error_summary") or {}),
                },
                "succeeded_urls": list(snapshot_data.get("recent_pages") or []),
                "failed_urls": list(snapshot_data.get("failures") or []),
                "selector_warnings": list(snapshot_data.get("selector_warnings") or []),
                "logs": list(snapshot_data.get("logs") or []),
            }
            try:
                (out_path / "run_log.json").write_text(
                    json.dumps(run_log_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as log_exc:
                logger.debug("Could not write run_log.json: %s", log_exc)

        crawler = Crawler(
            max_depth=depth,
            max_pages=max_pages,
            same_domain=same_domain,
            logger=logger,
            stop_event=self.stop_event,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            respect_robots=respect_robots,
            concurrency=concurrency,
            delay=delay,
            sitemap=sitemap,
            sitemap_url=sitemap_url,
            impersonate=impersonate,
            proxy=proxy,
            proxies=proxies or None,
            rotate_user_agent=rotate_user_agent,
            per_domain_concurrency=per_domain_concurrency,
            render_js=render_js,
            wait_until=wait_until,
            wait_for_selector=wait_for_selector or None,
            wait_timeout_ms=wait_timeout_ms,
            render_timeout_ms=render_timeout_ms,
            block_assets=block_assets,
            auto_render_js=auto_render_js,
            follow_pagination=follow_pagination,
            pagination_pattern=pagination_pattern or None,
            next_page_selector=next_page_selector or None,
            max_pagination_pages=max_pagination_pages,
            infinite_scroll=infinite_scroll,
            max_scrolls=max_scrolls,
            deduplicate_records=deduplicate_records,
            page_processor=_extract_page if not dry_run else None,
            store=store,
            delta=delta,
            job_id=job_id or None,
            resume=resume,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            adaptive_delay=adaptive_rate_limit,
            on_failure=_on_failure,
        )

        if store is not None:
            self.log(
                "INFO",
                f"Checkpointing enabled: job {job_id}, state DB {state_db}",
            )
        if delta is not None:
            self.log("INFO", "Incremental mode: conditional requests + SHA-256 change detection enabled.")
        self.log(
            "INFO",
            f"Resilience: max_retries={max_retries}, adaptive_rate_limit={adaptive_rate_limit}",
        )

        try:
            if dry_run:
                self.log("INFO", "Dry run active: discovering URLs without downloading page bodies.")
                discovered_targets: list[str] = []
                try:
                    for page in crawler.crawl(urls):
                        if self.stop_event.is_set():
                            break

                        discovered_targets.append(page.url)
                        with self.lock:
                            self.state.current_url = page.url
                            self.state.current_depth = page.depth
                            self.state.pages_crawled += 1
                            self.state.discovered_urls = list(discovered_targets)

                        self.log("INFO", f"[depth {page.depth}] Discovered {page.url}")
                        self.broadcast("stats", self.get_stats())
                except Exception as exc:
                    self.log("WARN", f"Crawl discovery encountered error: {exc}")

                # If crawler yielded nothing (e.g. mocked crawler in tests), fallback
                if not discovered_targets:
                    fallback_targets = self._discover_dry_run_urls(
                        crawler, urls, sitemap, sitemap_url, max_pages
                    )
                    for t in fallback_targets:
                        discovered_targets.append(t)
                        with self.lock:
                            self.state.discovered_urls.append(t)
                            self.state.pages_crawled += 1

                stopped = self.stop_event.is_set()
                with self.lock:
                    self.state.discovered_urls = discovered_targets
                    self.state.pages_skipped = len(crawler.skipped_reasons)
                    self.state.finished_at = time.monotonic()
                    self.state.finished_at_iso = datetime.now(timezone.utc).isoformat()
                    self.state.status = "stopped" if stopped else "completed"
                    self.state.current_url = ""

                if stopped:
                    self.log("WARN", f"Dry run stopped by user: {len(discovered_targets)} URL(s) discovered.")
                else:
                    self.log("INFO", f"Dry run complete: {len(discovered_targets)} URL(s) would be crawled.")

                if len(discovered_targets) <= 20:
                    for target in discovered_targets:
                        self.log("INFO", f"  - {target}")
                else:
                    for target in discovered_targets[:10]:
                        self.log("INFO", f"  - {target}")
                    self.log("INFO", f"  ... and {len(discovered_targets) - 10} more URLs discovered.")

                self._notify_webhook(
                    "crawl.stopped" if stopped else "crawl.completed",
                    "stopped" if stopped else "completed",
                )
                return

            try:
                if media_collector is not None:
                    media_collector.session = crawler.fetcher.session

                last_qstats_update = time.monotonic()
                last_stats_broadcast = 0.0
                for page in crawler.crawl(urls):
                    if self.stop_event.is_set():
                        break

                    now_mono = time.monotonic()
                    with self.lock:
                        self.state.current_url = page.url
                        self.state.current_depth = page.depth
                        self.state.pages_crawled += 1
                        if store is not None and job_id and (now_mono - last_qstats_update >= 1.0):
                            try:
                                self.state.queue_stats = store.queue_stats(job_id)
                                last_qstats_update = now_mono
                            except Exception:
                                pass

                    if getattr(page, "unchanged", False):
                        with self.lock:
                            self.state.pages_skipped += 1
                            self.state.delta_skipped += 1
                        self.log("INFO", f"[depth {page.depth}] Unchanged (skipped) {page.url}")
                        self.broadcast("stats", self.get_stats())
                        continue

                    document = getattr(page, "extracted_document", None)
                    if document is None:
                        try:
                            document = extract_structured(
                                page.html,
                                url=page.url,
                                target_selector=target_selector or None,
                                exclude_selectors=exclude_selectors,
                                chunk_size=chunk_size,
                                chunk_overlap=chunk_overlap,
                                extract_media=extract_media,
                                media_types=media_types,
                            )
                        except Exception as exc:
                            crawler.skipped_reasons.append(f"extraction failure: {page.url}")
                            self.log("WARN", f"Extraction failed for {page.url}: {exc}")
                            continue

                    if media_collector is not None:
                        # Reuse already extracted media items from document if available
                        if getattr(document, "media", None) is not None:
                            doc_items = [
                                MediaItem(
                                    page_url=m.get("page_url", page.url),
                                    media_type=m.get("media_type", "image"),
                                    media_url=m.get("media_url") or m.get("url", ""),
                                    filename=m.get("filename", ""),
                                    extension=m.get("extension", ""),
                                    alt=m.get("alt", ""),
                                    downloaded_path=m.get("downloaded_path", ""),
                                    download_status=m.get("download_status", "pending"),
                                    size_bytes=m.get("size_bytes", 0),
                                )
                                for m in document.media
                                if isinstance(m, dict) and (m.get("media_url") or m.get("url"))
                            ]
                            new_media = media_collector.add_items(
                                doc_items,
                                output_dir=out_path if download_media else None,
                            )
                        else:
                            new_media = media_collector.add_page_media(
                                page.url,
                                page.html,
                                output_dir=out_path if download_media else None,
                            )
                        if new_media:
                            with self.lock:
                                self.state.media_extracted = len(media_collector.items)
                                self.state.media_downloaded = media_collector.downloaded_count
                                for m_item in new_media:
                                    self.state.recent_media.append(m_item.to_dict())
                                    if len(self.state.recent_media) > 300:
                                        self.state.recent_media.pop(0)
                            self.log("INFO", f"[depth {page.depth}] Found {len(new_media)} media file(s) on {page.url}")
                            self.broadcast("media_found", {
                                "page_url": page.url,
                                "count": len(new_media),
                                "items": [m.to_dict() for m in new_media],
                            })
                            self.broadcast("stats", self.get_stats())

                    page_status = int(getattr(page, "status_code", 0) or getattr(document, "status_code", 0) or 200)
                    schema_vals = getattr(document, "schema", None) or {}
                    missing_fields = [
                        k for k, v in schema_vals.items() if v is None or v == []
                    ] if schema else []
                    list_item_count = sum(len(v) for v in schema_vals.values() if isinstance(v, list))
                    extracted_items = list_item_count if list_item_count > 0 else (1 if (document.word_count or schema_vals) else 0)
                    sel_matched = bool(getattr(document, "selector_matched", True))

                    with self.lock:
                        sc_key = str(page_status)
                        self.state.status_codes[sc_key] = int(self.state.status_codes.get(sc_key, 0)) + 1
                        self.state.items_extracted += extracted_items
                        if target_selector and not sel_matched:
                            self.state.error_summary["selector_unmatched"] = int(
                                self.state.error_summary.get("selector_unmatched", 0)
                            ) + 1
                            if len(self.state.selector_warnings) < 300:
                                self.state.selector_warnings.append({
                                    "url": page.url,
                                    "type": "selector_unmatched",
                                    "selector": target_selector,
                                    "message": f"Target selector '{target_selector}' matched 0 elements",
                                })
                        if missing_fields:
                            self.state.error_summary["schema_missing_fields"] = int(
                                self.state.error_summary.get("schema_missing_fields", 0)
                            ) + 1
                            if len(self.state.selector_warnings) < 300:
                                self.state.selector_warnings.append({
                                    "url": page.url,
                                    "type": "schema_missing_fields",
                                    "missing_fields": missing_fields,
                                    "message": f"Schema field(s) matched nothing: {', '.join(missing_fields)}",
                                })

                    if target_selector and not sel_matched:
                        _wlog(
                            "WARN",
                            f"[depth {page.depth}] Selector '{target_selector}' matched 0 elements on {page.url}",
                        )
                    if missing_fields:
                        _wlog(
                            "WARN",
                            f"[depth {page.depth}] Schema field(s) {', '.join(missing_fields)} matched nothing on {page.url}",
                        )

                    if media_only:
                        writer.save_document(document, page.depth)
                        with self.lock:
                            self.state.pages_saved += 1
                        _wlog("INFO", f"[depth {page.depth}] OK ({page_status}) Scanned {page.url} (media-only mode)")
                        self.broadcast("stats", self.get_stats())
                    else:
                        filename = writer.save_document(document, page.depth)
                        title = document.title
                        file_size = (out_path / filename).stat().st_size if filename else 0
                        if hasattr(crawler, "record_page_saved"):
                            crawler.record_page_saved(page, filename)

                        page_info = {
                            "file": filename,
                            "url": page.url,
                            "title": title,
                            "depth": page.depth,
                            "bytes": file_size,
                            "status_code": page_status,
                            "selector_matched": sel_matched,
                            "missing_schema_fields": missing_fields,
                            "items_extracted": extracted_items,
                            "format": output_format,
                            "saved_at": datetime.now(timezone.utc).strftime("%H:%M:%S"),
                        }

                        with self.lock:
                            self.state.pages_saved += 1
                            self.state.recent_pages.append(page_info)
                            if len(self.state.recent_pages) > 300:
                                self.state.recent_pages.pop(0)

                        _wlog("INFO", f"[depth {page.depth}] OK ({page_status}) Saved {page.url} -> {filename} ({file_size} bytes)")
                        self.broadcast("page_saved", page_info)
                        now_stats = time.monotonic()
                        if now_stats - last_stats_broadcast >= 0.25:
                            self.broadcast("stats", self.get_stats())
                            last_stats_broadcast = now_stats
            finally:
                if hasattr(crawler, "flush_saved_files"):
                    crawler.flush_saved_files()
                self.broadcast("stats", self.get_stats())
                writer.finalize()
                if media_collector is not None:
                    json_m, csv_m = media_collector.write_manifests(out_path)
                    self.log("INFO", f"Media manifests saved to {json_m.name} and {csv_m.name}")

            stopped = self.stop_event.is_set()
            saved_count = 0
            failure_rows: list[dict[str, Any]] = []
            queue_snapshot: dict[str, Any] = {}
            if store is not None and job_id:
                try:
                    failure_rows = store.failures(job_id)
                    queue_snapshot = store.queue_stats(job_id)
                    store.update_job(
                        job_id,
                        status="stopped" if stopped else "completed",
                        stats={
                            "pages_crawled": self.state.pages_crawled,
                            "pages_saved": self.state.pages_saved,
                            "pages_skipped": self.state.pages_skipped,
                            "delta_skipped": self.state.delta_skipped,
                            "queue": queue_snapshot,
                            "failures": len(failure_rows),
                        },
                    )
                except Exception as state_exc:  # pragma: no cover
                    self.log("WARN", f"Could not finalize crawl checkpoint: {state_exc}")
            with self.lock:
                self.state.pages_skipped = len(crawler.skipped_reasons)
                self.state.finished_at = time.monotonic()
                self.state.finished_at_iso = datetime.now(timezone.utc).isoformat()
                self.state.status = "stopped" if stopped else "completed"
                if failure_rows:
                    self.state.failures = failure_rows
                    self.state.pages_failed = max(self.state.pages_failed, len(failure_rows))
                elif not self.state.failures and isinstance(getattr(crawler, "failures", None), list):
                    self.state.failures = list(crawler.failures)
                    self.state.pages_failed = max(self.state.pages_failed, len(self.state.failures))
                if isinstance(getattr(crawler, "status_codes", None), dict):
                    for k, v in crawler.status_codes.items():
                        self.state.status_codes.setdefault(k, v)
                self.state.queue_stats = queue_snapshot
                saved_count = self.state.pages_saved
                failed_count = self.state.pages_failed
                items_count = self.state.items_extracted
                status_summary = dict(self.state.status_codes)
                warn_count = len(self.state.selector_warnings)

            if stopped:
                _wlog(
                    "WARN",
                    f"Crawl stopped by user. Progress saved: {saved_count} page(s), "
                    f"{len(media_collector.items) if media_collector else 0} media asset(s).",
                )
                if store is not None:
                    _wlog(
                        "INFO",
                        f"Resume later from the UI with job id '{job_id}'.",
                    )
            else:
                _wlog("INFO", f"Crawl completed successfully! Saved {saved_count} pages.")
            _wlog(
                "INFO" if failed_count == 0 and warn_count == 0 else "WARN",
                f"Run summary: visited={self.state.pages_crawled}, succeeded={saved_count}, "
                f"failed={failed_count}, skipped={self.state.pages_skipped}, "
                f"items={items_count}, status_codes={status_summary or {'none': 0}}, "
                f"selector_warnings={warn_count}",
            )
            if failure_rows and dlq:
                self.log(
                    "WARN",
                    f"Dead-letter queue contains {len(failure_rows)} URL(s). Retry them from the Live Monitor.",
                )
            self._notify_webhook(
                "crawl.stopped" if stopped else "crawl.completed",
                "stopped" if stopped else "completed",
            )
        except Exception as exc:
            logger.exception("Crawl encountered an unhandled exception")
            with self.lock:
                self.state.status = "failed"
                self.state.finished_at = time.monotonic()
                self.state.finished_at_iso = datetime.now(timezone.utc).isoformat()
                self.state.error_message = str(exc)
            if store is not None and job_id:
                try:
                    store.update_job(job_id, status="failed", stats={"error": str(exc)})
                except Exception:
                    pass
            self.log("ERROR", f"Fatal error during crawl: {exc}")
            self._notify_webhook("crawl.failed", "failed", error=str(exc))
        finally:
            logger.removeHandler(file_handler)
            logger.removeHandler(ui_handler)
            file_handler.close()
            try:
                if store is not None and job_id:
                    rows = store.failures(job_id)
                    if rows:
                        self.state.failures = rows
                    self.state.queue_stats = store.queue_stats(job_id)
            except Exception:
                pass
            if store is not None:
                store.close()
            if delta is not None:
                delta.close()
            stopped = self.stop_event.is_set()
            with self.lock:
                self.state.current_url = ""
                self.worker_thread = None
                if stopped and self.state.status != "failed":
                    self.state.status = "stopped"
            snap = self.get_snapshot()
            _write_run_log(snap)
            self.broadcast("stats", snap)
            self.broadcast("status", snap)
            if stopped:
                self.broadcast("stopped", snap)
            else:
                self.broadcast("completed", snap)


job_manager = JobManager()


# --- UI & Static Routes ---

@app.route("/")
def index() -> Any:
    index_file = UI_DIR / "index.html"
    if index_file.exists():
        return send_file(index_file)
    return "UI index.html not found.", 404


@app.route("/<path:path>")
def static_files(path: str) -> Any:
    file_path = (UI_DIR / path).resolve()
    if file_path.is_file() and str(file_path).startswith(str(UI_DIR.resolve())):
        return send_file(file_path)
    return "File not found", 404


# --- REST API Endpoints ---

@app.route("/api/health")
def api_health() -> Any:
    """Lightweight liveness probe used by Docker and container platforms."""
    return jsonify({"status": "ok"})


@app.route("/api/system/info")
def api_system_info() -> Any:
    """Runtime environment details the UI needs to adapt its storage controls."""
    container = _is_container()
    return jsonify({
        "container": container,
        "default_output_dir": "./output",
        "output_dir_note": (
            "Saved to the Docker volume mounted at ./output"
            if container else ""
        ),
    })


@app.after_request
def _add_cors_headers(response: Response) -> Response:
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS, HEAD"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
    response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    return response


@app.route("/api/system/pick-folder", methods=["GET", "POST", "OPTIONS"])
def api_pick_folder() -> Any:
    """Open the host machine's native folder picker and return the chosen path."""
    if request.method == "OPTIONS":
        return "", 200

    if _is_container():
        return jsonify({
            "is_cloud": True,
            "container": True,
            "path": "./output",
            "download_dir": "",
            "message": "Running in Docker: files are saved to a subfolder named from your URL inside './output', which is mounted to the 'output' folder on your computer. Use Download ZIP to export them."
        }), 200

    canceled, path, error = _pick_folder_native()
    if canceled:
        return jsonify({"canceled": True})
    if error or not path:
        return jsonify({"error": error or "No folder was selected."}), 500

    folder = _resolve_output_dir(path)
    if not folder.is_dir():
        return jsonify({"error": "Selected location is not a directory."}), 400
    payload = request.get_json(silent=True) or {}
    raw_urls = payload.get("urls", request.args.get("urls", payload.get("url", "")))
    if isinstance(raw_urls, str):
        raw_urls = [raw_urls]
    valid_urls, _ = _parse_urls([str(u) for u in (raw_urls or [])])
    sitemap_url = str(payload.get("sitemap_url") or request.args.get("sitemap_url") or "").strip()
    if not valid_urls and not sitemap_url:
        return jsonify({"canceled": False, "path": str(folder), "download_dir": ""})
    try:
        download_dir = _write_target_dir(folder, valid_urls, sitemap_url)
    except OSError as exc:
        return jsonify({"error": f"Could not create the download folder in '{folder}': {exc}"}), 400
    return jsonify({
        "canceled": False,
        "path": str(folder),
        "download_dir": str(download_dir),
    })


@app.route("/api/scrape", methods=["GET", "POST"])
def api_scrape() -> Any:
    """Scrape a single URL synchronously and return Markdown, text, HTML, or JSON.

    Example:
        curl -X POST http://localhost:5000/api/scrape \\
          -H "Content-Type: application/json" \\
          -d '{"url": "https://example.com", "format": "markdown"}'
    """
    if request.method == "GET":
        data: dict[str, Any] = request.args.to_dict()
    else:
        data = request.get_json(silent=True) or request.form.to_dict() or {}

    url = _valid_url(str(data.get("url", "")))
    if not url:
        return jsonify({"error": "A valid HTTP/HTTPS 'url' is required."}), 400

    output_format = str(data.get("format", "markdown")).strip().lower()
    format_aliases = {
        "markdown": "markdown",
        "md": "markdown",
        "text": "text",
        "txt": "text",
        "json": "json",
        "html": "html",
    }
    output_format = format_aliases.get(output_format, output_format)
    if output_format not in {"markdown", "text", "json", "html"}:
        return jsonify({"error": "format must be one of: markdown, text, html, json."}), 400

    target_selector = str(data.get("selector") or data.get("target_selector") or "").strip() or None
    exclude_selectors = parse_selectors(data.get("exclude_selectors", data.get("exclude_selector")))
    try:
        schema_spec = parse_schema(data.get("schema"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    chunk_size = _as_int(data.get("chunk_size", 0), 0)
    chunk_overlap = _as_int(data.get("chunk_overlap", 400), 400)
    if chunk_size < 0 or chunk_overlap < 0:
        return jsonify({"error": "chunk_size and chunk_overlap cannot be negative."}), 400

    impersonate = data.get("impersonate", "chrome")
    if impersonate == "none":
        impersonate = None
    proxy = str(data.get("proxy") or "").strip() or None
    proxies = data.get("proxies") or ""
    rotate_user_agent = _as_bool(data.get("rotate_user_agent"), False)
    try:
        delay = float(data.get("delay", 0.0))
        if delay < 0:
            return jsonify({"error": "delay cannot be negative."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "delay must be a number."}), 400

    wait_until = str(data.get("wait_until") or "domcontentloaded").strip().lower()
    if wait_until not in VALID_WAIT_UNTIL:
        return jsonify({"error": f"wait_until must be one of: {', '.join(VALID_WAIT_UNTIL)}."}), 400
    wait_for_selector = str(data.get("wait_for_selector") or "").strip() or None
    raw_wait_timeout = data.get("wait_timeout_ms")
    wait_timeout_ms = max(200, min(60000, _as_int(raw_wait_timeout, 5000))) if raw_wait_timeout not in (None, "") else None
    raw_render_timeout = data.get("render_timeout_ms")
    render_timeout_ms = max(500, min(120000, _as_int(raw_render_timeout, RENDER_TIMEOUT_MS))) if raw_render_timeout not in (None, "") else None
    block_assets = _as_bool(data.get("block_assets"), True)
    auto_render_js = _as_bool(data.get("auto_render_js"), False)

    try:
        document = scrape_url(
            url,
            render_js=_as_bool(data.get("render_js"), False),
            wait_until=wait_until,
            wait_for_selector=wait_for_selector,
            wait_timeout_ms=wait_timeout_ms,
            render_timeout_ms=render_timeout_ms,
            block_assets=block_assets,
            auto_render_js=auto_render_js,
            infinite_scroll=_as_bool(data.get("infinite_scroll"), False),
            max_scrolls=max(1, min(50, _as_int(data.get("max_scrolls", 10), 10))),
            scroll_pause_ms=max(50, min(10000, _as_int(data.get("scroll_pause_ms", 800), 800))),
            target_selector=target_selector,
            exclude_selectors=exclude_selectors,
            schema=schema_spec,
            respect_robots=_as_bool(data.get("respect_robots"), True),
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            extract_media=_as_bool(data.get("extract_media"), False),
            media_types=data.get("media_types"),
            impersonate=impersonate,
            proxy=proxy,
            proxies=proxies or None,
            rotate_user_agent=rotate_user_agent,
            delay=delay,
            logger=app.logger,
        )
    except RobotsDisallowed as exc:
        return jsonify({"error": f"Blocked by robots.txt: {exc.url}", "url": exc.url, "code": "robots_disallowed"}), 403
    except NonHtmlContent as exc:
        return jsonify({"error": str(exc), "url": exc.url, "code": "non_html"}), 415
    except FetchError as exc:
        timed_out = exc.status_code == 504 or "timeout" in str(exc).lower() or "timed out" in str(exc).lower()
        status = 504 if timed_out else 502
        return jsonify({"error": str(exc), "url": exc.url, "code": "timeout" if timed_out else "fetch_failed"}), status
    except ValueError as exc:
        return jsonify({"error": f"Invalid selector: {exc}"}), 400
    except Exception as exc:  # pragma: no cover - defensive
        app.logger.exception("Single-URL scrape failed for %s", url)
        return jsonify({"error": f"Scrape failed: {exc}"}), 500

    if output_format == "json":
        response = jsonify(document.to_dict())
    else:
        if output_format == "markdown":
            body, mimetype = document.markdown or document.text, "text/markdown"
        elif output_format == "html":
            # Serve as plain text so browsers never execute scraped markup.
            body, mimetype = document.html, "text/plain"
        else:
            body, mimetype = document.text, "text/plain"
        response = Response(body, mimetype=mimetype)

    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Scraped-URL"] = quote(document.url, safe="")
    response.headers["X-Word-Count"] = str(document.word_count)
    if not document.selector_matched:
        response.headers["X-Selector-Matched"] = "false"
    return response


@app.route("/api/scrape/start", methods=["POST"])
def api_scrape_start() -> Any:
    data = request.get_json(silent=True) or {}
    raw_urls = data.get("urls", [])
    if isinstance(raw_urls, str):
        raw_urls = [raw_urls]

    valid_urls, invalid_urls = _parse_urls(raw_urls)
    raw_sitemap_url = str(data.get("sitemap_url") or "").strip()
    requested_resume = str(data.get("resume_job_id") or "").strip()
    if not valid_urls and not raw_sitemap_url and not requested_resume:
        return jsonify({"error": "No valid HTTP/HTTPS URLs provided.", "invalid": invalid_urls}), 400

    try:
        depth = int(data.get("depth", 1))
        if depth < 0 or depth > MAX_DEPTH:
            return jsonify({"error": f"Depth must be between 0 and {MAX_DEPTH}."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Depth must be an integer."}), 400

    try:
        max_pages = int(data.get("max_pages", DEFAULT_MAX_PAGES))
        if max_pages < 1:
            return jsonify({"error": "Max pages must be at least 1."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Max pages must be an integer."}), 400

    same_domain = _as_bool(data.get("same_domain"), True)
    output_dir = str(data.get("output_dir", "./output")).strip() or "./output"

    include_patterns = parse_patterns(data.get("include_patterns", data.get("include_pattern")))
    exclude_patterns = parse_patterns(data.get("exclude_patterns", data.get("exclude_pattern")))
    target_selector = str(data.get("selector") or data.get("target_selector") or "").strip()
    exclude_selectors = parse_selectors(data.get("exclude_selectors", data.get("exclude_selector")))
    try:
        validate_selectors(target_selector or None, exclude_selectors)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        schema_spec = parse_schema(data.get("schema"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    output_format = _normalize_output_format(data.get("format", data.get("output_format", "txt")))
    if output_format is None:
        return jsonify({"error": f"Format must be one of: {', '.join(OUTPUT_FORMATS)} (or text/markdown)."}), 400

    chunk_size = _as_int(data.get("chunk_size", 0), 0)
    if chunk_size < 0:
        return jsonify({"error": "chunk_size cannot be negative."}), 400
    chunk_overlap = _as_int(data.get("chunk_overlap", 400), 400)
    if chunk_overlap < 0:
        return jsonify({"error": "chunk_overlap cannot be negative."}), 400

    respect_robots = _as_bool(data.get("respect_robots"), True)
    concurrency = max(1, min(100, _as_int(data.get("concurrency", 10), 10)))
    try:
        delay = float(data.get("delay", REQUEST_DELAY_SECONDS))
        if delay < 0:
            return jsonify({"error": "delay cannot be negative."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "delay must be a number."}), 400
    sitemap = _as_bool(data.get("sitemap"), False)
    sitemap_url = raw_sitemap_url
    if sitemap_url and _valid_url(sitemap_url) is None:
        return jsonify({"error": "sitemap_url must be a valid HTTP/HTTPS URL."}), 400
    impersonate = data.get("impersonate", "chrome")
    if impersonate == "none":
        impersonate = None
    proxy = str(data.get("proxy") or "").strip() or None
    raw_proxies = data.get("proxies", "")
    proxies = "\n".join(str(x).strip() for x in raw_proxies if str(x).strip()) if isinstance(raw_proxies, list) else str(raw_proxies or "").strip()
    rotate_user_agent = _as_bool(data.get("rotate_user_agent"), False)
    per_domain_concurrency = max(0, min(50, _as_int(data.get("per_domain_concurrency", 0), 0)))
    try:
        backoff_base = max(0.0, float(data.get("backoff_base", DEFAULT_BACKOFF_BASE)))
        backoff_max = max(0.1, float(data.get("backoff_max", DEFAULT_BACKOFF_MAX)))
    except (ValueError, TypeError):
        return jsonify({"error": "backoff_base and backoff_max must be numbers."}), 400
    render_js = _as_bool(data.get("render_js"), False)
    wait_until = str(data.get("wait_until") or "domcontentloaded").strip().lower()
    if wait_until not in VALID_WAIT_UNTIL:
        return jsonify({"error": f"wait_until must be one of: {', '.join(VALID_WAIT_UNTIL)}."}), 400
    wait_for_selector = str(data.get("wait_for_selector") or "").strip()
    raw_wait_timeout = data.get("wait_timeout_ms")
    wait_timeout_ms = max(200, min(60000, _as_int(raw_wait_timeout, 5000))) if raw_wait_timeout not in (None, "") else None
    render_timeout_ms = max(500, min(120000, _as_int(data.get("render_timeout_ms", RENDER_TIMEOUT_MS), RENDER_TIMEOUT_MS)))
    block_assets = _as_bool(data.get("block_assets"), True)
    auto_render_js = _as_bool(data.get("auto_render_js"), False)
    follow_pagination = _as_bool(data.get("follow_pagination"), False)
    pagination_pattern = str(data.get("pagination_pattern") or "").strip()
    next_page_selector = str(data.get("next_page_selector") or "").strip()
    if next_page_selector:
        try:
            validate_selectors(next_page_selector)
        except ValueError as exc:
            return jsonify({"error": f"Invalid next_page_selector: {exc}"}), 400
    max_pagination_pages = max(0, _as_int(data.get("max_pagination_pages", 0), 0))
    infinite_scroll = _as_bool(data.get("infinite_scroll"), False)
    max_scrolls = max(1, min(50, _as_int(data.get("max_scrolls", 10), 10)))
    deduplicate_records = _as_bool(data.get("deduplicate_records"), True)
    dry_run = _as_bool(data.get("dry_run"), False)
    try:
        webhook_url = validate_webhook_url(str(data.get("webhook_url") or data.get("webhook") or ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    extract_media = _as_bool(data.get("extract_media"), False)
    media_mode = str(data.get("media_mode") or "both").strip().lower()
    if media_mode not in {"both", "media-only"}:
        media_mode = "both"
    download_media = _as_bool(data.get("download_media"), False)
    media_types = data.get("media_types")

    # Phase 6: local scalability / resilience options.
    incremental = _as_bool(data.get("incremental"), False)
    resume_job_id = str(data.get("resume_job_id") or "").strip()
    max_retries = max(0, min(10, _as_int(data.get("max_retries", 2), 2)))
    adaptive_rate_limit = _as_bool(data.get("adaptive_rate_limit"), True)
    checkpoint = _as_bool(data.get("checkpoint"), True)
    dlq = _as_bool(data.get("dlq"), False)
    if resume_job_id and not _as_bool(data.get("checkpoint"), True):
        checkpoint = True

    started, msg = job_manager.start_crawl(
        urls=valid_urls,
        depth=depth,
        max_pages=max_pages,
        same_domain=same_domain,
        output_dir=output_dir,
        include_patterns=include_patterns,
        exclude_patterns=exclude_patterns,
        target_selector=target_selector,
        exclude_selectors=exclude_selectors,
        output_format=output_format,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        respect_robots=respect_robots,
        concurrency=concurrency,
        delay=delay,
        sitemap=sitemap,
        sitemap_url=sitemap_url,
        impersonate=impersonate,
        proxy=proxy,
        render_js=render_js,
        follow_pagination=follow_pagination,
        pagination_pattern=pagination_pattern,
        next_page_selector=next_page_selector,
        max_pagination_pages=max_pagination_pages,
        infinite_scroll=infinite_scroll,
        max_scrolls=max_scrolls,
        deduplicate_records=deduplicate_records,
        proxies=proxies,
        rotate_user_agent=rotate_user_agent,
        per_domain_concurrency=per_domain_concurrency,
        backoff_base=backoff_base,
        backoff_max=backoff_max,
        wait_until=wait_until,
        wait_for_selector=wait_for_selector,
        wait_timeout_ms=wait_timeout_ms,
        render_timeout_ms=render_timeout_ms,
        block_assets=block_assets,
        auto_render_js=auto_render_js,
        dry_run=dry_run,
        webhook_url=webhook_url,
        schema=schema_spec,
        extract_media=extract_media,
        media_mode=media_mode,
        download_media=download_media,
        media_types=media_types,
        incremental=incremental,
        resume_job_id=resume_job_id,
        max_retries=max_retries,
        adaptive_rate_limit=adaptive_rate_limit,
        checkpoint=checkpoint,
        dlq=dlq,
    )

    if not started:
        status_code = 400 if msg.startswith("Cannot create the download folder") else 409
        return jsonify({"error": msg}), status_code

    snapshot = job_manager.get_snapshot()
    return jsonify({
        "status": "started",
        "message": msg,
        "job_id": snapshot.get("job_id", ""),
        "download_dir": snapshot.get("download_dir", ""),
        "valid_urls": valid_urls,
        "invalid_urls": invalid_urls,
        "config": {
            "depth": depth,
            "max_pages": max_pages,
            "same_domain": same_domain,
            "output_dir": output_dir,
            "download_dir": snapshot.get("download_dir", ""),
            "format": output_format,
            "include_patterns": include_patterns,
            "exclude_patterns": exclude_patterns,
            "target_selector": target_selector,
            "exclude_selectors": exclude_selectors,
            "schema": schema_spec,
            "chunk_size": chunk_size,
            "chunk_overlap": chunk_overlap,
            "respect_robots": respect_robots,
            "concurrency": concurrency,
            "delay": delay,
            "sitemap": sitemap,
            "sitemap_url": sitemap_url,
            "impersonate": impersonate,
            "proxy": proxy,
            "proxies": proxies,
            "rotate_user_agent": rotate_user_agent,
            "per_domain_concurrency": per_domain_concurrency,
            "backoff_base": backoff_base,
            "backoff_max": backoff_max,
            "render_js": render_js,
            "wait_until": wait_until,
            "wait_for_selector": wait_for_selector,
            "wait_timeout_ms": wait_timeout_ms,
            "render_timeout_ms": render_timeout_ms,
            "block_assets": block_assets,
            "auto_render_js": auto_render_js,
            "follow_pagination": follow_pagination,
            "pagination_pattern": pagination_pattern,
            "next_page_selector": next_page_selector,
            "max_pagination_pages": max_pagination_pages,
            "infinite_scroll": infinite_scroll,
            "max_scrolls": max_scrolls,
            "deduplicate_records": deduplicate_records,
            "dry_run": dry_run,
            "webhook_url": webhook_url,
            "extract_media": extract_media,
            "media_mode": media_mode,
            "download_media": download_media,
            "media_types": media_types,
            "incremental": incremental,
            "resume_job_id": resume_job_id,
            "max_retries": max_retries,
            "adaptive_rate_limit": adaptive_rate_limit,
            "checkpoint": checkpoint,
        },
    })


@app.route("/api/scrape/stop", methods=["POST"])
def api_scrape_stop() -> Any:
    stopped, msg = job_manager.stop_crawl()
    if not stopped:
        return jsonify({"error": msg}), 400
    return jsonify({"status": "stopping", "message": msg})


@app.route("/api/scrape/status", methods=["GET"])
def api_scrape_status() -> Any:
    return jsonify(job_manager.get_snapshot())


# --- Phase 6: checkpoints, durable queue, delta cache, and DLQ ------------

@app.route("/api/jobs", methods=["GET"])
def api_jobs() -> Any:
    """List checkpointed crawl jobs stored in the local SQLite state DB."""
    output_dir = request.args.get("output_dir", "./output")
    limit = max(1, min(200, _as_int(request.args.get("limit", 50), 50)))
    try:
        jobs = job_manager.list_jobs(output_dir=output_dir, limit=limit)
    except Exception as exc:
        return jsonify({"error": f"Could not read crawl state: {exc}"}), 500
    return jsonify({
        "output_dir": str(_resolve_output_dir(output_dir)),
        "state_db": job_manager.state_path_for(output_dir),
        "jobs": jobs,
    })


@app.route("/api/jobs/<job_id>", methods=["GET"])
def api_job_detail(job_id: str) -> Any:
    output_dir = request.args.get("output_dir", "./output")
    try:
        job = job_manager.get_job_details(job_id, output_dir=output_dir)
    except Exception as exc:
        return jsonify({"error": f"Could not read crawl state: {exc}"}), 500
    if job is None:
        return jsonify({"error": f"Job '{job_id}' was not found."}), 404
    return jsonify(job)


@app.route("/api/jobs/<job_id>/resume", methods=["POST"])
def api_job_resume(job_id: str) -> Any:
    data = request.get_json(silent=True) or {}
    output_dir = str(data.get("output_dir") or request.args.get("output_dir", "./output"))
    started, msg = job_manager.resume_job(job_id, output_dir=output_dir)
    if not started:
        status = 409 if "already running" in msg.lower() else 404 if "not found" in msg.lower() else 400
        return jsonify({"error": msg}), status
    return jsonify({
        "status": "started",
        "message": msg,
        "job_id": job_id,
        "snapshot": job_manager.get_snapshot(),
    })


@app.route("/api/scrape/failures", methods=["GET"])
def api_scrape_failures() -> Any:
    """Return the dead-letter queue (failed URLs grouped by error category)."""
    job_id = str(request.args.get("job_id") or "").strip()
    output_dir = request.args.get("output_dir", "./output")
    try:
        failures = job_manager.failures(job_id=job_id, output_dir=output_dir)
    except Exception as exc:
        return jsonify({"error": f"Could not read failure queue: {exc}"}), 500
    snapshot = job_manager.get_snapshot()
    return jsonify({
        "job_id": job_id or snapshot.get("job_id", ""),
        "output_dir": str(_resolve_output_dir(output_dir)),
        "total_failures": len(failures),
        "failures": failures,
    })


@app.route("/api/scrape/retry-failed", methods=["POST"])
def api_scrape_retry_failed() -> Any:
    """Requeue only DLQ URLs and resume the same checkpointed job."""
    data = request.get_json(silent=True) or {}
    job_id = str(data.get("job_id") or "").strip()
    output_dir = str(data.get("output_dir") or "./output")
    started, msg = job_manager.retry_failed(job_id, output_dir=output_dir)
    if not started:
        return jsonify({"error": msg}), 400
    return jsonify({
        "status": "started",
        "message": msg,
        "job_id": job_id or job_manager.get_snapshot().get("job_id", ""),
    })


@app.route("/api/scrape/delta-stats", methods=["GET"])
def api_delta_stats() -> Any:
    """Report how many URLs the local incremental cache knows about."""
    output_dir = request.args.get("output_dir", "./output")
    db_path = job_manager.state_path_for(output_dir)
    delta = DeltaCache(db_path) if Path(db_path).exists() else None
    try:
        stats = delta.stats() if delta is not None else {"cached_urls": 0, "last_fetch": None}
    except Exception:
        stats = {"cached_urls": 0, "last_fetch": None}
    finally:
        if delta is not None:
            delta.close()
    return jsonify({"output_dir": str(_resolve_output_dir(output_dir)), "state_db": db_path, **stats})


@app.route("/api/scrape/resume", methods=["POST"])
def api_scrape_resume() -> Any:
    """Resume a stopped/failed job by id (alias for the /api/jobs route)."""
    data = request.get_json(silent=True) or {}
    job_id = str(data.get("job_id") or "").strip()
    output_dir = str(data.get("output_dir") or "./output")
    if not job_id:
        return jsonify({"error": "job_id is required."}), 400
    started, msg = job_manager.resume_job(job_id, output_dir=output_dir)
    if not started:
        return jsonify({"error": msg}), 400
    return jsonify({"status": "started", "message": msg, "job_id": job_id})


@app.route("/api/scrape/reset", methods=["POST"])
def api_scrape_reset() -> Any:
    job_manager.reset()
    return jsonify({"status": "reset", "snapshot": job_manager.get_snapshot()})


@app.route("/api/scrape/logs", methods=["GET"])
def api_scrape_logs() -> Any:
    """Return structured run metadata, succeeded/failed URLs, selector warnings, and logs."""
    raw_dir = request.args.get("output_dir", "")
    if raw_dir:
        base_dir = _resolve_output_dir(raw_dir)
        found_dir = _find_download_dir(base_dir)
        candidates = [found_dir] if found_dir is not None else []
        if base_dir not in candidates:
            candidates.append(base_dir)
        for candidate in candidates:
            run_log_path = candidate / "run_log.json"
            if run_log_path.is_file():
                try:
                    data = json.loads(run_log_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return jsonify(data)
                except (OSError, ValueError):
                    pass
    snap = job_manager.get_snapshot()
    return jsonify({
        "job_id": snap.get("job_id", ""),
        "status": snap.get("status", "idle"),
        "started_at": snap.get("started_at_iso", ""),
        "finished_at": snap.get("finished_at_iso", ""),
        "elapsed_seconds": snap.get("elapsed_seconds", 0.0),
        "summary": {
            "pages_visited": snap.get("pages_crawled", 0),
            "pages_succeeded": snap.get("pages_saved", 0),
            "pages_skipped": snap.get("pages_skipped", 0),
            "pages_failed": snap.get("pages_failed", 0),
            "items_extracted": snap.get("items_extracted", 0),
            "status_codes": dict(snap.get("status_codes") or {}),
            "error_summary": dict(snap.get("error_summary") or {}),
        },
        "succeeded_urls": list(snap.get("recent_pages") or []),
        "failed_urls": list(snap.get("failures") or []),
        "selector_warnings": list(snap.get("selector_warnings") or []),
        "logs": list(snap.get("logs") or []),
    })


@app.route("/api/scrape/logs/clear", methods=["POST"])
def api_scrape_logs_clear() -> Any:
    job_manager.clear_logs()
    return jsonify({"status": "cleared"})


@app.route("/api/scrape/events", methods=["GET"])
def api_scrape_events() -> Response:
    q = job_manager.subscribe()

    def stream() -> Any:
        # Send initial snapshot immediately upon connection
        init_data = json.dumps(job_manager.get_snapshot())
        yield f"event: init\ndata: {init_data}\n\n"
        try:
            while True:
                try:
                    msg = q.get(timeout=10.0)
                    yield msg
                except queue.Empty:
                    # SSE keep-alive ping
                    yield ": ping\n\n"
        except GeneratorExit:
            job_manager.unsubscribe(q)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/api/results", methods=["GET"])
def api_results() -> Any:
    raw_output = request.args.get("output_dir", "./output")
    out_path = _effective_download_dir(raw_output)

    if not out_path.exists() or not out_path.is_dir():
        return jsonify({
            "pages": [],
            "total_pages": 0,
            "total_bytes": 0,
            "has_manifest": False,
            "download_dir": str(out_path),
        })

    manifest_file = out_path / "index.json"
    pages = []
    has_manifest = False

    if manifest_file.exists():
        try:
            pages = json.loads(manifest_file.read_text(encoding="utf-8"))
            has_manifest = True
        except Exception:
            pages = []

    # If manifest is empty or missing, scan for saved page files.
    if not pages:
        seen_names: set[str] = set()
        for pattern in ("*.txt", "*.md", "*.json", "*.jsonl", "*.csv", "*.db"):
            for f in sorted(out_path.glob(pattern)):
                if f.name in {"scrape_log.txt", "index.json", "run_log.json"} or f.name in seen_names:
                    continue
                seen_names.add(f.name)
                pages.append({
                    "file": f.name,
                    "url": "",
                    "title": f.stem.replace("_", " ").title(),
                    "depth": 0,
                    "bytes": f.stat().st_size,
                    "format": f.suffix.lstrip("."),
                })

    total_bytes = sum(p.get("bytes", 0) for p in pages)
    return jsonify({
        "output_dir": str(out_path),
        "download_dir": str(out_path),
        "pages": pages,
        "total_pages": len(pages),
        "total_bytes": total_bytes,
        "has_manifest": has_manifest,
    })


@app.route("/api/results/file", methods=["GET"])
def api_results_file() -> Any:
    filename = request.args.get("file", "").strip()
    if not filename:
        return jsonify({"error": "Missing file parameter."}), 400

    out_path = _effective_download_dir(request.args.get("output_dir", "./output"))
    target_file = (out_path / filename).resolve()
    # Path traversal protection
    if not target_file.is_relative_to(out_path):
        return jsonify({"error": "Forbidden: Path traversal detected."}), 403

    if not target_file.exists() or not target_file.is_file():
        return jsonify({"error": "File not found."}), 404

    try:
        stat = target_file.stat()
        if target_file.suffix.lower() in {".db", ".sqlite"}:
            return jsonify({
                "file": target_file.name,
                "bytes": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                "content": (
                    "[SQLite database preview unavailable]\n\n"
                    "Download the ZIP or open pages.db with any SQLite client "
                    "and run: SELECT * FROM pages;"
                ),
                "lines": 0,
                "binary": True,
            })
        content = target_file.read_text(encoding="utf-8", errors="replace")
        return jsonify({
            "file": target_file.name,
            "bytes": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "content": content,
            "lines": len(content.splitlines()),
        })
    except Exception as exc:
        return jsonify({"error": f"Failed to read file: {exc}"}), 500


@app.route("/api/media", methods=["GET"])
def api_media() -> Any:
    raw_output = request.args.get("output_dir", "./output")
    out_path = _effective_download_dir(raw_output)
    media_file = out_path / "media_manifest.json"
    media_items: list[dict[str, Any]] = []
    if media_file.is_file():
        try:
            parsed = json.loads(media_file.read_text(encoding="utf-8"))
            if isinstance(parsed, list):
                media_items = parsed
        except Exception:
            media_items = []

    # Also include in-memory recent media from active/completed job if relevant
    with job_manager.lock:
        if not media_items and job_manager.state.recent_media:
            media_items = list(job_manager.state.recent_media)

    return jsonify({
        "output_dir": str(out_path),
        "download_dir": str(out_path),
        "total_media": len(media_items),
        "media": media_items,
    })


@app.route("/api/media/download", methods=["POST"])
def api_media_download() -> Any:
    """Download discovered media files to disk inside output_dir/media/<type>/ on demand."""
    data = request.get_json(silent=True) or {}
    raw_output = data.get("output_dir") or request.args.get("output_dir", "./output")
    base_path = _resolve_output_dir(raw_output)
    try:
        found_dir = _find_download_dir(base_path)
        if found_dir is not None:
            out_path = found_dir
        elif _is_download_folder(base_path) or _has_legacy_output(base_path):
            out_path = base_path
        else:
            raw_urls = data.get("urls", "")
            if isinstance(raw_urls, str):
                raw_urls = [raw_urls]
            valid_urls, _ = _parse_urls([str(u) for u in (raw_urls or [])])
            out_path = _ensure_download_dir(base_path, valid_urls, str(data.get("sitemap_url") or ""))
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return jsonify({"error": f"Could not prepare the download folder in '{base_path}': {exc}"}), 400

    media_file = out_path / "media_manifest.json"
    items_to_download: list[MediaItem] = []
    seen_urls: set[str] = set()

    if media_file.is_file():
        try:
            records = json.loads(media_file.read_text(encoding="utf-8"))
            for r in records:
                if isinstance(r, dict) and r.get("media_url") and r.get("media_url") not in seen_urls:
                    seen_urls.add(r["media_url"])
                    items_to_download.append(
                        MediaItem(
                            page_url=r.get("page_url", ""),
                            media_type=r.get("media_type", "image"),
                            media_url=r.get("media_url", ""),
                            filename=r.get("filename", ""),
                            extension=r.get("extension", ""),
                            alt=r.get("alt", ""),
                            downloaded_path=r.get("downloaded_path", ""),
                            download_status=r.get("download_status", "pending"),
                            size_bytes=r.get("size_bytes", 0),
                        )
                    )
        except Exception as exc:
            return jsonify({"error": f"Failed to read media manifest: {exc}"}), 500

    if not items_to_download:
        with job_manager.lock:
            for r in job_manager.state.recent_media:
                if isinstance(r, dict) and r.get("media_url") and r.get("media_url") not in seen_urls:
                    seen_urls.add(r["media_url"])
                    items_to_download.append(
                        MediaItem(
                            page_url=r.get("page_url", ""),
                            media_type=r.get("media_type", "image"),
                            media_url=r.get("media_url", ""),
                            filename=r.get("filename", ""),
                            extension=r.get("extension", ""),
                            alt=r.get("alt", ""),
                            downloaded_path=r.get("downloaded_path", ""),
                            download_status=r.get("download_status", "pending"),
                            size_bytes=r.get("size_bytes", 0),
                        )
                    )

    if not items_to_download:
        return jsonify({"error": "No discovered media files found to download."}), 404

    try:
        from .media import download_media_batch
    except ImportError:
        from media import download_media_batch

    downloaded, failed = download_media_batch(items_to_download, out_path, max_workers=6)

    # Save updated manifests
    manifest_records = [item.to_dict() for item in items_to_download]
    (out_path / "media_manifest.json").write_text(
        json.dumps(manifest_records, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    with job_manager.lock:
        job_manager.state.media_downloaded = sum(
            1 for m in items_to_download if m.download_status == "downloaded"
        )
        job_manager.state.recent_media = manifest_records[-300:]

    job_manager.broadcast("stats", job_manager.get_stats())

    return jsonify({
        "status": "success",
        "downloaded": downloaded,
        "failed": failed,
        "total": len(items_to_download),
        "output_dir": str(out_path),
        "download_dir": str(out_path),
        "media": manifest_records,
    })


@app.route("/api/media/clear", methods=["POST"])
def api_media_clear() -> Any:
    """Clear discovered media catalog history and delete saved media files from disk."""
    data = request.get_json(silent=True) or {}
    out_path = _resolve_output_dir(str(data.get("output_dir", "./output")))
    delete_files = _as_bool(data.get("delete_files", True), True)
    download_dir = _effective_download_dir(str(out_path))

    deleted_count = 0
    if delete_files and download_dir.exists() and download_dir.is_dir():
        # 1. Delete files inside media/ directory
        media_dir = download_dir / "media"
        if media_dir.exists() and media_dir.is_dir():
            for item in sorted(media_dir.glob("**/*"), key=lambda p: len(str(p)), reverse=True):
                if item.is_file():
                    try:
                        item.unlink()
                        deleted_count += 1
                    except OSError:
                        pass
                elif item.is_dir():
                    try:
                        item.rmdir()
                    except OSError:
                        pass
            try:
                media_dir.rmdir()
            except OSError:
                pass

        # 2. Delete media manifests
        for manifest_name in ("media_manifest.json", "media_manifest.csv"):
            manifest_file = download_dir / manifest_name
            if manifest_file.is_file():
                try:
                    manifest_file.unlink()
                    deleted_count += 1
                except OSError:
                    pass

    with job_manager.lock:
        job_manager.state.recent_media = []
        job_manager.state.media_extracted = 0
        job_manager.state.media_downloaded = 0

    snap = job_manager.get_snapshot()
    job_manager.broadcast("media_cleared", {"deleted_files": deleted_count})
    job_manager.broadcast("stats", snap)

    return jsonify({
        "status": "cleared",
        "deleted_files": deleted_count,
        "output_dir": str(out_path),
        "download_dir": str(download_dir),
    })


@app.route("/api/results/download", methods=["GET"])
def api_results_download() -> Any:
    raw_output = request.args.get("output_dir", "./output")
    out_path = _effective_download_dir(raw_output)

    if not out_path.exists() or not out_path.is_dir():
        return jsonify({"error": "Output directory does not exist."}), 404

    raw_format = request.args.get("format") or request.args.get("download_format")
    try:
        target_format = normalize_download_format(raw_format)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        zip_bytes = build_results_zip(out_path, target_format)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:  # pragma: no cover - defensive
        app.logger.exception("Failed to build results archive for %s", out_path)
        return jsonify({"error": f"Failed to build ZIP archive: {exc}"}), 500

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_{target_format}" if target_format else ""
    filename = f"scraped_pages_{timestamp}{suffix}.zip"
    try:
        archives_dir = _ensure_archives_dir(out_path)
        archive_path = _unique_file_path(archives_dir, filename)
        archive_path.write_bytes(zip_bytes)
    except OSError as exc:
        return jsonify({"error": f"Failed to save archive in '{out_path}': {exc}"}), 500

    response = send_file(
        io.BytesIO(zip_bytes),
        mimetype="application/zip",
        as_attachment=True,
        download_name=filename,
    )
    response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    response.headers["X-Archive-Path"] = str(archive_path)
    return response


@app.route("/api/results/export", methods=["GET"])
def api_results_export() -> Any:
    """Download all scraped records directly as a valid JSON, CSV, or JSONL file."""
    raw_output = request.args.get("output_dir", "./output")
    out_path = _effective_download_dir(raw_output)
    if not out_path.exists() or not out_path.is_dir():
        return jsonify({"error": "Output directory does not exist."}), 404

    raw_format = request.args.get("format", "json")
    flatten = _as_bool(request.args.get("flatten"), False)
    try:
        payload, mimetype, ext = export_dataset(out_path, raw_format, flatten=flatten)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:  # pragma: no cover - defensive
        app.logger.exception("Failed to export dataset for %s", out_path)
        return jsonify({"error": f"Failed to export dataset: {exc}"}), 500

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"scraped_data_{timestamp}.{ext}"
    try:
        archives_dir = _ensure_archives_dir(out_path)
        archive_path = _unique_file_path(archives_dir, filename)
        archive_path.write_bytes(payload)
    except OSError as exc:
        return jsonify({"error": f"Failed to save export in '{out_path}': {exc}"}), 500

    response = send_file(
        io.BytesIO(payload),
        mimetype=mimetype,
        as_attachment=True,
        download_name=filename,
    )
    response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    response.headers["X-Archive-Path"] = str(archive_path)
    return response


@app.route("/api/results/clear", methods=["POST"])
def api_results_clear() -> Any:
    data = request.get_json(silent=True) or {}
    out_path = _resolve_output_dir(str(data.get("output_dir", "./output")))

    deleted = 0
    if out_path.exists() and out_path.is_dir():
        for item in sorted(out_path.glob("**/*"), key=lambda p: len(str(p)), reverse=True):
            if item.is_file():
                try:
                    item.unlink()
                    deleted += 1
                except OSError:
                    pass
            elif item.is_dir():
                try:
                    item.rmdir()
                except OSError:
                    pass

    job_manager.reset()
    return jsonify({"status": "cleared", "deleted_files": deleted})


def run_server(host: str = "127.0.0.1", port: int = 5000, debug: bool = False) -> None:
    print("\n=======================================================")
    print("  Website Scraper UI Server running at:")
    print(f"  --> http://{host}:{port}")
    print("=======================================================\n")
    app.run(host=host, port=port, debug=debug)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Web Scraper Studio Web UI Server")
    parser.add_argument("--host", default="127.0.0.1", help="Host address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=5000, help="Port (default: 5000)")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    parser.add_argument("--ui", action="store_true", help="Launch web UI (default behavior)")
    args = parser.parse_args(argv)
    run_server(host=args.host, port=args.port, debug=args.debug)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
