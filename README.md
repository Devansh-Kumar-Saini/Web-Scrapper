# Website Content Scraper

A free, self-hosted, developer-first web scraper and crawler. It follows links to a configurable depth and saves clean **text, Markdown, JSON, JSONL, CSV, or SQLite** files locally — no accounts, no hosted scraping APIs, and no per-request fees. It includes a responsive web UI dashboard with live telemetry and a REST/SSE API.

Typical uses: feeding documentation into an LLM/RAG pipeline, collecting a dataset, archiving a site, or testing selectors and URL filters against a real page.

![Home Page Image](docs/screenshots/homePage.png)
![Scrapping Image](docs/screenshots/scrapping.png)

## Features

- **Modern Web UI Dashboard**: Single-page app to configure crawls, inspect pages live, browse output, and export files.
- **URL-named output subfolders**: Every crawl saves into its own folder inside the selected location. A single URL such as `www.abc.com` uses `abc-web-scrapper`; multiple URLs use `multi-web-scrapper`.
- **RAG-ready Markdown** with headings, lists, links, tables, images, and code blocks preserved.
- **Structured JSON / JSONL** with title, description, author, publish date, canonical URL, links, images, headings, optional schema fields, and optional chunks.
- **CSV and SQLite output** (`pages.csv`, `pages.db`) for spreadsheets, pandas, and SQL analysis.
- **Instant single-page scrape API** (`GET`/`POST /api/scrape`) for `curl` and application code.
- **URL filtering** with shell globs or regular expressions (`include` / `exclude`).
- **Targeted extraction** using CSS or XPath selectors, plus selectors to strip ads, sidebars, and cookie banners.
- **Custom schema extraction** via a JSON selector map (for example product title, price, images) saved with every page.
- **Pagination and infinite scroll** support, including next-page links, numeric pages, and URL patterns.
- **Polite crawling**: per-domain pacing, concurrency limits, `robots.txt` enforcement, sitemap discovery, TLS impersonation, proxy pools, and User-Agent rotation.
- **Scale and resilience (local)**:
  - **Incremental / delta crawling**: SHA-256 content hashing, `ETag`/`Last-Modified` conditional requests, and sitemap `lastmod` skipping.
  - **Durable checkpointing and resume**: crawl queue, visited URLs, and progress persist in SQLite at `<selected-folder>/.scraper/crawl_state.db`.
  - **Dead-letter queue (DLQ) and retries**: categorized failures, exponential backoff, per-domain circuit breakers, and one-click retry.
- **Media extractor and downloader**: discovers images, PDFs, documents, presentations, and videos into `media_manifest.json` and `media_manifest.csv`, with optional local downloads under `media/<category>/`.
- **JavaScript rendering** via a lazily loaded, reusable local Playwright browser (optional).
- **Live progress** over Server-Sent Events (SSE), structured run logs, and webhook completion callbacks.

## Quick Start

### 1. Local Python Setup

Requires Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Optional: install the Chromium browser for JavaScript rendering
playwright install chromium
```

Start the Web UI server:

```bash
python main.py
```

Open **`http://localhost:5000`** in your browser.

Server options:

```bash
python main.py --help
python main.py --port 8080 --host 127.0.0.1
python main.py --debug
```

Use `--debug` to run Flask in debug mode. The `--ui` flag is accepted for compatibility; the UI is the default behavior.

You can also install the project as a package:

```bash
pip install -e .
website-scraper --port 5000
```

For tests and linting:

```bash
pip install -r requirements-dev.txt
python -m unittest discover -s tests -p "test_*.py"
```

### 2. Run with Docker

No Python setup is needed. The image includes Python, all dependencies, Gunicorn, and headless Chromium for JavaScript rendering.

```bash
# Build and run
docker build -t website-scraper:latest .
docker run -d --name website-scraper \
  -p 5000:5000 \
  -v "$(pwd)/output:/app/output" \
  website-scraper:latest
```

Or with Docker Compose:

```bash
docker compose up -d --build
```

Open **`http://localhost:5000`**. Use `localhost` or `127.0.0.1`, not `0.0.0.0`. Scraped files appear in `./output` on your machine.

