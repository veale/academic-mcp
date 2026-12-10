"""Overton client, search_policy tool, and policy metadata in fetch_document."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import overton  # noqa: E402
from academic_mcp.config import config  # noqa: E402

KEY = "test-key-123"

DOC = {
    "policy_document_id": "adalovelace-d335",
    "pdf_document_id": "adalovelace-d335-4963",
    "grouped_pdf_ids_in_result_count": 1,
    "overton_url": "http://app.overton.io/document.php?policy_document_id=adalovelace-d335",
    "title": "Algorithmic impact assessment: a case study in healthcare",
    "translated_title": "",
    "source": {"source_id": "adalovelace", "title": "Ada Lovelace Institute",
               "country": "UK", "state": "", "type": "think tank", "subtype": ""},
    "citation_count": 3,
    "authors": ["Lara Groves", "Ada Lovelace Institute"],
    "authors_are_organizations": False,
    "llm_document_description": "Describes an AIA process for NHS data access.",
    "published_on": "2022-02-07",
    "document_url": "https://www.adalovelaceinstitute.org/report/aia/",
    "pdf_url": "https://www.adalovelaceinstitute.org/wp-content/uploads/aia.pdf",
    "overton_policy_document_series": "Publication",
    "languages": ["eng"],
    "topics": ["Artificial intelligence"],
    "dont_show_pdf": "false",
    "cites": {
        "scholarly": [{"doi": "10.1007/s13347-017-0263-5",
                       "title": "Algorithmic Accountability and Public Reason",
                       "journal": "Philosophy & Technology"}],
        "policy": [{"overton_id": "govuk-1", "title": "Data saves lives"}],
    },
    "highlights": [
        {"type": "text", "text": "an  algorithmic impact\nassessment", "page": "4",
         "pdf_url": "https://www.adalovelaceinstitute.org/wp-content/uploads/aia.pdf"},
        {"type": "references", "text": "Binns, R. 2017. Algorithmic Accountability and Public Reason.",
         "doi": "10.1007/s13347-017-0263-5", "page": "108",
         "context": [{"text": "Accountability requires justification (Binns 2017).", "page": "19"}]},
    ],
}

ARTICLE = {
    "title": "Algorithmic Accountability and Public Reason",
    "doi": "10.1007/s13347-017-0263-5",
    "journal": "Philosophy & Technology",
    "published_on": "2017-05-24T00:00:00+00:00",
    "authors": ["Reuben Binns"],
    "citations": 2,
    "last_cited": "2026-10-07",
    "cited_by_documents": [
        {"policy_document_id": "a-1", "document_title": "Older report", "source_title": "Ada",
         "country": "UK", "type": "think tank", "published_on": "2019-01-01",
         "cited_by_child_pdfs": {"x": {"pdf_url": "https://a/1.pdf", "on_pages": [19, 108]}}},
        {"policy_document_id": "b-2", "document_title": "Newer report", "source_title": "CEPAL",
         "country": "IGO", "type": "igo", "published_on": "2024-03-01", "cited_by_child_pdfs": {}},
        {"policy_document_id": "c-3", "document_title": "Undated", "source_title": "D&S",
         "country": "USA", "published_on": "an unknown date"},
    ],
}


def _page(results, total=None, description="Documents matching"):
    return {"query": {"total_results": total if total is not None else len(results), "pages": 1,
                      "current_page": 1, "description": description,
                      "next_page_url": f"https://app.overton.io/documents.php?api_key={KEY}&page=2"},
            "facets": [], "results": results}


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, float]] = []

    async def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {}), time.monotonic()))
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    async def post(self, url, params=None, data=None, timeout=None):
        self.calls.append((url, {**dict(params or {}), **{f"form:{k}": v for k, v in (data or {}).items()}},
                           time.monotonic()))
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(config, "overton_api_key", KEY)
    monkeypatch.setattr(overton, "_MIN_INTERVAL", 0.05)
    monkeypatch.setattr(overton, "_last_call", 0.0)
    for c in (overton._cache, overton._by_url, overton._uptake):
        c.clear()
    yield
    for c in (overton._cache, overton._by_url, overton._uptake):
        c.clear()


# ── client ───────────────────────────────────────────────────────────────

def test_normalize_doi_and_redact():
    assert overton.normalize_doi("https://doi.org/10.1007/S13347-017-0263-5") == "10.1007/s13347-017-0263-5"
    assert overton.normalize_doi("doi: 10.1/X") == "10.1/x"
    assert KEY not in overton.redact(f"https://app.overton.io/x.php?api_key={KEY}&page=2")
    assert "api_key=***" in overton.redact("documents.php?api_key=other&x=1")


async def test_search_documents_maps_filters_and_parses():
    client = FakeClient([(200, _page([DOC], total=62))])
    found = await overton.search_documents(
        "algorithmic accountability", country="UK", source_type="think tank",
        start_year=2020, end_year=2023, client=client,
    )
    url, params, _ = client.calls[0]
    assert url.endswith("/documents.php")
    assert params["source_country"] == "UK" and params["source_type"] == "think tank"
    assert params["published_after"] == "2020-01-01"
    assert params["published_before"] == "2024-01-01"  # end_year is inclusive
    assert params["api_key"] == KEY and params["format"] == "json"
    assert "region" not in params and "page" not in params
    assert found.total == 62
    d = found.documents[0]
    assert d.source_title == "Ada Lovelace Institute" and d.country == "UK"
    assert d.overton_url.startswith("https://")
    assert d.mentions[0].text == "an algorithmic impact assessment" and d.mentions[0].page == "4"
    assert d.mentions[0].doi is None
    assert d.mentions[1].doi == "10.1007/s13347-017-0263-5"
    assert d.mentions[1].contexts == [("Accountability requires justification (Binns 2017).", "19")]
    assert d.scholarly_refs[0].journal == "Philosophy & Technology"
    # Remembered for fetch_document, under either URL, scheme-insensitively.
    assert overton.lookup_url("http://www.adalovelaceinstitute.org/wp-content/uploads/aia.pdf") is d
    assert overton.lookup_url("https://www.adalovelaceinstitute.org/report/aia") is d


async def test_hidden_pdf_is_not_offered():
    client = FakeClient([(200, _page([{**DOC, "dont_show_pdf": "true"}]))])
    found = await overton.search_documents("x", client=client)
    assert found.documents[0].pdf_url == ""
    assert found.documents[0].read_url == DOC["document_url"]


async def test_calls_are_cached_and_spaced():
    client = FakeClient([(200, _page([DOC])), (200, _page([]))])
    await overton.search_documents("a", client=client)
    await overton.search_documents("a", client=client)  # cache hit
    await overton.search_documents("b", client=client)
    assert len(client.calls) == 2
    assert client.calls[1][2] - client.calls[0][2] >= 0.045


async def test_rate_limit_backs_off_once_then_reports(monkeypatch):
    sleeps: list[float] = []
    real_sleep = overton.asyncio.sleep

    async def fake_sleep(s):
        sleeps.append(s)
        await real_sleep(0)

    monkeypatch.setattr(overton.asyncio, "sleep", fake_sleep)
    client = FakeClient([(429, {}), (200, _page([DOC]))])
    found = await overton.search_documents("x", client=client)
    assert len(found.documents) == 1 and 5 in sleeps

    client = FakeClient([(429, {}), (429, {})])
    with pytest.raises(overton.OvertonError, match="rate limit"):
        await overton.search_documents("y", client=client)


async def test_bad_key_and_unconfigured(monkeypatch):
    client = FakeClient([(401, {"error": "Invalid API key supplied"})])
    with pytest.raises(overton.OvertonError, match="rejected the API key"):
        await overton.search_documents("x", client=client)
    monkeypatch.setattr(config, "overton_api_key", "")
    assert not overton.available()
    with pytest.raises(overton.OvertonError, match="not configured"):
        await overton.search_documents("x", client=client)
    assert await overton.uptake_line_or_none("10.1/x") is None


async def test_policy_uptake_and_line():
    client = FakeClient([(200, _page({"results": [ARTICLE]}))])
    art = await overton.policy_uptake("https://doi.org/10.1007/S13347-017-0263-5", client=client)
    assert client.calls[0][1]["dois"] == "10.1007/s13347-017-0263-5"
    assert art.policy_citations == 2 and art.year == "2017"
    # Newest first; a malformed date is blanked, not shown as text.
    assert [d.title for d in art.cited_by] == ["Newer report", "Older report", "Undated"]
    assert art.cited_by[2].published_on == ""
    assert art.cited_by[1].pages == [19, 108]
    line = overton.uptake_line(art, "10.1007/s13347-017-0263-5")
    assert "cited by 2 policy documents" in line
    assert "p. 19, 108" in line
    assert 'search_policy(cites_doi="10.1007/s13347-017-0263-5")' in line
    assert "no policy documents" in overton.uptake_line(None, "10.1/x")


async def test_batch_uptake_uses_one_id_set_per_50_and_caches_misses(monkeypatch):
    monkeypatch.setattr(overton, "_BATCH_SIZE", 2)
    other = {**ARTICLE, "doi": "10.1/B", "citations": 7, "cited_by_documents": []}
    client = FakeClient([
        (200, {"set": "set:1:aaa"}),
        (200, _page({"results": [ARTICLE, other]})),
        (200, {"set": "set:1:bbb"}),
        (200, _page({"results": []})),
    ])
    dois = ["https://doi.org/10.1007/S13347-017-0263-5", "10.1/b", "10.1/c", "10.1/b", "not-a-doi"]
    res = await overton.batch_uptake(dois, client=client)
    assert set(res) == {"10.1007/s13347-017-0263-5", "10.1/b", "10.1/c"}
    assert res["10.1/b"].policy_citations == 7 and res["10.1/c"] is None
    post, get = client.calls[0], client.calls[1]
    assert post[0].endswith("/generate_id_set.php")
    assert post[1]["form:dois"] == "10.1007/s13347-017-0263-5\n10.1/b"
    assert get[0].endswith("/articles.php") and get[1]["dois"] == "set:1:aaa"
    assert client.calls[3][1]["dois"] == "set:1:bbb"
    # Everything is now cached, misses included: no further calls.
    assert await overton.policy_uptake("10.1/c", client=client) is None
    assert (await overton.policy_uptake("10.1/b", client=client)).policy_citations == 7
    await overton.batch_uptake(dois, client=client)
    assert len(client.calls) == 4


async def test_batch_counts_gives_up_quietly(monkeypatch):
    async def slow(dois, client=None):
        await overton.asyncio.sleep(1)
        return {}
    monkeypatch.setattr(overton, "batch_uptake", slow)
    assert await overton.batch_counts(["10.1/a"], timeout=0.01) == {}

    async def broken(dois, client=None):
        raise overton.OvertonError("Overton rate limit reached")
    monkeypatch.setattr(overton, "batch_uptake", broken)
    assert await overton.batch_counts(["10.1/a"]) == {}

    async def fine(dois, client=None):
        return {"10.1/a": overton._parse_article(ARTICLE), "10.1/b": None}
    monkeypatch.setattr(overton, "batch_uptake", fine)
    assert await overton.batch_counts(["10.1/a", "10.1/b"]) == {"10.1/a": 2, "10.1/b": 0}


async def test_citation_list_shows_policy_counts():
    from academic_mcp import server
    from academic_mcp.core.types import CitationsResult, CitationWorkItem

    result = CitationsResult(doi="10.9/seed", direction="citations", total=2, items=[
        CitationWorkItem(title="Used in policy", doi="10.1/A", cited_by_count=3),
        CitationWorkItem(title="Not used", doi="10.1/b", cited_by_count=1),
    ])
    text = server._format_citations_result(result, {"10.1/a": 12, "10.1/b": 0})
    assert "Policy: cited by 12 policy document(s) (Overton)" in text
    assert text.count("Policy: cited by") == 1


# ── search_policy tool ───────────────────────────────────────────────────

async def test_search_policy_cites_doi_shows_citing_passage(monkeypatch):
    from academic_mcp import server

    found = overton.SearchPage(total=1, pages=1, page=1, description="Documents citing the given DOI(s)",
                               documents=[overton._parse_document(DOC)])
    search = AsyncMock(return_value=found)
    monkeypatch.setattr(overton, "search_documents", search)
    out = await server._handle_search_policy({"cites_doi": "10.1007/s13347-017-0263-5"})
    text = out[0].text
    assert "Cites it (p. 19): “Accountability requires justification (Binns 2017).”" in text
    assert 'fetch_document(url="https://www.adalovelaceinstitute.org/wp-content/uploads/aia.pdf", ' \
           'policy_document_id="adalovelace-d335")' in text
    assert "Ada Lovelace Institute (think tank, UK) · 2022-02-07" in text
    assert "This page by country: UK 1" in text
    assert KEY not in text


async def test_search_policy_detail_flags_zotero_refs(monkeypatch):
    from academic_mcp import server, zotero

    monkeypatch.setattr(overton, "get_document", AsyncMock(return_value=overton._parse_document(DOC)))
    monkeypatch.setattr(zotero, "get_doi_index", AsyncMock(return_value={"10.1007/s13347-017-0263-5": "K"}))
    out = await server._handle_search_policy({"policy_document_id": "adalovelace-d335"})
    text = out[0].text
    assert "SCHOLARLY WORKS IT CITES — 1 (1 already in your Zotero library" in text
    assert "★ Algorithmic Accountability and Public Reason" in text
    assert 'search_policy(policy_document_id="govuk-1")' in text


async def test_search_policy_errors_cleanly(monkeypatch):
    from academic_mcp import server

    monkeypatch.setattr(overton, "search_documents",
                        AsyncMock(side_effect=overton.OvertonError("Overton rate limit reached")))
    out = await server._handle_search_policy({"query": "x"})
    assert out.is_error and "rate limit" in out.content[0].text
    out = await server._handle_search_policy({})
    assert out.is_error


async def test_tool_hidden_without_key(monkeypatch):
    from academic_mcp import server

    assert "search_policy" in {t.name for t in await server.list_tools()}
    monkeypatch.setattr(config, "overton_api_key", "")
    assert "search_policy" not in {t.name for t in await server.list_tools()}


# ── fetch_document + Zotero ──────────────────────────────────────────────

async def test_overton_record_requires_matching_site(monkeypatch):
    from academic_mcp.core import documents

    monkeypatch.setattr(overton, "get_document", AsyncMock(return_value=overton._parse_document(DOC)))
    rec, warn = await documents._overton_record(
        "https://adalovelaceinstitute.org/wp-content/uploads/other.pdf", "adalovelace-d335")
    assert rec is not None and not warn
    rec, warn = await documents._overton_record("https://evil.example/x.pdf", "adalovelace-d335")
    assert rec is None and "not applied" in warn


async def test_policy_document_saved_as_report(monkeypatch, tmp_path):
    from academic_mcp import zotero, zotero_import, zotero_sqlite
    from academic_mcp.core import documents
    from academic_mcp.text_cache import CachedArticle

    monkeypatch.setattr(config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(zotero_sqlite, "resolve_reference", AsyncMock(return_value=(None, "")))
    monkeypatch.setattr(zotero.zot_config, "local_enabled", True, raising=False)
    create = AsyncMock(return_value=("NEWK1234", "", 200))
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr(zotero_import, "_create_zotero_item", create)
    monkeypatch.setattr(zotero_import, "_attach_pdf_to_item", attach)
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    cached = CachedArticle(doi="url:0", text="t", source="document_url:pdf", pdf_path=str(pdf),
                           metadata={"url": DOC["pdf_url"], "document_kind": "pdf", "title": "untitled.pdf"})
    cached = documents.apply_overton(cached, overton._parse_document(DOC))
    assert cached.metadata["title"] == DOC["title"]
    message = await documents.save_to_zotero(cached)
    assert "report item NEWK1234" in message
    payload = create.await_args.args[0]
    assert payload["itemType"] == "report"
    assert payload["institution"] == "Ada Lovelace Institute"
    assert payload["date"] == "2022-02-07" and payload["place"] == "UK"
    assert payload["extra"] == "Overton: adalovelace-d335"
    assert "reportType" not in payload  # "Publication" is Overton's default, not a type
    assert {"creatorType": "author", "firstName": "Lara", "lastName": "Groves"} in payload["creators"]
    assert {"tag": "policy-document"} in payload["tags"]
    attach.assert_awaited_once()
