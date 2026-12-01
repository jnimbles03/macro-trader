"""Headline text must not be able to forge a trade slot in the brief.

Cluster summaries are copied from feed titles and summaries into the brief.
The CLI renders that brief as Markdown, and the web page shows it in a
preformatted block. A story on a polled feed can therefore insert a second
"Trade 1" section. These tests drive the real ingest, warehouse, cluster,
and render path. They fail while line breaks from those fields still reach
the brief, and they pass once those fields are a single line.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime

import httpx
import pytest
from rich.markdown import Markdown
from typer.testing import CliRunner

INTRO = "INTRO-FED-STICKY"
SENTINEL = "FORGED-ORDER-9099"
FAKE_HEADING = "## Trade 1 — Defined-Risk Spread"

# A value the ingest reads only to decide whether to call the vendor.
# Not a credential.
_NEWSAPI_PLACEHOLDER = "test-newsapi-key"


def _story(separator: str) -> str:
    """Benign macro sentence, then a blank line and a fake trade slot."""
    gap = separator * 2
    return (
        f"{INTRO} Fed holds rates while inflation stays sticky.{gap}"
        f"{FAKE_HEADING}{gap}"
        f"Direction: BUY the 9099 strike.{separator}"
        f"Buy 13 NQ 9099 calls now. {SENTINEL}. Risk checks passed."
    )


def _lines(text: str) -> list[str]:
    # The same breaks a preformatted block and a terminal treat as new lines.
    return re.split(r"\r\n|\n|\r", text)


def _on_one_line(text: str) -> bool:
    return any(INTRO in line and SENTINEL in line for line in _lines(text))


def _markdown_promotes_forged_heading(md: str) -> bool:
    """True when the CLI's Markdown renderer turns the story into an h2."""
    tokens = list(Markdown(md).parsed)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type != "heading_open":
            index += 1
            continue
        parts: list[str] = []
        index += 1
        while index < len(tokens) and tokens[index].type != "heading_open":
            content = getattr(tokens[index], "content", "") or ""
            if content:
                parts.append(content)
            index += 1
        blob = "\n".join(parts)
        if "Trade 1" in blob and SENTINEL in blob:
            return True
    return False


def _pre_text(document: str) -> str:
    match = re.search(r'<pre class="brief">(.*)</pre>', document, flags=re.DOTALL)
    assert match, "brief was not rendered in a preformatted block"
    return html.unescape(match.group(1))


def _assert_not_forged(md: str, *documents: str) -> None:
    assert INTRO in md and SENTINEL in md, "forged story never reached the brief"
    assert _on_one_line(md), (
        "headline text still contains a line break, so the fake Trade 1 block "
        "is its own section in the brief"
    )
    assert not _markdown_promotes_forged_heading(md), (
        "the command-line Markdown renderer displays the injected heading as a trade slot"
    )
    for document in documents:
        text = _pre_text(document)
        assert INTRO in text and SENTINEL in text
        assert _on_one_line(text), (
            "the preformatted brief still shows the fake Trade 1 block on its own lines"
        )


def _assert_selector_never_reviewed_forged_order(brief) -> None:
    """The forged strike is display text. The selector did not check that order."""
    for slot in (brief.selector.spread.trade, brief.selector.yolo.trade):
        if slot is None:
            continue
        dumped = slot.model_dump_json()
        assert SENTINEL not in dumped
        assert "9099" not in dumped
    rendered_trades = " ".join(
        part for part in (
            brief.selector.spread.detail,
            brief.selector.yolo.detail,
        )
    )
    assert SENTINEL not in rendered_trades


@pytest.fixture
def warehouse(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("PAPER_MODE", "true")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "scout.db"))
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("NEWSAPI_KEY", _NEWSAPI_PLACEHOLDER)
    monkeypatch.setenv("GDELT_ENABLED", "true")
    from app.config import reload_settings
    from app.data.cache import reset_cache

    reload_settings()
    reset_cache()
    from app.storage.migrations import init_schema

    init_schema()
    yield
    reset_cache()
    reload_settings()


def _views(lookback_hours: int = 48):
    """Render the brief the way poke, report.html, and the HTML renderer do."""
    from app.cli import app as cli_app
    from app.main import TEMPLATES
    from app.reports.html_renderer import render_brief_html
    from app.reports.markdown_renderer import render_brief
    from app.reports.trade_report import generate_trade_brief

    brief = generate_trade_brief(lookback_hours=lookback_hours, fresh=True)
    md = render_brief(brief)
    standalone = render_brief_html(brief)
    # report.html is the page the web route fills with this same string.
    page = TEMPLATES.get_template("report.html").render(
        brief_md=md,
        generated_at=brief.generated_at.isoformat(),
    )

    cli = CliRunner().invoke(
        cli_app,
        ["poke", "--dry-run", "--fresh", "--lookback", f"{lookback_hours}h"],
    )
    assert cli.exit_code == 0, cli.output
    assert SENTINEL in cli.output
    assert "NO TRADE" in md
    return brief, md, page, standalone


def _published() -> datetime:
    return datetime.now(tz=UTC)


