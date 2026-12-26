import argparse
import json
import os
import re
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import trafilatura
from bs4 import BeautifulSoup
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

DB_PATH = "webnewsdigest.db"
SOURCES_PATH = Path("sources.json")
MODELS_TO_TRY = ["gemini-3.6-flash", "gemini-3.5-flash-lite"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; WebNewsDigestBot/1.0; +https://example.local)"
}

EXCLUDED_PATHS = (
    "/tag/", "/tags/", "/autor/", "/author/", "/category/",
    "/login", "/register", "/privacy", "/cookies", "/contact", "/subscribe",
)

SPA_JS_INDICATORS = (
    'id="__next"',
    'id="__nuxt"',
    'id="root"',
    'id="app"',
    "enable javascript",
    "requires javascript",
    "loading...",
)

BLOCK_INDICATORS = (
    "cloudflare",
    "cf-browser-verification",
    "captcha",
    "access denied",
    "verify you are human",
    "bot detection",
)

SUGGESTED_SELECTORS = (
    "article h2 a",
    "article h3 a",
    "article a[href]",
    "main a[href]",
    "h2 a[href]",
    "h3 a[href]",
)


class NewsSummary(BaseModel):
    """Structured summary of a single selected news article."""

    title: str = Field(description="Clear, concise headline")
    source: str = Field(description="Domain or source name")
    url: str = Field(description="Exact URL taken from the candidate list")
    summary: str = Field(description="2-3 sentence summary explaining the impact")


class NewsDigest(BaseModel):
    """Collection of summarized news articles produced for a digest run."""

    articles: list[NewsSummary]


def load_sources(sources_path: Path = SOURCES_PATH) -> list[dict]:
    """Load and validate news source definitions from a JSON configuration file.

    Args:
        sources_path: Path to the JSON file containing source entries.

    Returns:
        A normalized list of source dictionaries with ``url`` and ``selector`` keys.

    Raises:
        FileNotFoundError: If the configuration file does not exist.
        ValueError: If the JSON content is not a non-empty list or lacks a URL.
    """
    if not sources_path.exists():
        raise FileNotFoundError(f"Sources config file not found: {sources_path}")

    data = json.loads(sources_path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError(f"Invalid sources file {sources_path}: expected a non-empty JSON list")

    sources: list[dict] = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict) or not entry.get("url"):
            raise ValueError(f"Invalid source entry at index {idx} in {sources_path}: missing 'url'")
        selector = entry.get("selector")
        sources.append({
            "url": str(entry["url"]).strip(),
            "selector": str(selector).strip() if selector else None,
        })
    return sources


# --- SQLite persistence ---

