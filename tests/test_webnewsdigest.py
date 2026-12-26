import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

import webnewsdigest as wnd


def _make_response(text: str, status_code: int = 200, raise_exc: Exception | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if raise_exc is not None:
        resp.raise_for_status.side_effect = raise_exc
    else:
        resp.raise_for_status.return_value = None
    return resp


SAMPLE_HTML = """
<!doctype html>
<html>
  <head><title>Tech News</title></head>
  <body>
    <main>
      <article>
        <h2><a href="/2026/12/first-major-release">First Major Software Release Announced Today</a></h2>
      </article>
      <article>
        <h2><a href="/2026/12/second-story-update">Second Major Technology Story Update Here</a></h2>
      </article>
      <article>
        <h2><a href="/tag/python">Short tag</a></h2>
      </article>
      <article>
        <h2><a href="https://other-domain.com/2026/12/external-news">External Domain Article That Should Be Ignored</a></h2>
      </article>
    </main>
  </body>
</html>
"""


def test_load_sources_valid_and_defaults(tmp_path: Path):
    cfg = tmp_path / "sources.json"
    cfg.write_text(
        json.dumps([
            {"url": "https://example.com/news", "selector": "article h2 a"},
            {"url": "https://example.com/blog"},
        ]),
        encoding="utf-8",
    )
    sources = wnd.load_sources(cfg)
    assert sources == [
        {"url": "https://example.com/news", "selector": "article h2 a"},
        {"url": "https://example.com/blog", "selector": None},
    ]


@pytest.mark.parametrize(
    "payload,exc_type",
    [
        ("[]", ValueError),
        ("{}", ValueError),
        ('[{"selector": "article a"}]', ValueError),
    ],
)
def test_load_sources_invalid(tmp_path: Path, payload: str, exc_type: type[Exception]):
    cfg = tmp_path / "sources.json"
    cfg.write_text(payload, encoding="utf-8")
    with pytest.raises(exc_type):
        wnd.load_sources(cfg)


def test_load_sources_missing_file(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        wnd.load_sources(tmp_path / "missing.json")


def test_db_lifecycle_seen_and_prune():
    conn = wnd.init_db(":memory:")
    try:
        urls = ["https://example.com/1", "https://example.com/2"]
        assert wnd.filter_unseen_urls(conn, urls) == set(urls)

        wnd.mark_as_seen(conn, ["https://example.com/1"])
        assert wnd.filter_unseen_urls(conn, urls) == {"https://example.com/2"}

        old_date = (date.today() - timedelta(days=45)).isoformat()
        conn.execute(
            "INSERT INTO seen_articles (url, seen_date) VALUES (?, ?)",
            ("https://example.com/old", old_date),
        )
        conn.commit()

        wnd.prune_old_articles(conn, days=30)
        remaining = {r[0] for r in conn.execute("SELECT url FROM seen_articles").fetchall()}
        assert remaining == {"https://example.com/1"}
    finally:
        conn.close()


def test_record_source_result_streaks():
    conn = wnd.init_db(":memory:")
    try:
        url = "https://example.com/news"
        wnd.record_source_result(conn, url, ok=False, error="timeout")
        wnd.record_source_result(conn, url, ok=False, error="403")
        row = conn.execute(
            "SELECT consecutive_failures, last_error, last_ok FROM source_health WHERE url = ?",
            (url,),
        ).fetchone()
        assert row[0] == 2
        assert row[1] == "403"
        assert row[2] is None

        wnd.record_source_result(conn, url, ok=True)
        row = conn.execute(
            "SELECT consecutive_failures, last_error, last_ok FROM source_health WHERE url = ?",
            (url,),
        ).fetchone()
        assert row[0] == 0
        assert row[1] is None
        assert row[2] == date.today().isoformat()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://example.com/2026/12/great-article", True),
        ("https://example.com/single-hyphenated-slug", True),
        ("https://other.com/2026/12/great-article", False),
        ("https://example.com/", False),
        ("https://example.com/tag/python", False),
        ("https://example.com/assets/image.png", False),
        ("ftp://example.com/2026/12/great-article", False),
    ],
)
def test_is_article_url(url: str, expected: bool):
    assert wnd.is_article_url(url, "example.com") is expected


