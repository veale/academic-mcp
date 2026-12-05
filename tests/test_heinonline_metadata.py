"""HeinOnline article metadata, CORE-first reading, saving, and law auto-detection."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import heinonline  # noqa: E402
from academic_mcp.config import config  # noqa: E402
from academic_mcp.core import search as core_search  # noqa: E402

# Trimmed from a real HeinOnline Page view of 40 Indus. L.J. (December 2026).
PAGE = """
<a class="secondary-link" href='Contents?handle=hein.journals/indlj40&id=1&size=2&index=&collection=journals'>Industrial Law Journal 40 Indus. L.J. (2011)</a>
<span data-id="hein.journals/indlj40.24" class="d-none summary_subheader"><i>Industrial Law Journal</i>, Vol. 40, Issue 3 (September 2011), pp. 232-253<br/><a href='AuthorProfile?action=edit&search_name=Brodie, Douglas&collection=journals' class='primary-link'>Brodie, Douglas</a> (Cited 195 times)<br/>40 Indus. L.J. 232 (2011)</span>
<button data-id="hein.journals/indlj40.24" data-generatedon="2025-09-29T00:00:00Z" data-title="How Relational is the Employment Contract" class="icon-button show-summary"></button>
<div id="section_marker_24" class="atocpage"><span id="section_anchor_24" style='margin-top:50px;'></span>
    How Relational is the Employment Contract
    <i>
    </i>
    <br><a class="secondary-link author-link" href="AuthorProfile?action=edit&search_name= Brodie, Douglas&collection=journals"> Brodie, Douglas</a>
    <br>
    <div class="page_line">
    <a href="Page?handle=hein.journals/indlj40&id=238&collection=journals&index=" class="contents_page secondary-link">
    <i class="p_232">Page 232
    </i></a></div></div>
<div id="section_marker_36" class="atocpage"><span id="section_anchor_36" style='margin-top:50px;'></span>
    The Public Sector Equality Duty
    <i>
        Special Issue: Equality Law and the Act of 2010
    </i>
    <br><a class="secondary-link author-link" href="AuthorProfile?action=edit&search_name= Fredman, Sandra&collection=journals"> Fredman, Sandra</a>
    <br>
    <div class="page_line">
    <a href="Page?handle=hein.journals/indlj40&id=413&collection=journals&index=" class="contents_page secondary-link">
    <i class="p_405">Page 405
    </i></a></div></div>
<div id="section_marker_40" class="atocpage"><span></span>
    Revisiting <i>Brown v. Board</i> after Sixty Years
    <i> Symposium </i>
    <br><a class="secondary-link author-link" href="#"> Doe, Jane</a><a class="secondary-link author-link" href="#"> Roe, Richard</a>
    <br>
    <div class="page_line"><a href="Page?handle=hein.journals/indlj40&id=470&collection=journals" class="contents_page"><i class="p_462">Page 462</i></a></div></div>