Prebuilt images are published for Intel/AMD and Apple Silicon:

```bash
docker pull devansh-kumar-saini/website-scraper:latest       # Docker Hub
docker pull ghcr.io/devansh-kumar-saini/web-scrapper:latest  # GitHub Container Registry
```

See [docs/DOCKER.md](docs/DOCKER.md) for build, publishing, and troubleshooting details.

---

## Output Folder Layout

When you pick a save location, the app creates one subfolder for the crawl:

| URLs in the job | Subfolder name |
|---|---|
| One URL, for example `https://www.abc.com` | `abc-web-scrapper` |
| Two or more URLs | `multi-web-scrapper` |
| No URL available yet | `multi-web-scrapper` |

The name uses the first host label, lowercase, with non-alphanumeric characters replaced by `-`. The app reuses an existing folder with the same name and does not nest another `-web-scrapper` folder inside it. Invalid paths and permission errors return a clear error message.

Typical layout after a crawl:

```text
<selected folder>/
├── .scraper/
│   └── crawl_state.db          # checkpoints, queue, DLQ, delta cache
└── abc-web-scrapper/
    ├── index.json              # saved pages manifest
    ├── run_log.json            # structured run summary
    ├── scrape_log.txt          # crawler events and skipped URLs
    ├── pages.csv / pages.db    # optional formats
    ├── <page>.md|txt|json      # saved pages
    ├── media/
    │   ├── image/
    │   └── document/
    ├── media_manifest.json
    ├── media_manifest.csv
    └── archives/               # ZIP and dataset exports created from the UI/API
```

- Pages, media, manifests, and archives are written inside the URL-named subfolder.
- `run_log.json` and `scrape_log.txt` are written inside the same subfolder so the selected folder stays clean.
- `archives/` stores downloaded ZIP/export copies with unique names so old archives are not overwritten.
- Projects created by older versions, with files directly in the selected folder, keep working. The API reads the old root layout when no `-web-scrapper` folder exists.
- A dry run (`dry_run: true`) does not create the download folder.

### Configuration

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `5000` | Port used by the Docker command and health check |
| `SCRAPER_CONTAINER` | unset | Set to `1` in Docker so the UI hides the native folder picker and uses `./output` |
| `PLAYWRIGHT_BROWSERS_PATH` | set to `/ms-playwright` in the image | Location of the Playwright browser cache |

Crawl state is stored in `<selected-folder>/.scraper/crawl_state.db`. No external database or cloud service is required.

---

## Web UI Dashboard

1. **Crawl Setup**:
   - Seed URLs input with quick test samples.
   - Save location picker; the resolved download folder is shown before the crawl starts.
   - Crawl limits: depth (0 to 5), max pages, concurrency workers, request delay, and domain boundaries.
   - Sitemap detection or a custom sitemap URL.
   - Resilience controls: incremental delta crawling, SQLite checkpoint queue, adaptive rate limiting, retries, and DLQ.
   - Impersonation and proxy pool settings, plus User-Agent rotation.
2. **Extraction Settings**:
   - Output formats: Text, Markdown, JSON, JSONL, CSV, SQLite.
   - Target and exclusion selectors (CSS or XPath).
   - Structured schema mapping with cleaners and repeaters.
   - RAG chunk size and overlap.
3. **URL Filters**:
   - Include/exclude patterns with globs and `re:` regex syntax.
   - Live URL pattern tester.
4. **Media Extractor**:
   - Catalog and download images, PDFs, documents, presentations, and videos.
   - Modes: scraped pages + media, or media-only.
5. **Live Monitor & Logs**:
   - SSE live progress, searchable log stream, status codes, error summary, and selector warnings.
   - DLQ panel to retry failed URLs.
6. **Results & Output Catalog**:
   - Preview Markdown, text, and JSON files.
   - Browse media gallery and manifests.
   - Download ZIP with on-the-fly format conversion (MD, TXT, JSON, JSONL, CSV, SQLite).
   - Export JSON, CSV, or JSONL directly.

---

## Instant Single-Page Scrape API

Start the server and scrape one URL synchronously:

```bash
curl -X POST http://localhost:5000/api/scrape \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "format": "markdown"}'
```