def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    """Open the SQLite database and create required tables if they do not exist.

    Args:
        db_path: Filesystem path to the SQLite database file.

    Returns:
        An active SQLite connection with schema initialized.
    """
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_articles (
            url TEXT PRIMARY KEY,
            seen_date TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_health (
            url TEXT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            last_ok TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def record_source_result(
    conn: sqlite3.Connection,
    url: str,
    ok: bool,
    error: str | None = None,
) -> None:
    """Update health metrics for a source after a fetch attempt.

    Args:
        conn: Active SQLite connection.
        url: Source section URL that was queried.
        ok: Whether at least one usable article was extracted.
        error: Optional error description stored when ``ok`` is False.
    """
    today = date.today().isoformat()  # YYYY-MM-DD
    current = conn.execute(
        "SELECT consecutive_failures, last_ok FROM source_health WHERE url = ?",
        (url,),
    ).fetchone()

    if ok:
        failures = 0
        last_ok = today
        last_error = None
    else:
        failures = (current[0] if current else 0) + 1
        last_ok = current[1] if current else None
        last_error = (error or "0 articles extracted")[:300]

    conn.execute(
        """
        INSERT INTO source_health (url, consecutive_failures, last_error, last_ok, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            consecutive_failures = excluded.consecutive_failures,
            last_error = excluded.last_error,
            last_ok = COALESCE(excluded.last_ok, source_health.last_ok),
            updated_at = excluded.updated_at
        """,
        (url, failures, last_error, last_ok, today),
    )
    conn.commit()


def filter_unseen_urls(conn: sqlite3.Connection, urls: list[str]) -> set[str]:
    """Return the subset of URLs not already recorded in ``seen_articles``.

    Args:
        conn: Active SQLite connection.
        urls: Candidate URLs to check against persisted history.

    Returns:
        A set of URLs that have not been seen yet.
    """
    if not urls:
        return set()
    placeholders = ",".join("?" for _ in urls)
    cur = conn.execute(
        f"SELECT url FROM seen_articles WHERE url IN ({placeholders})",
        urls,
    )
    already_seen = {row[0] for row in cur.fetchall()}
    return {u for u in urls if u not in already_seen}


def mark_as_seen(conn: sqlite3.Connection, urls: list[str]) -> None:
    """Persist candidate URLs as seen with today's ISO date.

    Args:
        conn: Active SQLite connection.
        urls: Article URLs to mark as processed.
    """
    if not urls:
        return
    today_iso = date.today().isoformat()
    conn.executemany(
        "INSERT OR IGNORE INTO seen_articles (url, seen_date) VALUES (?, ?)",
        [(u, today_iso) for u in urls],
    )
    conn.commit()


def prune_old_articles(conn: sqlite3.Connection, days: int = 30) -> None:
    """Delete persisted article URLs older than the retention window.

    Args:
        conn: Active SQLite connection.
        days: Number of days to retain in ``seen_articles``.
    """
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    conn.execute("DELETE FROM seen_articles WHERE seen_date < ?", (cutoff,))
    conn.commit()


# --- Scraping and filtering ---

def is_article_url(url: str, base_domain: str) -> bool:
    """Apply heuristic checks to decide whether a URL likely points to an article.

    Args:
        url: Candidate hyperlink URL.
        base_domain: Expected hostname for the source site.

    Returns:
        True if the URL passes scheme, domain, path, and slug checks; otherwise False.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.netloc.lower() != base_domain.lower():
        return False

    path = parsed.path.lower()
    if not path or path == "/":
        return False
    if any(fragment in path for fragment in EXCLUDED_PATHS):
        return False
    if path.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf", ".zip", ".css", ".js")):
        return False

    # Simple heuristic: deeper paths or hyphenated slugs are usually articles
    segments = [s for s in path.split("/") if s]
    return len(segments) >= 2 or "-" in segments[-1]


def extract_links_from_html(
    html: str,
    page_url: str,
    domain: str,
    selector: str | None,
    max_per_page: int,
) -> list[dict]:
    """Extract deduplicated article candidates from an HTML document.

    Args:
        html: Raw HTML markup of the section page.
        page_url: Source page URL used to resolve relative links.
        domain: Domain label recorded for each extracted item.
        selector: Optional CSS selector used to narrow anchor elements.
        max_per_page: Maximum number of candidates to return for the page.

    Returns:
        List of dictionaries containing ``source``, ``title``, and ``url``.
    """
    soup = BeautifulSoup(html, "html.parser")
    links = soup.select(selector) if selector else soup.find_all("a", href=True)

    found: list[dict] = []
    seen_in_page: set[str] = set()

    for anchor in links:
        raw_href = anchor.get("href")
        if not raw_href:
            continue

        href = urljoin(page_url, raw_href.split("#")[0].strip())
        if href in seen_in_page or not is_article_url(href, domain):
            continue

        link_text = " ".join(anchor.get_text(" ", strip=True).split())
        if len(link_text) < 25:
            continue

        seen_in_page.add(href)
        found.append({
            "source": domain,
            "title": link_text[:180],
            "url": href,
        })
        if len(found) >= max_per_page:
            break

    return found


def fetch_candidates(
    conn: sqlite3.Connection,
    sources: list[dict],
    max_per_page: int = 12,
) -> list[dict]:
    """Fetch all configured sources, record their health, and collect candidates.

    Args:
        conn: Active SQLite connection for recording source health.
        sources: List of source configurations loaded from ``sources.json``.
        max_per_page: Maximum number of article candidates per source page.

    Returns:
        Combined list of candidate article dictionaries across all sources.
    """
    candidates: list[dict] = []

    for source_cfg in sources:
        page_url = source_cfg["url"]
        selector = source_cfg.get("selector")
        domain = urlparse(page_url).netloc
        print(f"Searching {page_url} (selector={selector or 'auto'})", flush=True)

        try:
            resp = requests.get(page_url, headers=HEADERS, timeout=12)
            resp.raise_for_status()
        except requests.RequestException as exc:
            print(f"[WARN] Failed to fetch {page_url}: {exc}", flush=True)
            record_source_result(conn, page_url, ok=False, error=str(exc))
            continue

        extracted = extract_links_from_html(resp.text, page_url, domain, selector, max_per_page)
        if not extracted:
            print(f"[WARN] 0 usable articles found at {page_url} (selector={selector!r})", flush=True)
            record_source_result(conn, page_url, ok=False, error="0 articles matched current selector")
            continue

        record_source_result(conn, page_url, ok=True)
        candidates.extend(extracted)
        time.sleep(1.0)  # Polite delay between sources

    return candidates


# --- Automated diagnostics for broken sources ---

def _suggest_selectors(html: str, page_url: str, domain: str) -> list[str]:
    """Evaluate candidate CSS selectors and return those yielding valid links."""
    suggestions: list[str] = []
    for css in SUGGESTED_SELECTORS:
        found = extract_links_from_html(html, page_url, domain, css, 5)
        if found:
            suggestions.append(f"{css} ({len(found)})")
    return suggestions


def diagnose_source(source_cfg: dict) -> tuple[str, str]:
    """Inspect a single source URL to classify fetch, selector, or JS issues.

    Args:
        source_cfg: Source configuration dictionary containing ``url`` and optional ``selector``.

    Returns:
        A ``(category, detail)`` tuple describing the diagnostic finding.
    """
    page_url = source_cfg["url"]
    selector = source_cfg.get("selector")
    domain = urlparse(page_url).netloc

    try:
        resp = requests.get(page_url, headers=HEADERS, timeout=12)
    except requests.RequestException as exc:
        return "blocked_or_network", f"Network error/timeout: {exc}"

    status = resp.status_code
    html = resp.text or ""
    html_lower = html.lower()

    if status in (401, 403, 429) or any(k in html_lower for k in BLOCK_INDICATORS):
        return "blocked_or_network", f"HTTP {status} or anti-bot/CAPTCHA signals detected"

    if status >= 400:
        return "check_url", f"HTTP {status} (route may have moved or is down)"

    soup = BeautifulSoup(html, "html.parser")
    visible_text = " ".join(soup.get_text(" ", strip=True).split())
    selector_links = (
        extract_links_from_html(html, page_url, domain, selector, 5)
        if selector
        else []
    )
    heuristic_links = extract_links_from_html(html, page_url, domain, None, 5)

    if heuristic_links:
        suggestions = _suggest_selectors(html, page_url, domain)
        hint = ", ".join(suggestions[:4]) or "inspect HTML"

        if selector and not selector_links:
            return (
                "selector",
                f"Current selector matched nothing; heuristic found links. Try: {hint}",
            )

        if not selector:
            return (
                "ok",
                f"Accessible with {len(heuristic_links)} link(s) in auto mode. Suggested selectors: {hint}",
            )

    if len(visible_text) < 400 or (
        not heuristic_links and any(k in html_lower for k in SPA_JS_INDICATORS)
    ):
        script_count = len(re.findall(r"<script\b", html_lower))
        return (
            "playwright",
            f"Low visible text ({len(visible_text)} chars) and {script_count} <script> tags; likely SPA/JS",
        )

    if not heuristic_links:
        return "check_url", "HTML loaded without recognizable article links; verify target section"

    return "ok", f"Accessible with {len(heuristic_links)} links detected (check history)"


def run_diagnostics(conn: sqlite3.Connection, sources: list[dict],
                    threshold: int = 1, check_all: bool = False) -> None:
    """Run health diagnostics for failing or requested sources and print a report.

    Args:
        conn: Active SQLite connection containing ``source_health`` records.
        sources: List of source configurations to evaluate.
        threshold: Minimum consecutive failures required to include a source.
        check_all: If True, diagnose every configured source regardless of failure count.
    """
    rows = conn.execute(
        "SELECT url, consecutive_failures, last_error, last_ok FROM source_health"
    ).fetchall()
    health_map = {r[0]: r for r in rows}

    targets = []
    for source_cfg in sources:
        url = source_cfg["url"]
        failures = health_map.get(url, (url, 0, None, None))[1]
        if check_all or failures >= threshold:
            targets.append(source_cfg)

    if not targets:
        print(f"No sources with consecutive_failures >= {threshold}.")
        return

    print(f"Diagnosing {len(targets)} source(s)...\n")
    for source_cfg in targets:
        url = source_cfg["url"]
        failures, last_error, last_ok = health_map.get(url, (url, 0, None, None))[1:]
        category, detail = diagnose_source(source_cfg)
        print(f"- {url}")
        print(f"  DB state: failures={failures} | last_ok={last_ok or 'never'} | last_error={last_error or '-'}")
        print(f"  Diagnosis: [{category}] {detail}\n")


# --- Content enrichment and Gemini summarization ---

def enrich_with_excerpts(candidates: list[dict], max_articles: int = 25) -> list[dict]:
    """Fetch and extract short article excerpts using Trafilatura.

    Args:
        candidates: Candidate article dictionaries with ``url`` keys.
        max_articles: Maximum number of candidates to enrich.

    Returns:
        Copies of candidate dictionaries augmented with an ``excerpt`` field.
    """
    enriched = []
    total = min(len(candidates), max_articles)
    for idx, item in enumerate(candidates[:max_articles], 1):
        print(f"  [{idx}/{total}] Fetching excerpt: {item['url']}", flush=True)
        excerpt = ""
        try:
            downloaded = trafilatura.fetch_url(item["url"])
            if downloaded:
                text = trafilatura.extract(downloaded, include_comments=False, include_tables=False)
                if text:
                    excerpt = " ".join(text.split())[:450]
        except Exception:
            excerpt = ""

        enriched.append({**item, "excerpt": excerpt})
        time.sleep(0.5)
    return enriched


def select_and_summarize(candidates: list[dict], top_n: int = 7) -> NewsDigest:
    """Select top articles and generate structured summaries using Gemini.

    Args:
        candidates: Enriched candidate articles containing metadata and excerpts.
        top_n: Target number of top articles to include in the digest.

    Returns:
        A validated ``NewsDigest`` filtered to URLs present in ``candidates``.

    Raises:
        RuntimeError: If all configured Gemini models fail after retries.
    """
    if not candidates:
        return NewsDigest(articles=[])

    valid_urls = {c["url"] for c in candidates}
    payload = "\n".join(
        f"- Source: {c['source']} | Title: {c['title']} | URL: {c['url']} | Excerpt: {c['excerpt']}"
        for c in candidates
    )

    prompt = (
        f"Select the top {top_n} most relevant, non-duplicate tech news articles "
        "from the candidates below. Use only the exact URLs provided.\n\n"
        f"{payload}"
    )

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    last_error: Exception | None = None

    for model_name in MODELS_TO_TRY:
        for attempt in range(3):
            print(f"  Trying model {model_name} (attempt {attempt + 1}/3)...", flush=True)
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.2,
                        response_mime_type="application/json",
                        response_schema=NewsDigest,
                    ),
                )
                digest = NewsDigest.model_validate_json(response.text)
                # Guardrail: drop any URL that was not present in the scraped candidates
                digest.articles = [a for a in digest.articles if a.url in valid_urls]
                return digest
            except errors.ServerError as exc:
                last_error = exc
                wait = 2 ** (attempt + 1)
                print(
                    f"[WARN] {model_name} server error ({exc}). Retrying in {wait}s...",
                    flush=True,
                )
                time.sleep(wait)
            except errors.ClientError as exc:
                last_error = exc
                code = getattr(exc, "code", None)
                if code == 429:
                    wait = 2 ** (attempt + 1)
                    print(
                        f"[WARN] {model_name} rate limited (429). Retrying in {wait}s...",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue
                if code == 404:
                    print(f"[WARN] {model_name} not found (404); skipping model.", flush=True)
                    break
                raise

    raise RuntimeError(f"All models failed: {last_error}")


def _normalize_output_base(output_path: Path) -> Path:
    """Strip .md or .json suffix if present to avoid double extensions.

    Args:
        output_path: Target output path provided by the caller.

    Returns:
        Path without a trailing ``.md`` or ``.json`` suffix.
    """
    if output_path.suffix.lower() in (".md", ".json"):
        return output_path.with_suffix("")
    return output_path


def save_digest(digest: NewsDigest, output_path: Path, fmt: str = "md") -> list[Path]:
    """Write the digest to disk as Markdown, JSON, or both.

    Args:
        digest: Summarized digest payload to serialize.
        output_path: Base output path (with or without ``.md`` / ``.json``).
        fmt: Output format selector (``"md"``, ``"json"``, or ``"all"``).

    Returns:
        List of paths actually written to disk.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    base_path = _normalize_output_base(output_path)
    written: list[Path] = []

    if fmt in ("json", "all"):
        json_path = base_path.with_suffix(".json")
        payload = {
            "generated_at": date.today().isoformat(),
            "articles": [a.model_dump() for a in digest.articles],
        }
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        written.append(json_path)

    if fmt in ("md", "all"):
        md_path = base_path.with_suffix(".md")
        lines = [f"# Web News Digest ({date.today().isoformat()})", ""]
        for i, article in enumerate(digest.articles, 1):
            lines.append(f"## {i}. {article.title} ({article.source})")
            lines.append("")
            lines.append(article.summary)
            lines.append("")
            lines.append(f"- Link: {article.url}")
            lines.append("")
        md_path.write_text("\n".join(lines), encoding="utf-8")
        written.append(md_path)

    return written


def run_digest(
    conn: sqlite3.Connection,
    sources: list[dict],
    output_path: Path | None = None,
    output_format: str = "md",
) -> None:
    """Execute the end-to-end digest pipeline: prune, scrape, summarize, and export.

    Args:
        conn: Active SQLite connection for deduplication and health tracking.
        sources: List of source configurations to scrape.
        output_path: Optional file path for exporting the digest.
        output_format: Export format (``"md"``, ``"json"``, or ``"all"``).
    """
    prune_old_articles(conn, days=30)

    raw = fetch_candidates(conn, sources, max_per_page=12)
    unseen_urls = filter_unseen_urls(conn, [c["url"] for c in raw])
    new_candidates = [c for c in raw if c["url"] in unseen_urls]

    if not new_candidates:
        print("No new articles since the last run.")
        return

    limit = min(len(new_candidates), 25)
    print(
        f"Found {len(new_candidates)} new article(s) (out of {len(raw)} total). "
        f"Extracting excerpts for up to {limit} article(s)...",
        flush=True,
    )
    with_text = enrich_with_excerpts(new_candidates, max_articles=25)

    print(
        f"Summarizing {len(with_text)} article(s) with Gemini (selecting top 7)...",
        flush=True,
    )
    digest = select_and_summarize(with_text, top_n=7)

    # Mark all evaluated candidates as seen to avoid re-processing them on the next run
    mark_as_seen(conn, [c["url"] for c in with_text])

    for i, article in enumerate(digest.articles, 1):
        print(f"{i}. {article.title} ({article.source})")
        print(f"   {article.summary}")
        print(f"   {article.url}\n")

    if output_path is not None:
        saved_files = save_digest(digest, output_path, fmt=output_format)
        for path in saved_files:
            print(f"Saved digest to {path}")


def reset_db(db_path: str = DB_PATH) -> None:
    """Delete all rows from persistence tables and compact the SQLite file.

    Args:
        db_path: Path to the SQLite database file to reset.
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM seen_articles")
        conn.execute("DELETE FROM source_health")
        conn.commit()
    finally:
        conn.close()

    # VACUUM shrinks the SQLite file after deleting all rows
    vacuum_conn = sqlite3.connect(db_path)
    try:
        vacuum_conn.execute("VACUUM")
    finally:
        vacuum_conn.close()


def parse_args() -> argparse.Namespace:
    """Parse CLI subcommands and options for the digest tool.

    Returns:
        Parsed argument namespace from ``argparse``.
    """
    parser = argparse.ArgumentParser(description="Web news digest CLI for sites without RSS")
    sub = parser.add_subparsers(dest="command")

    digest_cmd = sub.add_parser("digest", help="Fetch, deduplicate, and summarize web news")
    digest_cmd.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional file path to save the digest (.md or .json)",
    )
    digest_cmd.add_argument(
        "--format",
        choices=("md", "json", "all"),
        default="md",
        help="Output file format when --output is set (default: md)",
    )

    reset_cmd = sub.add_parser(
        "reset-db",
        help="Clear all SQLite tables (seen_articles and source_health)",
    )
    reset_cmd.add_argument(
        "--yes",
        action="store_true",
        required=True,
        help="Confirm that all database records should be deleted",
    )

    diag = sub.add_parser("diagnose", help="Diagnose failing sources or a single URL")
    diag.add_argument("--threshold", type=int, default=1, help="Minimum consecutive failures")
    diag.add_argument("--all", action="store_true", dest="check_all", help="Diagnose all sources")
    diag.add_argument(
        "--url",
        type=str,
        default=None,
        help="Diagnose a single URL without editing sources.json",
    )
    diag.add_argument(
        "--selector",
        type=str,
        default=None,
        help="Optional CSS selector when using --url",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.command == "reset-db":
        reset_db(DB_PATH)
        print(f"Reset all tables in {DB_PATH}.")
    elif args.command == "diagnose" and args.url:
        target_url = args.url.strip()
        target_selector = args.selector.strip() if args.selector else None
        category, detail = diagnose_source({
            "url": target_url,
            "selector": target_selector,
        })
        print(f"- {target_url}")
        print(f"  Diagnosis: [{category}] {detail}")
    else:
        sources = load_sources(SOURCES_PATH)
        conn = init_db()
        try:
            if args.command == "diagnose":
                run_diagnostics(
                    conn,
                    sources=sources,
                    threshold=args.threshold,
                    check_all=args.check_all,
                )
            else:
                output_path = getattr(args, "output", None)
                output_format = getattr(args, "format", "md")
                run_digest(
                    conn,
                    sources=sources,
                    output_path=output_path,
                    output_format=output_format,
                )
        finally:
            conn.close()
            