"""


@pytest.fixture(autouse=True)
def proxy(monkeypatch):
    monkeypatch.setattr(config, "gost_proxy_url", "socks5://proxy.example:1080")
    monkeypatch.setattr(config, "heinonline_enabled", True)


# ── article pages ───────────────────────────────────────────────────────

def test_article_with_summary_header():
    h = heinonline.parse_article_page(PAGE, "hein.journals/indlj40", div="24")
    assert h.title == "How Relational is the Employment Contract"
    assert h.authors == ["Brodie, Douglas"]
    assert (h.journal, h.volume, h.issue, h.date) == ("Industrial Law Journal", "40", "3", "September 2011")
    assert (h.start_page, h.end_page, h.page_id, h.year) == ("232", "253", "238", "2011")
    assert h.cite == "40 Indus. L.J. 232 (2011)"


def test_article_from_toc_and_breadcrumb_only():
    h = heinonline.parse_article_page(PAGE, "hein.journals/indlj40", div="36")
    # The trailing italic is an issue note, not part of the title.
    assert h.title == "The Public Sector Equality Duty"
    assert (h.journal, h.volume, h.year, h.start_page) == ("Industrial Law Journal", "40", "2011", "405")
    assert h.cite == "40 Indus. L.J. 405 (2011)"


def test_inline_italic_title_is_kept_and_page_id_finds_div():
    h = heinonline.parse_article_page(PAGE, "hein.journals/indlj40", page_id="470")
    assert h.div == "40"
    assert h.title == "Revisiting Brown v. Board after Sixty Years"
    assert h.authors == ["Doe, Jane", "Roe, Richard"]
    assert heinonline.parse_article_page(PAGE, "hein.journals/indlj40", div="99") is None


def test_zotero_item():
    h = heinonline.parse_article_page(PAGE, "hein.journals/indlj40", div="24")
    item = h.zotero_item()
    assert item["itemType"] == "journalArticle"
    assert item["publicationTitle"] == "Industrial Law Journal"
    assert item["journalAbbreviation"] == "Indus. L.J."
    assert (item["volume"], item["issue"], item["pages"]) == ("40", "3", "232-253")
    assert item["extra"] == "Citation: 40 Indus. L.J. 232 (2011)"
    assert item["creators"] == [{"creatorType": "author", "lastName": "Brodie", "firstName": "Douglas"}]
    assert item["url"].startswith("https://access.heinonline.com/HOL/Page?handle=hein.journals/indlj40&div=24")


async def test_fetch_article_metadata_requests_the_page(monkeypatch):
    seen = []

    async def fake_get(client, url, params=None):
        seen.append(url)
        return SimpleNamespace(text=PAGE)

    monkeypatch.setattr(heinonline, "_get", fake_get)
    h = await heinonline.fetch_article_metadata(
        "https://heinonline.org/HOL/Page?handle=hein.journals/indlj40&amp;div=36&amp;collection=journals")
    assert h.title == "The Public Sector Equality Duty"
    assert "div=36" in seen[0] and "handle=hein.journals/indlj40" in seen[0]


# ── reading: CORE first, HeinOnline scan as fallback ────────────────────

def _meta():
    return heinonline.parse_article_page(PAGE, "hein.journals/indlj40", div="36")


async def test_hein_tier_prefers_core_copy(monkeypatch):
    from academic_mcp.core import fetch

    async def meta(url):
        return _meta()

    async def core_copy(title, doi, *a):
        assert title == "The Public Sector Equality Duty"
        assert fetch._current_ctx().expected["authors"] == ["Fredman"]
        return "CORE-RESULT"

    async def no_pdf(*a, **kw):
        raise AssertionError("HeinOnline scan must not be fetched when CORE has the article")

    monkeypatch.setattr(heinonline, "fetch_article_metadata", meta)
    monkeypatch.setattr(fetch, "_core_copy", core_copy)
    monkeypatch.setattr(heinonline, "fetch_pdf", no_pdf)
    fetch._ctx.set(None)
    result, path = await fetch._hein_url_tier("https://heinonline.org/HOL/Page?handle=h&div=36", "url:x",
                                              None, "sections", None, None, None)
    assert (result, path) == ("CORE-RESULT", None)
    exp = fetch._current_ctx().expected
    assert exp["title"] == "The Public Sector Equality Duty" and exp["heinonline"]["cite"] == "40 Indus. L.J. 405 (2011)"


async def test_hein_tier_falls_back_to_scan(monkeypatch, tmp_path):
    from academic_mcp.core import fetch

    async def meta(url):
        return _meta()

    async def no_core(*a):
        return None

    calls = []

    async def pdf(handle, div, page=""):
        calls.append((handle, div, page))
        return tmp_path / "x.pdf"

    monkeypatch.setattr(heinonline, "fetch_article_metadata", meta)
    monkeypatch.setattr(fetch, "_core_copy", no_core)
    monkeypatch.setattr(heinonline, "fetch_pdf", pdf)
    fetch._ctx.set(None)
    result, path = await fetch._hein_url_tier("https://heinonline.org/HOL/Page?handle=h&div=36", "url:x",
                                              None, "sections", None, None, None)
    assert result is None and path == tmp_path / "x.pdf"
    assert calls == [("hein.journals/indlj40", "36", "413")]


# ── saving ──────────────────────────────────────────────────────────────

def _cached(status="pass", pdf=None, source="heinonline"):
    return SimpleNamespace(
        metadata={"heinonline": _meta().as_dict(), "identity": {"status": status}},
        pdf_path=str(pdf) if pdf else None, source=source,
    )


async def test_save_refuses_unverified_text():
    from academic_mcp.core import zotero_save
    msg = await zotero_save.save_heinonline_article(_cached(status="uncertain"))
    assert "not saved" in msg and "uncertain" in msg


async def test_save_needs_heinonline_record():
    from academic_mcp.core import zotero_save
    msg = await zotero_save.save_heinonline_article(SimpleNamespace(metadata={}, pdf_path=None, source="x"))
    assert "HeinOnline" in msg and "not saved" in msg


async def test_save_creates_journal_article_with_pdf(monkeypatch, tmp_path):
    from academic_mcp import zotero, zotero_import, zotero_sqlite
    from academic_mcp.core import zotero_save

    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(zotero.zot_config, "local_enabled", True, raising=False)

    async def none_ref(ref):
        return None, ""

    async def no_title(ref):
        return []

    created, attached = [], []

    async def create(item):
        created.append(item)
        return "ABCD1234", "", 200

    async def attach(key, path, filename):
        attached.append((key, path, filename))
        return True

    monkeypatch.setattr(zotero_sqlite, "resolve_reference", none_ref)
    monkeypatch.setattr(zotero_sqlite, "find_by_title", no_title)
    monkeypatch.setattr(zotero_import, "_create_zotero_item", create)
    monkeypatch.setattr(zotero_import, "_attach_pdf_to_item", attach)
    monkeypatch.setattr(zotero, "invalidate_doi_index", lambda: None)

    msg = await zotero_save.save_heinonline_article(_cached(pdf=pdf, source="core.ac.uk"))
    assert "ABCD1234" in msg and "CORE's copy" in msg
    assert created[0]["itemType"] == "journalArticle" and created[0]["extra"].startswith("Citation: 40 Indus.")
    assert attached[0][2] == "Fredman - 2011 - The Public Sector Equality Duty.pdf"


async def test_save_skips_article_already_in_library(monkeypatch):
    from academic_mcp import zotero, zotero_sqlite
    from academic_mcp.core import zotero_save

    monkeypatch.setattr(zotero.zot_config, "local_enabled", True, raising=False)

    async def none_ref(ref):
        return None, ""

    async def found(ref):
        assert "Fredman" in ref and "2011" in ref
        return [(SimpleNamespace(key="KEY1", title="The Public Sector Equality Duty"), [], 1.0)]

    monkeypatch.setattr(zotero_sqlite, "resolve_reference", none_ref)
    monkeypatch.setattr(zotero_sqlite, "find_by_title", found)
    msg = await zotero_save.save_heinonline_article(_cached())
    assert "already in the library as item KEY1" in msg


# ── law auto-detection ──────────────────────────────────────────────────

@pytest.mark.parametrize("query", [
    "judicial review of automated decisions",
    "Equality Act 2010 public sector duty",
    "Bridges v South Wales Police facial recognition",
    "tort liability for autonomous vehicles",
    "law review articles on platform regulation",
    "data protection law and machine learning",
    "GDPR article 22",
])
def test_law_queries_switch_law_mode_on(query):
    domain, reason = core_search.resolve_domain("auto", query)
    assert domain == "law" and reason


@pytest.mark.parametrize("query", [
    "power law degree distribution in citation networks",
    "neural scaling laws for language models",
    "Moore's law and semiconductor economics",
    "financial regulation and bank capital",
    "algorithmic fairness in hiring",
    "qualified immunity",
])
def test_non_law_queries_stay_general(query):
    assert core_search.resolve_domain("auto", query) == ("general", None)


def test_explicit_hints_win():
    assert core_search.resolve_domain("general", "judicial review") == ("general", None)
    assert core_search.resolve_domain("law", "algorithmic fairness") == ("law", None)
    assert core_search.resolve_domain(None, "x", ["case law on consent"])[0] == "law"


def test_law_mode_note():
    from academic_mcp import server
    assert server._law_mode_note({}) == ""
    note = server._law_mode_note({"law_auto_reason": "mentions 'tort'"})
    assert "mentions 'tort'" in note and "domain_hint='general'" in note


def test_volume_spanning_two_years():
    page = (PAGE.replace("40 Indus. L.J. (2011)", "40 Indus. L.J. (2011-2012)")
                .replace("40 Indus. L.J. 232 (2011)</span>", "40 Indus. L.J. 232 (2011-2012)</span>"))
    a = heinonline.parse_article_page(page, "hein.journals/indlj40", div="24")
    assert a.cite == "40 Indus. L.J. 232 (2011-2012)" and a.zotero_item()["journalAbbreviation"] == "Indus. L.J."
    b = heinonline.parse_article_page(page, "hein.journals/indlj40", div="36")
    assert b.cite == "40 Indus. L.J. 405 (2011)" and b.year == "2011"
    hits = heinonline.parse_results(
        "<div class='lucene_search_result_b'><span class=\"Z3988\" title=\"rft.atitle=X&amp;rft.date=2017\"></span>"
        "<div class=\"search_result_line\">127 Yale L.J. 2 (2017-2018)<br/></div></div>")
    assert hits[0].cite == "127 Yale L.J. 2 (2017-2018)"
