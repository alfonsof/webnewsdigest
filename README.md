# webnewsdigest

Standalone Python CLI utility to fetch news articles from websites **without RSS**, deduplicate items in SQLite, track source health, diagnose broken scrapers or selectors, and generate a structured digest using Gemini.

## Features

- **RSS-less scraping**: Extracts candidate article links from configured section/index URLs using CSS selectors, with an automatic URL/slug heuristic fallback when no selector is set.
- **Content extraction**: Uses `trafilatura` to pull clean article excerpts before summarization (removing menus, ads, and boilerplate).
- **Persistent deduplication**: Tracks seen URLs in SQLite (`seen_articles`) using ISO 8601 dates (`YYYY-MM-DD`) and automatically prunes entries older than 30 days.
- **Source health & diagnostics**: Records consecutive failures in SQLite (`source_health`) and includes a `diagnose` subcommand to classify issues (`selector`, `playwright`, `blocked_or_network`, `check_url`), inspect standalone URLs, and suggest candidate CSS selectors.
- **Structured output & URL guardrail**: Uses `pydantic` schemas with Gemini (`response_schema`) and filters out any URL not present in the scraped candidate list.

## Project Structure

```text
webnewsdigest/
├── webnewsdigest.py    # Main CLI script (digest, diagnose, and reset-db subcommands)
├── sources.json        # Target news sources and CSS selectors configuration
├── webnewsdigest.db    # Local SQLite database (generated at runtime)
├── requirements.txt    # Runtime dependencies
├── README.md           # Project overview, setup, SQLite schema, CLI reference, and test guide
├── LICENSE             # Repository license (standard GitHub spelling)
├── .gitignore          # Ignores .venv, SQLite DBs, digests/, and caches
└── tests/
    ├── __init__.py     # Marks tests as a Python package
    └── test_webnewsdigest.py  # Unit and pipeline tests for webnewsdigest.py
```

## Requirements

- **Python**: 3.10 or higher.
- **Gemini API key**: A valid `GEMINI_API_KEY` environment variable is required to run `digest`.
- **Packages** (in `requirements.txt`): `requests`, `beautifulsoup4`, `trafilatura`, `google-genai`, `pydantic`.

## Setup with a `.venv` Virtual Environment

A Python environment is a self-contained directory that includes a specific version of Python and a set of installed packages. It is recommended using Python virtual environments for each project.

Before running the digest commands, set the `GEMINI_API_KEY` environment variable with your Gemini API key (the shell snippets below set it for the current session only, so you can also persist it in your OS environment variables or a local `.env` file).

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export GEMINI_API_KEY="your_api_key_here"
```

### Windows (PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:GEMINI_API_KEY="your_api_key_here"
```

### Windows (CMD)

```bat
python -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
set GEMINI_API_KEY=your_api_key_here
```

### All

When you are done working, exit the virtual environment with:

```bash
deactivate
```

## Configuration

Edit `sources.json` to add your target websites (standard JSON does not support comments or trailing commas):

```json
[
  {
    "url": "https://example-media-a.com/news",
    "selector": "article h2 a, article h3 a"
  },
  {
    "url": "https://example-media-b.com/tech",
    "selector": null
  }
]
```

**Tip:** To find the right CSS selector, right-click an article headline in your browser, choose **Inspect**, and look at the `<a>` tag and its parent container (e.g., `h2.entry-title a`).

## CLI Reference

```text
python webnewsdigest.py [command] [options]
```

### `digest` (default)

| Parameter | Type / Values | Default | Description |
| --- | --- | --- | --- |
| `--output` | `PATH` | `None` | Optional base file path for exporting the digest (`.md` or `.json` suffixes are stripped to avoid double extensions). |
| `--format` | `md`, `json`, `all` | `md` | Export format when `--output` is set. |

### `diagnose`

| Parameter | Type / Values | Default | Description |
| --- | --- | --- | --- |
| `--threshold` | `INT` | `1` | Minimum consecutive failures required to include a source from `sources.json`. |
| `--all` | flag | `False` | Diagnose all sources in `sources.json` regardless of failure count. |
| `--url` | `STR` | `None` | Diagnose a single URL without reading `sources.json` or touching SQLite. |
| `--selector` | `STR` | `None` | Optional CSS selector to test when using `--url`. |

### `reset-db`

| Parameter | Type / Values | Default | Description |
| --- | --- | --- | --- |
| `--yes` | flag | **Required** | Confirms deletion of all rows in `seen_articles` and `source_health`, then runs `VACUUM`. |

## Usage Examples

```bash
# Generate the digest (both commands are equivalent)
python webnewsdigest.py
python webnewsdigest.py digest

# Export to Markdown, JSON, or both
python webnewsdigest.py digest --format md --output digests/2026-12-25
python webnewsdigest.py digest --format json --output digests/2026-12-25
python webnewsdigest.py digest --format all --output digests/2026-12-25

# Diagnose failing or all configured sources
python webnewsdigest.py diagnose
python webnewsdigest.py diagnose --threshold 3
python webnewsdigest.py diagnose --all

# Diagnose a single URL with or without a CSS selector
python webnewsdigest.py diagnose --url "https://example.com/section"
python webnewsdigest.py diagnose --url "https://example.com/section" --selector "article h2 a"

# Reset local SQLite database
python webnewsdigest.py reset-db --yes
```

## Useful CSS Selectors

- `null` (automatic mode): scans all `<a href="...">` elements and filters them with `is_article_url()` and text length (`>= 25` characters).
- **By tag and hierarchy:** `"article a[href]"`, `"article h2 a"`, `"article h3 a"`, `"main a[href]"`.
- **By class or ID:** `".post-card a.title"`, `"div.news-item h2 a"`, `"#latest-news a[href]"`.
- **By attributes:** `'a[href*="/articulo/"]'`, `'article[data-type="news"] a[href]'`.
- **Combinations:** `"article h2 a, article h3 a"`.

## Diagnostic Categories

- `selector`: Page loads fine, but your CSS selector matched nothing; suggested selectors with match counts are shown when available.
- `playwright`: Very little visible text and many `<script>` tags—likely a JS/SPA site requiring a headless browser.
- `blocked_or_network`: HTTP `401`/`403`/`429`, timeout, or anti-bot/CAPTCHA signals (including HTTP `200` interstitials).
- `check_url`: HTTP `4xx`/`5xx` or no recognizable article links found.

## SQLite Schema

`webnewsdigest.db` is created automatically on first run with two tables:

- `seen_articles (url PRIMARY KEY, seen_date)` — prevents re-processing already evaluated URLs.
- `source_health (url PRIMARY KEY, consecutive_failures, last_error, last_ok, updated_at)` — tracks scraper reliability over time.

## Tests

Install `pytest` in your virtual environment (`pip install pytest`).

Run the unit test suite from the repository root with `python -m pytest -v` (or `pytest -v`), which discovers tests under `tests/` and verifies source loading, SQLite persistence, URL filtering and HTML link extraction, source diagnostics, Gemini fallback handling, digest export, and `run_digest`.

## Notes

- Respect `robots.txt` and keep polite delays between requests to the same domain.
- Never commit your `GEMINI_API_KEY` or local `.db` files to the repository.

## License

This code is released under the MIT License. See LICENSE file.