The response is `text/markdown` by default. Set `"format": "json"` for the structured payload, `"text"` for readable text, or `"html"` for extracted container HTML as plain text.

`GET` works too:

```bash
curl "http://localhost:5000/api/scrape?url=https://example.com&format=markdown" | head -40
curl "http://localhost:5000/api/scrape?url=https://example.com&format=json" | jq .title
```

Request parameters:

| Field | Description | Default |
|---|---|---|
| `url` | Page to scrape (required) | — |
| `format` | `markdown`, `text`, `json`, `html` | `markdown` |
| `render_js` | Render with local Playwright Chromium | `false` |
| `selector` / `target_selector` | Extract only inside this CSS or XPath selector | Whole page |
| `exclude_selectors` | String or list of CSS/XPath selectors to strip | None |
| `schema` | Object or JSON string mapping custom fields to selectors | None |
| `chunk_size` / `chunk_overlap` | Include overlapping chunks in JSON output | `0` / `400` |
| `respect_robots` | Enforce `robots.txt` | `true` |

Error responses are JSON with `error` and `code` fields (`robots_disallowed`, `non_html`, `fetch_failed`, `timeout`).

### REST API

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | GET | Web UI dashboard |
| `/api/health` | GET | Liveness probe (`{"status":"ok"}`) |
| `/api/system/info` | GET | Runtime info and container mode |
| `/api/system/pick-folder` | GET/POST | Open native folder picker; accepts optional `urls`/`sitemap_url` to create the named subfolder |
| `/api/scrape` | GET/POST | Instant single-page scrape |
| `/api/scrape/start` | POST | Start a background crawl |
| `/api/scrape/stop` | POST | Stop the active crawl |
| `/api/scrape/status` | GET | Current job snapshot |
| `/api/scrape/events` | GET | SSE progress and log stream |
| `/api/scrape/failures` | GET | Dead-letter queue failed URLs |
| `/api/scrape/retry-failed` | POST | Requeue DLQ URLs and resume the job |
| `/api/scrape/delta-stats` | GET | Delta cache statistics |
| `/api/scrape/resume` | POST | Resume a stopped or failed job by ID |
| `/api/scrape/reset` | POST | Reset in-memory job state |
| `/api/scrape/logs` | GET | Structured run log, failures, selector warnings, and logs |
| `/api/scrape/logs/clear` | POST | Clear in-memory logs |
| `/api/jobs` | GET | List checkpointed jobs in SQLite |
| `/api/jobs/<id>` | GET | Job details from SQLite |
| `/api/jobs/<id>/resume` | POST | Resume a checkpointed job |
| `/api/results` | GET | List saved pages from `index.json` |
| `/api/results/file` | GET | Preview one saved file |
| `/api/results/download` | GET | Download ZIP; `?format=md\|txt\|json\|jsonl\|csv\|sqlite` converts first |
| `/api/results/export` | GET | Export all records as JSON, CSV, or JSONL |
| `/api/results/clear` | POST | Delete files in the selected output folder |
| `/api/media` | GET | Read the media catalog |
| `/api/media/download` | POST | Download discovered media into `media/<category>/` |
| `/api/media/clear` | POST | Clear media catalog and optional saved media files |

`POST /api/scrape/start` accepts:

- `urls`, `sitemap`, `sitemap_url`, `output_dir`
- `depth`, `max_pages`, `same_domain`, `concurrency`, `delay`, `max_pagination_pages`
- `format`, `target_selector`, `exclude_selectors`, `schema`
- `chunk_size`, `chunk_overlap`, `include_patterns`, `exclude_patterns`
- `incremental`, `checkpoint`, `adaptive_rate_limit`, `max_retries`, `dlq`
- `extract_media`, `media_mode`, `download_media`, `media_types`
- `render_js`, `wait_until`, `render_timeout_ms`, `infinite_scroll`, `max_scrolls`
- `impersonate`, `proxy`, `proxies`, `rotate_user_agent`, `per_domain_concurrency`
- `dry_run`, `webhook_url`

---

## Python Library

The core crawler is importable directly in Python:

```python
from Backend import Crawler, scrape_url

# Instant single-page scrape
document = scrape_url(
    "https://docs.example.com/api",
    target_selector="article",
    exclude_selectors=[".advertisement"],
    schema={
        "title": "h1",
        "price": {"selector": ".price", "attr": "content"},
        "images": {"selector": ".gallery img", "attr": "src", "all": True},
    },
)
print(document.markdown)
print(document.schema)
print(document.to_dict())

# Multi-page crawl
import logging

crawler = Crawler(max_depth=2, max_pages=50, same_domain=True, logger=logging.getLogger())
for page in crawler.crawl(["https://example.com"]):
    print(page.depth, page.url, page.title)
```

---

## Output Formats

Every page record includes:

```json
{
  "url": "https://docs.example.com/api",
  "title": "API Documentation",
  "description": "Meta description",
  "author": "Jane Doe",
  "published_time": "2026-01-15T00:00:00Z",
  "canonical_url": "https://docs.example.com/api",
  "markdown": "# API Documentation\n\n...",
  "text": "API Documentation...",
  "html": "<article>...</article>",
  "links": ["https://docs.example.com/auth"],
  "images": [{"src": "https://docs.example.com/logo.png", "alt": "Logo"}],
  "headings": ["API Documentation", "Authentication"],
  "chunks": [],
  "schema": {"title": "API Documentation", "price": null},
  "word_count": 412,
  "status_code": 200,
  "selector_matched": true
}
```

| Format | Files written |
|---|---|
| `txt` | `<page>.txt` with metadata header and readable text |
| `md` | `<page>.md` with YAML front matter and GitHub-Flavored Markdown |
| `json` | `<page>.json` with the full structured record |
| `jsonl` | `pages.jsonl`, one JSON record per line |
| `csv` | `pages.csv`, one row per page (lists and schema stored as JSON) |
| `sqlite` | `pages.db` with a `pages` table |

The download subfolder also contains `index.json`, `run_log.json`, `scrape_log.txt`, and optional media manifests and archives.

---

## Testing

Tests use the Python standard library `unittest` runner and mock all network calls.

```bash
python -m unittest discover -s tests -p "test_*.py"
```

The suite covers extraction, filters, selectors and schema, pagination, JS rendering, sitemaps, retries/rate limits/proxies, media extraction and downloading, checkpoints/delta/DLQ, API endpoints, output folder handling, logs, and exports.

---

## CI/CD and GitHub Actions

The workflow is defined in `.github/workflows/docker-publish.yml` and runs on:

- Every push to `main`
- Every pull request targeting `main`
- Version tags matching `v*`
- Manual runs from the Actions tab (`workflow_dispatch`)

Jobs:

1. **`test-local`**: installs `requirements.txt` on Python 3.10, 3.11, and 3.12, runs the full `unittest` suite with a timeout, checks `python main.py --help`, starts the local server, and verifies `/api/health` and the UI.
2. **`test-docker`**: builds the Docker image, checks `python main.py --help` inside the container, starts the container, verifies `/api/health` and the UI, then tests `docker compose up`.
3. **`build-and-push`**: runs only after both test jobs pass on `main`, a `v*` tag, or a manual run. It builds multi-architecture images (`linux/amd64`, `linux/arm64`) and pushes them to GitHub Container Registry (`ghcr.io/<owner>/<repo>`), using `latest`, branch, and semver tags.

No extra secrets are needed: the workflow uses `GITHUB_TOKEN` for GHCR. Make the package public in GitHub package settings before other users pull it.

---

## Project Structure

```text
.
├── Backend/                # Flask app, crawler, extractor, writer, state, media, exporter
├── UI/                     # Single-page dashboard (HTML, CSS, JS)
├── tests/                  # unittest suite
├── docs/                   # Docker guide, roadmap, screenshots
├── main.py                 # CLI/server entry point
├── requirements.txt        # Runtime dependencies
├── requirements-dev.txt    # Runtime + test/lint/type-check dependencies
├── pyproject.toml          # Packaging metadata, extras, tool config
├── Dockerfile              # Multi-stage-ready image with headless Chromium
├── docker-compose.yml      # Local container setup with ./output volume
└── .github/workflows/      # CI/CD pipeline
```

## License

MIT — see [LICENSE](LICENSE).