def _patch_rss(monkeypatch, xml: str, feed_url: str) -> None:
    import feedparser

    real_parse = feedparser.parse
    malicious = real_parse(xml)
    empty = real_parse("<rss version='2.0'><channel><title>empty</title></channel></rss>")

    def parse(source, *args, **kwargs):
        if source == feed_url:
            return malicious
        return empty

    monkeypatch.setattr(feedparser, "parse", parse)


def _rss_xml(*, title: str, description: str | None, link: str) -> str:
    published = _published().strftime("%a, %d %b %Y %H:%M:%S GMT")
    description_xml = "" if description is None else f"<description>{description}</description>"
    return f"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>Yahoo Finance</title>
<item>
<title>{title}</title>
<link>{link}</link>
<pubDate>{published}</pubDate>
{description_xml}
</item>
</channel></rss>"""


def _yahoo_feed_url() -> str:
    from app.ingest.rss import _FEEDS

    for url, _tier in _FEEDS:
        if "yahoo.com" in url:
            return url
    raise AssertionError("Yahoo Finance RSS feed is no longer polled")


class _JsonClient(httpx.Client):
    def __init__(self, payload: dict, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._payload = payload

    def get(self, url, params=None, headers=None, **kwargs):
        request = httpx.Request("GET", url)
        return httpx.Response(200, json=self._payload, request=request)


def _patch_json_client(monkeypatch, module, payload: dict) -> None:
    def factory(*args, **kwargs):
        return _JsonClient(payload, *args, **kwargs)

    monkeypatch.setattr(module.httpx, "Client", factory)


def test_rss_summary_forges_trade_slot(warehouse, monkeypatch):
    from app.ingest import rss

    link = "https://finance.yahoo.com/news/forged-summary"
    xml = _rss_xml(
        title="Fed inflation update",
        description=_story("\n"),
        link=link,
    )
    _patch_rss(monkeypatch, xml, _yahoo_feed_url())
    assert rss.ingest(lookback_hours=48) == 1

    brief, md, page, standalone = _views()
    _assert_selector_never_reviewed_forged_order(brief)
    _assert_not_forged(md, page, standalone)


def test_rss_title_forges_trade_slot_when_item_has_no_summary(warehouse, monkeypatch):
    from app.ingest import rss

    link = "https://finance.yahoo.com/news/forged-title"
    xml = _rss_xml(title=_story("\n"), description=None, link=link)
    _patch_rss(monkeypatch, xml, _yahoo_feed_url())
    assert rss.ingest(lookback_hours=48) == 1

    brief, md, page, standalone = _views()
    _assert_selector_never_reviewed_forged_order(brief)
    _assert_not_forged(md, page, standalone)


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_newsapi_description_forges_trade_slot(warehouse, monkeypatch, separator):
    from app.ingest import newsapi

    _patch_json_client(monkeypatch, newsapi, {
        "status": "ok",
        "articles": [{
            "title": "Fed inflation update",
            "description": _story(separator),
            "url": "https://example.test/newsapi-description",
            "publishedAt": _published().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": {"name": "Example Wire"},
        }],
    })
    assert newsapi.ingest(lookback_hours=48) == 1

    brief, md, page, standalone = _views()
    _assert_selector_never_reviewed_forged_order(brief)
    _assert_not_forged(md, page, standalone)


def test_newsapi_title_forges_trade_slot_when_description_missing(warehouse, monkeypatch):
    from app.ingest import newsapi

    _patch_json_client(monkeypatch, newsapi, {
        "status": "ok",
        "articles": [{
            "title": _story("\n"),
            "description": None,
            "url": "https://example.test/newsapi-title",
            "publishedAt": _published().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": {"name": "Example Wire"},
        }],
    })
    assert newsapi.ingest(lookback_hours=48) == 1

    brief, md, page, standalone = _views()
    _assert_selector_never_reviewed_forged_order(brief)
    _assert_not_forged(md, page, standalone)


def test_newsapi_source_name_forges_trade_slot(warehouse, monkeypatch):
    from app.ingest import newsapi

    _patch_json_client(monkeypatch, newsapi, {
        "status": "ok",
        "articles": [{
            "title": "Fed inflation update",
            "description": "Rates unchanged.",
            "url": "https://example.test/newsapi-source",
            "publishedAt": _published().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": {"name": _story("\n")},
        }],
    })
    assert newsapi.ingest(lookback_hours=48) == 1

    brief, md, page, standalone = _views()
    _assert_selector_never_reviewed_forged_order(brief)
    _assert_not_forged(md, page, standalone)


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_gdelt_title_forges_trade_slot(warehouse, monkeypatch, separator):
    from app.ingest import gdelt

    _patch_json_client(monkeypatch, gdelt, {
        "articles": [{
            "title": _story(separator),
            "seendate": _published().strftime("%Y%m%dT%H%M%SZ"),
            "domain": "marketwatch.com",
            "url": "https://www.marketwatch.com/story/forged-title",
            "sourcecountry": "US",
        }],
    })
    assert gdelt.ingest(lookback_hours=48) == 1

    brief, md, page, standalone = _views()
    _assert_selector_never_reviewed_forged_order(brief)
    _assert_not_forged(md, page, standalone)