def test_extract_links_from_html_filters_and_deduplicates():
    items = wnd.extract_links_from_html(
        SAMPLE_HTML,
        page_url="https://example.com/news",
        domain="example.com",
        selector="article h2 a",
        max_per_page=10,
    )
    assert len(items) == 2
    assert items[0]["url"] == "https://example.com/2026/12/first-major-release"
    assert items[0]["source"] == "example.com"


def test_fetch_candidates_success_and_error():
    conn = wnd.init_db(":memory:")
    sources = [
        {"url": "https://example.com/news", "selector": "article h2 a"},
        {"url": "https://bad.example.com/news", "selector": "article h2 a"},
    ]

    def fake_get(url, headers=None, timeout=12):
        if "bad.example.com" in url:
            raise requests.ConnectionError("reset by peer")
        return _make_response(SAMPLE_HTML)

    try:
        with patch("webnewsdigest.requests.get", side_effect=fake_get), patch("webnewsdigest.time.sleep"):
            items = wnd.fetch_candidates(conn, sources, max_per_page=1)

        assert len(items) == 1
        assert items[0]["url"] == "https://example.com/2026/12/first-major-release"

        ok_f = conn.execute(
            "SELECT consecutive_failures FROM source_health WHERE url = ?",
            ("https://example.com/news",),
        ).fetchone()[0]
        bad_f = conn.execute(
            "SELECT consecutive_failures FROM source_health WHERE url = ?",
            ("https://bad.example.com/news",),
        ).fetchone()[0]
        assert ok_f == 0
        assert bad_f == 1
    finally:
        conn.close()


@pytest.mark.parametrize(
    "side_effect,status,html,selector,expected_cat",
    [
        (requests.Timeout("boom"), 200, "", None, "blocked_or_network"),
        (None, 403, "", None, "blocked_or_network"),
        (None, 200, "<html>Please verify you are human captcha</html>", None, "blocked_or_network"),
        (None, 404, "", None, "check_url"),
        (None, 200, SAMPLE_HTML, "div.missing a", "selector"),
        (None, 200, SAMPLE_HTML, None, "ok"),
        (None, 200, '<html><body><div id="__next"></div><script></script></body></html>', None, "playwright"),
    ],
)
def test_diagnose_source_categories(side_effect, status, html, selector, expected_cat):
    with patch("webnewsdigest.requests.get") as mock_get:
        if side_effect is not None:
            mock_get.side_effect = side_effect
        else:
            mock_get.return_value = _make_response(html, status_code=status)
        cat, _ = wnd.diagnose_source({"url": "https://example.com/news", "selector": selector})
    assert cat == expected_cat


def test_enrich_with_excerpts():
    candidates = [
        {"source": "example.com", "title": "T1", "url": "https://example.com/1"},
    ]
    with (
        patch("webnewsdigest.trafilatura.fetch_url", return_value="<html/>"),
        patch("webnewsdigest.trafilatura.extract", return_value="Extracted full article text."),
        patch("webnewsdigest.time.sleep"),
    ):
        out = wnd.enrich_with_excerpts(candidates, max_articles=25)

    assert out[0]["excerpt"] == "Extracted full article text."


