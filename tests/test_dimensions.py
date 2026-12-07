"""Dimensions: client, search_papers fusion and prior, merged citation graph,
search_publication_text, and the chapter → whole-book fallback in fetch."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import apis, dimensions  # noqa: E402
from academic_mcp.config import config  # noqa: E402
from academic_mcp.core import citations, search as core_search  # noqa: E402
from academic_mcp.core import fetch as core_fetch  # noqa: E402
from academic_mcp.core.types import CitationWorkItem, SearchHit  # noqa: E402

# Captured at import, before conftest's autouse fixture stubs it per test.
_REAL_VOLUME_ISBNS = core_fetch._volume_isbns

KEY = "dim-test-key"

PUB = {
    "id": "pub.1146502282", "doi": "10.1017/glj.2022.18",
    "title": "Adtech and Real-Time Bidding under European Data Protection Law",
    "authors": [{"first_name": "Michael", "last_name": "Veale"},
                {"first_name": "Frederik", "last_name": "Zuiderveen Borgesius"}],
    "year": 2022, "type": "article", "journal": {"id": "jour.1", "title": "German Law Journal"},
    "abstract": "This article examines real-time bidding.", "times_cited": 63, "recent_citations": 24,
    "field_citation_ratio": 102.32, "open_access": ["oa_all", "gold"], "retracted": "false",
    "linkout": "https://www.cambridge.org/x.pdf", "score": 41.2,
}
CHAPTER = {
    "id": "pub.1130210457", "doi": "10.1007/978-3-030-50585-1_2",
    "title": "Supporting Human Autonomy in AI Systems", "year": 2020, "type": "chapter",
    "book_title": "Ethics of Digital Well-Being", "book_doi": "10.1007/978-3-030-50585-1",
    "isbn": ["978-3-030-50584-4", "978-3-030-50585-1"], "journal": {"title": "Philosophical Studies Series"},
    "times_cited": 170, "field_citation_ratio": 36.51, "open_access": ["hybrid", "oa_all"], "retracted": "false",
}


def _page(pubs, total=None, **extra):
    return {"_stats": {"total_count": total if total is not None else len(pubs)}, "publications": pubs, **extra}


class FakeClient:
    """Answers /auth with a token and /dsl/v2 from a queue; records the DSL sent."""

    def __init__(self, responses, token="tok-1"):
        self.responses = list(responses)
        self.dsl: list[str] = []
        self.auths = 0
        self.token = token
        self.headers: list[dict] = []

    async def post(self, url, json=None, content=None, headers=None, timeout=None):
        if url.endswith("/auth"):
            self.auths += 1
            assert json == {"key": KEY}
            return httpx.Response(200, json={"token": f"{self.token}-{self.auths}"},
                                  request=httpx.Request("POST", url))
        self.dsl.append(content.decode())
        self.headers.append(dict(headers or {}))
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(config, "dimensions_api_key", KEY)
    monkeypatch.setattr(dimensions, "_token", None)
    monkeypatch.setattr(dimensions, "_calls", type(dimensions._calls)())
    dimensions._cache.clear()
    dimensions._by_doi.clear()
    yield
    dimensions._cache.clear()
    dimensions._by_doi.clear()


# ── query building ───────────────────────────────────────────────────────

def test_keyword_terms_escape_and_keep_phrases():
    assert dimensions.keyword_terms('"dark patterns" cookie-banners (GDPR) the of') == [
        '"dark patterns"', "cookie\\-banners", "GDPR"]
    # Stopwords and the user's bare operators are dropped; terms are ANDed.
    assert dimensions.keyword_expression("a AND bidding OR the consent") == "bidding AND consent"
    assert dimensions.split_author_terms('author:Veale adtech author:"Frederik Zuiderveen"') == (
        "adtech", ["Veale", "Frederik Zuiderveen"])


def test_raw_expression_checks_and_dsl_string():
    assert dimensions.raw_expression(' "cookie banner"~15  AND gdpr ') == '"cookie banner"~15 AND gdpr'
    with pytest.raises(dimensions.DimensionsError, match="quotes"):
        dimensions.raw_expression('"unbalanced')
    with pytest.raises(dimensions.DimensionsError, match="brackets"):
        dimensions.raw_expression("(a OR b")
    assert dimensions.dsl_string('"a b"~3 c\\-d') == '"\\"a b\\"~3 c\\\\-d"'


def test_parse_pub_and_metrics_line():
    p = dimensions.parse_pub(PUB)
    assert p.authors == ["Michael Veale", "Frederik Zuiderveen Borgesius"]
    assert p.venue == "German Law Journal" and p.is_oa and not p.retracted
    assert p.metrics_line() == "cited 63 (24 in the last 2 years) · FCR 102.32"
    c = dimensions.parse_pub(CHAPTER)
    assert c.crossref_type == "book-chapter" and c.book_doi.endswith("50585-1")
    assert dimensions.parse_pub({"id": "x", "retracted": "true"}).retracted


# ── transport ────────────────────────────────────────────────────────────

async def test_token_reused_cached_and_refreshed_on_401():
    client = FakeClient([(200, _page([PUB])), (401, {}), (200, _page([]))])
    await dimensions.query("search publications return publications", client=client)
    assert client.headers[0]["Authorization"] == "JWT tok-1-1"
    # Same DSL again: from the cache, no request.
    await dimensions.query("search publications return publications", client=client)
    assert len(client.dsl) == 1
    # An expired token is renewed once.
    await dimensions.query("search publications return publications limit 2", client=client)
    assert client.auths == 2 and client.headers[-1]["Authorization"] == "JWT tok-1-2"


async def test_query_error_is_reported_without_key():
    body = {"errors": {"query": {"details": ["no viable alternative at input 'foo (bar'"]}}}
    client = FakeClient([(400, body)])
    with pytest.raises(dimensions.DimensionsError) as exc:
        await dimensions.query("bad", client=client)
    assert "no viable alternative" in str(exc.value) and KEY not in str(exc.value)


async def test_not_configured():
    config.dimensions_api_key = ""
    assert not dimensions.available()
    with pytest.raises(dimensions.DimensionsError, match="not configured"):
        await dimensions.query("x")


# ── operations ───────────────────────────────────────────────────────────

async def test_search_builds_dsl_with_filters_and_years():
    client = FakeClient([(200, _page([PUB], total=225, year=[{"id": 2022, "count": 35}, {"id": 2024, "count": 31}]))])
    page = await dimensions.search(
        dimensions.raw_expression('"agonistic machine learning"'), index="full_text", limit=5,
        start_year=2018, end_year=2024, types=["article", "bogus"], cites_id="pub.1", by_year=True,
        client=client,
    )
    dsl = client.dsl[0]
    assert dsl.startswith('search publications in full_data for "\\"agonistic machine learning\\""')
    assert 'where year >= 2018 and year <= 2024 and type in ["article"] and reference_ids in ["pub.1"]' in dsl
    assert "+score]" in dsl and "limit 5" in dsl and dsl.endswith("return year limit 60")
    assert page.total == 225 and page.by_year == [(2024, 31), (2022, 35)]
    assert page.pubs[0].fcr == 102.32


async def test_search_keywords_widens_to_or_and_filters_author():
    narrow = _page([], total=0)
    wide = _page([PUB, {**PUB, "id": "pub.2", "doi": "10.1/other", "authors": [{"last_name": "Smith"}]}])
    client = FakeClient([(200, narrow), (200, wide)])
    page = await dimensions.search_keywords("author:Veale adtech real-time bidding", limit=5, client=client)
    assert " AND " in client.dsl[0] and " OR " in client.dsl[1]
    assert [p.id for p in page.pubs] == ["pub.1146502282"]


async def test_by_dois_batches_and_caches_misses():
    client = FakeClient([(200, _page([PUB]))])
    found = await dimensions.by_dois(["https://doi.org/10.1017/GLJ.2022.18", "10.9/missing"], client=client)
    assert list(found) == ["10.1017/glj.2022.18"]
    assert 'doi in ["10.1017/glj.2022.18", "10.9/missing"]' in client.dsl[0]
    again = await dimensions.by_dois(["10.9/missing", "10.1017/glj.2022.18"], client=client)
    assert len(client.dsl) == 1 and list(again) == ["10.1017/glj.2022.18"]


async def test_citing_full_text_and_references():
    client = FakeClient([
        (200, _page([PUB])),                                       # seed lookup
        (200, _page([CHAPTER], total=37)),                         # citers
        (200, _page([{"id": PUB["id"], "reference_ids": ["pub.a", "pub.b"]}])),
        (200, _page([CHAPTER], total=2)),
    ])
    seed, page = await dimensions.citing("10.1017/glj.2022.18", keywords='"Article 22" AND consent',
                                         in_full_text=True, raw=True, client=client)
    assert seed.id == PUB["id"] and page.total == 37
    assert client.dsl[1].startswith('search publications in full_data for "\\"Article 22\\" AND consent"')
    assert f'reference_ids in ["{PUB["id"]}"]' in client.dsl[1] and "sort by times_cited desc" in client.dsl[1]
    _, refs = await dimensions.references("10.1017/glj.2022.18", client=client)
    assert 'id in ["pub.a", "pub.b"]' in client.dsl[3] and refs.pubs[0].type == "chapter"


async def test_similar_requires_a_passage():
    with pytest.raises(dimensions.DimensionsError, match="passage"):
        await dimensions.similar("too short")


# ── search_papers: fusion, metrics, prior ────────────────────────────────

def _hit(title, doi, sim, *, src="openalex", year=2019, **kw):
    return SearchHit(title=title, doi=doi, year=year, found_in=[src], semantic_similarity=sim, **kw)


def test_dimensions_adjust_scale():
    w = 0.03
    assert core_search.dimensions_adjust(_hit("a", "10.1/a", 0.5, fcr=100.0, dimensions_id="p"), w) == 0.03
    assert core_search.dimensions_adjust(_hit("a", "10.1/a", 0.5, fcr=1.0, dimensions_id="p"), w) == pytest.approx(0.0045, abs=1e-4)
    assert core_search.dimensions_adjust(_hit("a", "10.1/a", 0.5, fcr=9.0, dimensions_id="p"), w) == pytest.approx(0.015, abs=1e-3)
    # New work without an FCR yet: treated as field average, not zero.
    import time
    new = _hit("a", "10.1/a", 0.5, year=time.localtime().tm_year, dimensions_id="p")
    assert core_search.dimensions_adjust(new, w) == pytest.approx(0.0045, abs=1e-4)
    assert core_search.dimensions_adjust(_hit("a", "10.1/a", 0.5, dimensions_id="p", retracted=True), w) == -0.25
    assert core_search.dimensions_adjust(_hit("a", "10.1/a", 0.5), w) == 0.0  # not looked up


def test_prior_scale_follows_reranker_spread():
    # Cohere-like: top ten within 0.06 → bonus at most 0.15 × 0.06.
    tight = [_hit(str(i), f"10.1/{i}", 0.977 - i * 0.0066) for i in range(12)]
    assert core_search.prior_scale(tight, 0.15) == pytest.approx(0.15 * 0.0594, rel=1e-3)
    wide = [_hit(str(i), f"10.1/{i}", 0.7 - i * 0.03) for i in range(12)]
    assert core_search.prior_scale(wide, 0.15) == pytest.approx(0.15 * 0.27, rel=1e-3)
    assert core_search.prior_scale(tight[:1], 0.15) == 0.0
    assert core_search.prior_scale(tight, 0.0) == 0.0


def test_prior_reorders_near_ties_not_clear_gaps(monkeypatch):
    monkeypatch.setattr(config, "dimensions_rank_weight", 0.15)
    # A Cohere-like band: 0.977 … 0.913 (spread 0.064 → max bonus ≈ 0.0096).
    filler = [_hit(f"F{i}", f"10.9/{i}", 0.93 - i * 0.003) for i in range(6)]
    a = _hit("A", "10.1/a", 0.960, fcr=0.5, dimensions_id="p1")
    b = _hit("B", "10.1/b", 0.955, fcr=150.0, dimensions_id="p2")   # near-tie with A: overtakes
    top = _hit("T", "10.1/t", 0.977, fcr=0.2, dimensions_id="p0")   # clearly better: stays first
    d = _hit("D", "10.1/d", 0.990, dimensions_id="p4", retracted=True)
    out = core_search.apply_dimensions_prior([d, top, a, b, *filler])
    assert [h.title for h in out][:3] == ["T", "B", "A"] and out[-1] is d


async def test_search_papers_merges_dimensions_and_enriches(monkeypatch):
    from academic_mcp import lexical_index, zotero
    from academic_mcp.core import background

    for k, v in {"semantic_default_on": False, "prewarm_enabled": False, "reranker_primary": "none",
                 "reranker_fallback": "none", "primo_domain": "", "primo_vid": "", "search_cache_ttl": 0,
                 "dimensions_rank_weight": 0.15}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(lexical_index, "available", lambda: False)
    monkeypatch.setattr(background, "prewarm_articles", lambda hits: None)
    monkeypatch.setattr(zotero, "search_zotero", AsyncMock(return_value=[]))
    monkeypatch.setattr(zotero, "get_doi_index", AsyncMock(return_value={}))
    monkeypatch.setattr(apis, "s2_search", AsyncMock(return_value={"data": []}))
    monkeypatch.setattr(core_search, "add_isbns", AsyncMock())

    async def oa(query, **kw):
        return {"results": [
            {"id": "https://openalex.org/W1", "title": PUB["title"], "doi": "https://doi.org/10.1017/glj.2022.18",
             "publication_year": 2022, "authorships": [], "cited_by_count": 120, "primary_location": {}},
            {"id": "https://openalex.org/W2", "title": "A retracted study", "doi": "https://doi.org/10.5/retr",
             "publication_year": 2020, "authorships": [], "primary_location": {}},
        ]}

    monkeypatch.setattr(apis, "openalex_search", oa)
    monkeypatch.setattr(dimensions, "search_keywords", AsyncMock(return_value=dimensions.SearchPage(
        total=2, pubs=[dimensions.parse_pub(PUB), dimensions.parse_pub(CHAPTER)])))
    by_dois = AsyncMock(return_value={"10.5/retr": dimensions.parse_pub(
        {"id": "pub.9", "doi": "10.5/retr", "retracted": "true", "type": "article"})})
    monkeypatch.setattr(dimensions, "by_dois", by_dois)

    diag: dict = {}
    hits = await core_search.search_papers("adtech real-time bidding", limit=5, diagnostics=diag)
    assert diag["counts"]["dimensions"] == 2
    glj = next(h for h in hits if h.doi and h.doi.endswith("glj.2022.18"))
    assert glj.found_in == ["openalex", "dimensions"] and glj.fcr == 102.32 and glj.dimensions_id
    chap = next(h for h in hits if h.dimensions_id == "pub.1130210457")
    assert chap.work_type == "book-chapter" and chap.isbns == ["9783030505844", "9783030505851"]
    assert chap.container_title == "Ethics of Digital Well-Being"
    # Only the DOI Dimensions did not return itself is looked up, and it is retracted.
    assert [d.lower().rsplit("doi.org/", 1)[-1] for d in by_dois.await_args.args[0]] == ["10.5/retr"]
    retr = next(h for h in hits if h.doi and h.doi.endswith("retr"))
    assert retr.retracted and hits[-1] is retr


async def test_search_papers_survives_dimensions_failure(monkeypatch):
    from academic_mcp import lexical_index, zotero
    from academic_mcp.core import background

    for k, v in {"semantic_default_on": False, "prewarm_enabled": False, "reranker_primary": "none",
                 "reranker_fallback": "none", "primo_domain": "", "primo_vid": "", "search_cache_ttl": 0}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(lexical_index, "available", lambda: False)
    monkeypatch.setattr(background, "prewarm_articles", lambda hits: None)
    monkeypatch.setattr(zotero, "get_doi_index", AsyncMock(return_value={}))
    monkeypatch.setattr(zotero, "search_zotero", AsyncMock(return_value=[]))
    monkeypatch.setattr(apis, "s2_search", AsyncMock(return_value={"data": []}))
    monkeypatch.setattr(apis, "openalex_search", AsyncMock(return_value={"results": [
        {"id": "W1", "title": "Only OpenAlex", "doi": "10.1/x", "publication_year": 2020,
         "authorships": [], "primary_location": {}}]}))
    monkeypatch.setattr(core_search, "add_isbns", AsyncMock())
    monkeypatch.setattr(dimensions, "search_keywords", AsyncMock(side_effect=dimensions.DimensionsError("down")))
    monkeypatch.setattr(dimensions, "by_dois", AsyncMock(side_effect=dimensions.DimensionsError("down")))
    diag: dict = {}
    hits = await core_search.search_papers("x", diagnostics=diag)
    assert [h.title for h in hits] == ["Only OpenAlex"] and diag["counts"]["dimensions"] == -1


# ── citation graph ───────────────────────────────────────────────────────

def _item(title, doi, cites, src, year=2023, **kw):
    return CitationWorkItem(title=title, doi=doi, cited_by_count=cites, sources=[src], year=year, **kw)


def test_merge_graph_items_union_dedup_and_order():
    oa = [_item("Paper One", "10.1/one", 10, "openalex", openalex_id="W1"),
          _item("A Preprint Version of the Same Work", "10.2139/ssrn.123", 2, "openalex")]
    dims = [_item("Paper One", "10.1/ONE", 14, "dimensions", fcr=3.0),
            _item("A Preprint Version of the Same Work", "10.5/published", 5, "dimensions"),
            _item("A Book Chapter", "10.1007/ch", 30, "dimensions", work_type="book-chapter")]
    out = citations.merge_graph_items(oa, dims)
    assert [i.title for i in out] == ["A Book Chapter", "Paper One", "A Preprint Version of the Same Work"]
    one = out[1]
    assert one.sources == ["openalex", "dimensions"] and one.cited_by_count == 14
    assert one.openalex_id == "W1" and one.fcr == 3.0
    # Preprint and published version are one row, shown under the published DOI.
    assert out[2].doi == "10.5/published" and out[2].sources == ["openalex", "dimensions"]
    # Inputs are not mutated.
    assert oa[0].sources == ["openalex"]


def test_merge_keeps_same_title_different_works_apart():
    oa = [_item("Introduction", "10.1/a", 1, "openalex", year=2010)]
    dims = [_item("Introduction", "10.9/b", 1, "dimensions", year=2020)]
    assert len(citations.merge_graph_items(oa, dims)) == 2


async def test_get_citations_merges_and_full_text_skips_openalex(monkeypatch):
    monkeypatch.setattr(citations, "_zot_index", AsyncMock(return_value=set()))
    oa = AsyncMock(return_value={"results": [
        {"id": "https://openalex.org/W1", "title": "Shared", "doi": "https://doi.org/10.1/s",
         "publication_year": 2023, "cited_by_count": 4, "authorships": [], "primary_location": {}}],
        "meta": {"count": 92}})
    monkeypatch.setattr(apis, "openalex_citations", oa)
    seed = dimensions.parse_pub(PUB)
    citing = AsyncMock(return_value=(seed, dimensions.SearchPage(total=63, pubs=[
        dimensions.parse_pub({"id": "p1", "doi": "10.1/s", "title": "Shared", "year": 2023, "times_cited": 6}),
        dimensions.parse_pub(CHAPTER)])))
    monkeypatch.setattr(dimensions, "citing", citing)

    res = await citations.get_citations("10.1017/glj.2022.18", limit=10, exclude_dois=["10.9/seen"])
    assert res.totals == {"openalex": 92, "dimensions": 63} and res.total == 92
    assert [i.title for i in res.items] == [CHAPTER["title"], "Shared"]
    assert res.items[1].sources == ["openalex", "dimensions"] and res.items[1].cited_by_count == 6
    assert res.items[0].isbns == ["9783030505844", "9783030505851"]

    oa.reset_mock()
    res = await citations.get_citations("10.1017/glj.2022.18", keywords='"Article 22"', keywords_in="full_text")
    oa.assert_not_awaited()
    assert citing.await_args.kwargs["in_full_text"] and citing.await_args.kwargs["raw"]
    assert res.totals == {"dimensions": 63}


async def test_get_citations_openalex_down_dimensions_up(monkeypatch):
    monkeypatch.setattr(citations, "_zot_index", AsyncMock(return_value=set()))
    monkeypatch.setattr(apis, "openalex_citations", AsyncMock(side_effect=RuntimeError("503")))
    monkeypatch.setattr(dimensions, "citing", AsyncMock(return_value=(
        dimensions.parse_pub(PUB), dimensions.SearchPage(total=1, pubs=[dimensions.parse_pub(CHAPTER)]))))
    res = await citations.get_citations("10.1017/glj.2022.18")
    assert res.error is None and len(res.items) == 1 and any("OpenAlex" in n for n in res.notes)


async def test_get_citations_without_dimensions_is_openalex_only(monkeypatch):
    config.dimensions_api_key = ""
    monkeypatch.setattr(citations, "_zot_index", AsyncMock(return_value=set()))
    monkeypatch.setattr(apis, "openalex_citations", AsyncMock(return_value={"results": [], "meta": {"count": 0}}))
    monkeypatch.setattr(dimensions, "citing", AsyncMock(side_effect=AssertionError("must not call")))
    res = await citations.get_citations("10.1/x")
    assert res.totals == {"openalex": 0} and not res.notes


# ── server output ────────────────────────────────────────────────────────

async def test_search_publication_text_output(monkeypatch):
    from academic_mcp import server, zotero

    monkeypatch.setattr(zotero, "get_doi_index", AsyncMock(return_value={"10.1017/glj.2022.18"}))
    preprint = {**PUB, "id": "pub.pre", "doi": "10.2139/ssrn.3907008", "type": "preprint"}
    search = AsyncMock(return_value=dimensions.SearchPage(total=37, pubs=[
        dimensions.parse_pub(preprint), dimensions.parse_pub(PUB)], by_year=[(2024, 3)]))
    monkeypatch.setattr(dimensions, "search", search)
    monkeypatch.setattr(dimensions, "lookup_doi", AsyncMock(return_value=dimensions.parse_pub(PUB)))
    out = (await server._handle_search_publication_text(
        {"query": '"real-time bidding"~5', "cites_doi": "10.1/seed", "by_year": True}))[0].text
    assert "37 in all" in out and "1 preprint duplicate(s) folded" in out and "Per year: 2024: 3" in out
    assert "★ IN ZOTERO" in out and "FCR 102.32" in out and "search_in_article" in out
    assert out.count("Adtech and Real-Time Bidding") == 1 and "10.1017/glj.2022.18" in out
    assert search.await_args.kwargs["cites_id"] == PUB["id"]


async def test_search_publication_text_reports_syntax_errors():
    from academic_mcp import server
    out = (await server._handle_search_publication_text({"query": '"open'}))[0].text
    assert "Unbalanced double quotes" in out and '"words near each other"~10' in out


async def test_tool_hidden_without_key():
    from academic_mcp import server
    config.dimensions_api_key = ""
    assert "search_publication_text" not in {t.name for t in await server.list_tools()}
    config.dimensions_api_key = KEY
    assert "search_publication_text" in {t.name for t in await server.list_tools()}


# ── chapter → whole book ─────────────────────────────────────────────────

async def test_failed_chapter_falls_back_to_whole_book(monkeypatch):
    from academic_mcp.core import fetch
    from academic_mcp.core.types import ArticleId, FetchedArticle

    monkeypatch.setattr(fetch, "_fetch_article", AsyncMock(return_value=FetchedArticle(
        doi="10.1007/978-3-030-50585-1_2", error="Full text unavailable", source="")))
    monkeypatch.setattr(fetch, "_volume_isbns", AsyncMock(return_value=(
        ["9783030505844", "9783030505851"], {"title": "Supporting Human Autonomy", "pages": "31-54"})))
    tried: list[str] = []

    async def by_isbn(isbn, *a, **kw):
        tried.append(isbn)
        if isbn == "9783030505844":
            return FetchedArticle(doi=f"isbn:{isbn}", error="Could not retrieve the book", source="")
        return FetchedArticle(doi=f"isbn:{isbn}", text="whole book", source="oapen", word_count=90000)

    monkeypatch.setattr(fetch, "_fetch_by_isbn", by_isbn)
    monkeypatch.setattr(fetch.text_cache, "get_cached", lambda key: None)
    result = await fetch.fetch_article(ArticleId(doi="10.1007/978-3-030-50585-1_2"))
    assert tried == ["9783030505844", "9783030505851"]
    assert not result.error and result.doi == "isbn:9783030505851"
    assert result.metadata["whole_volume"] and result.metadata["part_doi"] == "10.1007/978-3-030-50585-1_2"
    assert any("printed pages 31-54" in w and "isbn:9783030505851" in w for w in result.content_warnings)


async def test_failed_article_is_not_sent_to_volume_route(monkeypatch):
    from academic_mcp.core import fetch
    from academic_mcp.core.types import ArticleId, FetchedArticle

    monkeypatch.setattr(fetch, "_fetch_article", AsyncMock(return_value=FetchedArticle(
        doi="10.1/journal", error="Full text unavailable", source="")))
    by_isbn = AsyncMock()
    monkeypatch.setattr(fetch, "_fetch_by_isbn", by_isbn)
    monkeypatch.setattr(fetch, "_volume_isbns", AsyncMock(return_value=([], {"title": "x"})))
    result = await fetch.fetch_article(ArticleId(doi="10.1/journal"))
    assert result.error and by_isbn.await_count == 0


async def test_volume_isbns_from_crossref_then_dimensions(monkeypatch):
    from academic_mcp.core import fetch

    real = _REAL_VOLUME_ISBNS
    monkeypatch.setattr(apis, "crossref_work", AsyncMock(return_value={
        "type": "book-chapter", "title": ["Ch"], "page": "1-20", "container-title": ["Book"],
        "ISBN": ["978-3-030-50585-1"]}))
    isbns, part = await real("10.1007/x")
    assert isbns == ["9783030505851"] and part["pages"] == "1-20"

    monkeypatch.setattr(apis, "crossref_work", AsyncMock(return_value={"type": "journal-article", "title": ["A"]}))
    assert (await real("10.1/a"))[0] == []

    monkeypatch.setattr(apis, "crossref_work", AsyncMock(return_value=None))
    monkeypatch.setattr(dimensions, "lookup_doi", AsyncMock(return_value=dimensions.parse_pub(CHAPTER)))
    isbns, part = await real(CHAPTER["doi"])
    assert isbns == ["9783030505844", "9783030505851"] and part["book_title"] == "Ethics of Digital Well-Being"