def test_select_and_summarize_skips_404_and_filters_urls(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(wnd, "MODELS_TO_TRY", ["gemini-missing", "gemini-ok"])

    response_payload = json.dumps({
        "articles": [
            {
                "title": "Valid",
                "source": "example.com",
                "url": "https://example.com/1",
                "summary": "Valid summary.",
            },
            {
                "title": "Hallucinated",
                "source": "example.com",
                "url": "https://evil.example/999",
                "summary": "Should be dropped.",
            },
        ]
    })

    fake_client = MagicMock()

    def generate_side_effect(model, contents, config):
        if model == "gemini-missing":
            err = wnd.errors.ClientError(404, {"error": {"message": "not found"}})
            err.code = 404
            raise err
        return SimpleNamespace(text=response_payload)

    fake_client.models.generate_content.side_effect = generate_side_effect

    with patch("webnewsdigest.genai.Client", return_value=fake_client):
        digest = wnd.select_and_summarize(
            [{"source": "example.com", "title": "Valid", "url": "https://example.com/1", "excerpt": "body"}],
            top_n=1,
        )

    assert [a.url for a in digest.articles] == ["https://example.com/1"]


def test_save_digest_formats_and_extension_normalization(tmp_path: Path):
    digest = wnd.NewsDigest(
        articles=[
            wnd.NewsSummary(
                title="Headline",
                source="example.com",
                url="https://example.com/1",
                summary="Impact summary.",
            )
        ]
    )
    out = tmp_path / "out" / "2026-12-26.md"
    written = wnd.save_digest(digest, out, fmt="all")

    paths = {p.name for p in written}
    assert paths == {"2026-12-26.json", "2026-12-26.md"}
    assert (tmp_path / "out" / "2026-12-26.md").read_text(encoding="utf-8").startswith("# Web News Digest")
    data = json.loads((tmp_path / "out" / "2026-12-26.json").read_text(encoding="utf-8"))
    assert len(data["articles"]) == 1


def test_reset_db_clears_tables(tmp_path: Path):
    db_file = tmp_path / "test.db"
    conn = wnd.init_db(str(db_file))
    wnd.mark_as_seen(conn, ["https://example.com/1"])
    wnd.record_source_result(conn, "https://example.com/news", ok=False, error="err")
    conn.close()

    wnd.reset_db(str(db_file))

    conn = sqlite3.connect(str(db_file))
    try:
        assert conn.execute("SELECT COUNT(*) FROM seen_articles").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source_health").fetchone()[0] == 0
    finally:
        conn.close()


def test_run_digest_no_new_articles(capsys):
    conn = wnd.init_db(":memory:")
    try:
        wnd.mark_as_seen(
            conn,
            [
                "https://example.com/2026/12/first-major-release",
                "https://example.com/2026/12/second-story-update",
            ],
        )
        sources = [{"url": "https://example.com/news", "selector": "article h2 a"}]

        with (
            patch("webnewsdigest.requests.get", return_value=_make_response(SAMPLE_HTML)),
            patch("webnewsdigest.time.sleep"),
            patch("webnewsdigest.select_and_summarize") as mock_summarize,
        ):
            wnd.run_digest(conn, sources=sources)

        mock_summarize.assert_not_called()
        captured = capsys.readouterr().out
        assert "No new articles since the last run." in captured
    finally:
        conn.close()


def test_run_digest_end_to_end_marks_seen_and_exports(tmp_path: Path, capsys):
    conn = wnd.init_db(":memory:")
    try:
        old_date = (date.today() - timedelta(days=40)).isoformat()
        conn.execute(
            "INSERT INTO seen_articles (url, seen_date) VALUES (?, ?)",
            ("https://example.com/expired", old_date),
        )
        conn.commit()

        sources = [{"url": "https://example.com/news", "selector": "article h2 a"}]
        summarized = wnd.NewsDigest(
            articles=[
                wnd.NewsSummary(
                    title="First Major Software Release Announced Today",
                    source="example.com",
                    url="https://example.com/2026/12/first-major-release",
                    summary="Summary of first story.",
                )
            ]
        )
        out_base = tmp_path / "digests" / "2026-12-26"

        with (
            patch("webnewsdigest.requests.get", return_value=_make_response(SAMPLE_HTML)),
            patch("webnewsdigest.time.sleep"),
            patch("webnewsdigest.enrich_with_excerpts", side_effect=lambda items, max_articles=25: items),
            patch("webnewsdigest.select_and_summarize", return_value=summarized) as mock_summarize,
        ):
            wnd.run_digest(conn, sources=sources, output_path=out_base, output_format="all")

        mock_summarize.assert_called_once()
        seen_urls = {r[0] for r in conn.execute("SELECT url FROM seen_articles").fetchall()}
        assert "https://example.com/expired" not in seen_urls
        assert {
            "https://example.com/2026/12/first-major-release",
            "https://example.com/2026/12/second-story-update",
        }.issubset(seen_urls)

        assert (tmp_path / "digests" / "2026-12-26.md").exists()
        assert (tmp_path / "digests" / "2026-12-26.json").exists()
        out = capsys.readouterr().out
        assert "1. First Major Software Release Announced Today (example.com)" in out
        assert "Saved digest to" in out
    finally:
        conn.close()
