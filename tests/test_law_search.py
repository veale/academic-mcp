"""Law search: OpenAlex Law subfield, CORE law repositories, OpenAlex-id follow-up,
and the venue filter (OpenAlex rejects the old host_venue filter)."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import apis, core_api  # noqa: E402
from academic_mcp.config import config  # noqa: E402
from academic_mcp.core import search as core_search  # noqa: E402


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    monkeypatch.setattr(config, "search_cache_ttl", 0)


# ── OpenAlex filters ─────────────────────────────────────────────────────

async def test_venue_resolves_to_source_id_and_subfield_filters(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake(client, method, url, params=None, **kw):
        calls.append((url, dict(params or {})))
        body = ({"results": [{"id": "https://openalex.org/S117766065", "display_name": "Harvard Law Review"}]}
                if url.endswith("/sources") else {"results": []})
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(apis, "_request_with_retry", fake)
    await apis.openalex_search("privacy", venue="Harvard Law Review",
                               subfield=apis.OPENALEX_LAW_SUBFIELD, start_year=2015)
    assert calls[0][0].endswith("/sources") and calls[0][1]["search"] == "Harvard Law Review"
    filt = calls[1][1]["filter"]
    assert "host_venue" not in filt
    assert filt == ("publication_year:2015-,primary_location.source.id:S117766065,"
                    "primary_topic.subfield.id:3308")


async def test_unknown_venue_does_not_broaden_search(monkeypatch):
    calls: list[dict] = []

    async def fake(client, method, url, params=None, **kw):
        calls.append(dict(params or {}))
        return httpx.Response(200, json={"results": []}, request=httpx.Request(method, url))

    monkeypatch.setattr(apis, "_request_with_retry", fake)
    result = await apis.openalex_search("privacy", venue="No Such Journal")
    assert result["results"] == []
    assert result["venue_unresolved"] == "No Such Journal"
    assert len(calls) == 1


# ── CORE law search ──────────────────────────────────────────────────────

class FakeCore:
    def __init__(self, works):
        self.works, self.params = works, None

    async def get(self, url, headers=None, params=None, timeout=None):
        self.params = params
        return httpx.Response(200, json={"results": self.works}, request=httpx.Request("GET", url))


async def test_core_law_query_and_dedupe(monkeypatch):
    monkeypatch.setattr(config, "core_api_key", "k")
    copy = {"title": "Qualified Immunity and Constitutional Stagnation", "yearPublished": 2019,
            "publisher": "Michigan Law Review", "authors": [{"name": "A. Author"}],
            "links": [{"type": "display", "url": "https://core.ac.uk/works/1"}]}
    best = {**copy, "doi": "10.36644/mlr.117.7.qualified", "downloadUrl": "https://core.ac.uk/download/2.pdf"}
    other = {"title": "Reforming Qualified-Immunity Appeals", "yearPublished": 2022,
             "publisher": "University of Missouri School of Law", "downloadUrl": "https://core.ac.uk/download/3.pdf"}
    client = FakeCore([copy, best, {**copy, "title": "qualified immunity and constitutional  stagnation"}, other])
    out = await core_api.search_core_law('"qualified immunity"', limit=5, start_year=2018,
                                         end_year=2022, client=client)
    q = client.params["q"]
    assert q == ('(qualified immunity) AND (publisher:"law" OR publisher:"legal") '
                 'AND yearPublished>=2018 AND yearPublished<=2022')
    assert [r["title"] for r in out] == [copy["title"], other["title"]]
    assert out[0]["doi"] == best["doi"] and out[0]["url"] == best["downloadUrl"]
    assert out[0]["authors"] == ["A. Author"] and out[0]["year"] == "2019"


async def test_core_law_needs_key(monkeypatch):
    monkeypatch.setattr(config, "core_api_key", "")
    assert await core_api.search_core_law("x") == []


# ── pipeline ─────────────────────────────────────────────────────────────

@pytest.fixture
def stub_sources(monkeypatch):
    from academic_mcp import lexical_index, zotero
    from academic_mcp.core import background

    for k, v in {"semantic_default_on": False, "prewarm_enabled": False, "reranker_primary": "none",
                 "reranker_fallback": "none", "primo_domain": "", "primo_vid": "",
                 "core_api_key": "k"}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(lexical_index, "available", lambda: False)
    monkeypatch.setattr(background, "prewarm_articles", lambda hits: None)

    async def _none(*a, **kw):
        return []

    async def _empty_index():
        return {}

    async def _no_s2(*a, **kw):
        return {"data": []}

    monkeypatch.setattr(zotero, "search_zotero", _none)
    monkeypatch.setattr(zotero, "get_doi_index", _empty_index)
    monkeypatch.setattr(apis, "s2_search", _no_s2)


async def test_law_hint_adds_openalex_law_and_core(stub_sources, monkeypatch):
    seen_subfields: list = []

    async def oa(query, limit=10, subfield=None, **kw):
        seen_subfields.append(subfield)
        if subfield:
            return {"results": [{"id": "https://openalex.org/W2591022433", "title": "How Qualified Immunity Fails",
                                 "doi": None, "publication_year": 2017, "authorships": [],
                                 "primary_location": {"source": {"display_name": "The Yale Law Journal"}}}]}
        return {"results": []}

    async def core_law(query, limit=10, start_year=None, end_year=None):
        return [{"title": "How Qualified Immunity Fails", "authors": [], "year": "2017", "doi": None,
                 "abstract": "Abstract from CORE.", "venue": "Yale Law School", "url": "https://core.ac.uk/download/9.pdf",
                 "has_pdf": True}]

    monkeypatch.setattr(apis, "openalex_search", oa)
    monkeypatch.setattr(core_api, "search_core_law", core_law)

    diag: dict = {}
    hits = await core_search.search_papers("qualified immunity", domain_hint="law", diagnostics=diag)
    assert seen_subfields.count(apis.OPENALEX_LAW_SUBFIELD) == 1 and None in seen_subfields
    assert diag["counts"]["openalex_law"] == 1 and diag["counts"]["core_law"] == 1
    # Same DOI-less article from both sources: merged on title, keeping both handles.
    assert len(hits) == 1, [(x.found_in, x.title, x.year) for x in hits]
    h = hits[0]
    assert h.found_in == ["openalex_law", "core_law"]
    assert h.openalex_id == "W2591022433"
    assert h.abstract == "Abstract from CORE." and h.url == "https://core.ac.uk/download/9.pdf"


async def test_no_law_sources_without_hint(stub_sources, monkeypatch):
    called = []

    async def oa(query, limit=10, subfield=None, **kw):
        called.append(subfield)
        return {"results": []}

    async def core_law(*a, **kw):
        raise AssertionError("CORE law search must only run for domain_hint='law'")

    monkeypatch.setattr(apis, "openalex_search", oa)
    monkeypatch.setattr(core_api, "search_core_law", core_law)
    await core_search.search_papers("qualified immunity")
    assert called == [None]


# ── citation tools by OpenAlex id ────────────────────────────────────────

def test_citation_target():
    from academic_mcp import server

    assert server._citation_target({"doi": "10.1/x"}) == ("10.1/x", None)
    assert server._citation_target({"openalex_id": "w2591022433"}) == ("OpenAlex W2591022433", "W2591022433")
    assert server._citation_target({"doi": "https://openalex.org/W2591022433"}) == (
        "OpenAlex W2591022433", "W2591022433")
    with pytest.raises(ValueError):
        server._citation_target({})


async def test_get_citations_by_openalex_id(monkeypatch):
    from academic_mcp import server
    from academic_mcp.core import citations
    from academic_mcp.core.types import CitationsResult

    seen = {}

    async def fake(doi, **kw):
        seen.update(kw, doi=doi)
        return CitationsResult(doi=doi, direction="citations", total=0, items=[])

    monkeypatch.setattr(citations, "get_citations", fake)
    monkeypatch.setattr(config, "overton_api_key", "")
    out = await server._handle_get_citations({"openalex_id": "W2591022433"})
    assert seen["openalex_id"] == "W2591022433"
    assert "OpenAlex W2591022433" in out[0].text


def test_short_title_key_is_strict():
    from academic_mcp.core.search import SearchHit, _first_surname, short_title_key

    def hit(title, year, authors=()):
        return SearchHit(title=title, authors=list(authors), year=year, found_in=["x"])

    assert short_title_key(hit("How Qualified Immunity Fails", 2017)) == "how qualified immunity fails|2017"
    assert short_title_key(hit("How Qualified Immunity Fails", "2017")) == "how qualified immunity fails|2017"
    assert short_title_key(hit("Introduction", 2017)) == ""          # too generic
    assert short_title_key(hit("Notes", None)) == ""
    assert short_title_key(hit("How Qualified Immunity Fails", None)) == ""  # needs a year
    assert short_title_key(hit("A much longer title of five words", 2017)) == ""  # normal key covers it
    assert _first_surname(hit("t", 1, ["Schwartz, Joanna C."])) == "schwartz"
    assert _first_surname(hit("t", 1, ["Joanna C. Schwartz"])) == "schwartz"


async def test_short_titles_by_different_authors_stay_apart(stub_sources, monkeypatch):
    async def oa(query, limit=10, subfield=None, **kw):
        if not subfield:
            return {"results": []}
        return {"results": [{"id": "https://openalex.org/W1", "title": "The Takings Clause", "doi": None,
                             "publication_year": 2019,
                             "authorships": [{"author": {"display_name": "Jane Smith"}}]}]}

    async def core_law(*a, **kw):
        return [{"title": "The Takings Clause", "authors": ["Brown, Tom"], "year": "2019", "doi": None,
                 "abstract": None, "venue": "X Law School", "url": "https://core.ac.uk/download/1.pdf",
                 "has_pdf": True}]

    monkeypatch.setattr(apis, "openalex_search", oa)
    monkeypatch.setattr(core_api, "search_core_law", core_law)
    hits = await core_search.search_papers("takings", domain_hint="law")
    assert len(hits) == 2


async def test_same_title_different_articles_stay_apart(stub_sources, monkeypatch):
    """Fredman (Indus. L.J.) and Sales (Jud. Rev.) both wrote 'The Public Sector Equality Duty' in 2011."""
    from academic_mcp import heinonline

    async def oa(query, limit=10, subfield=None, **kw):
        if subfield:
            return {"results": []}
        return {"results": [{"id": "https://openalex.org/W9", "title": "The Public Sector Equality Duty", "doi": None,
                             "publication_year": 2011,
                             "authorships": [{"author": {"display_name": "Philip Sales"}}],
                             "primary_location": {"source": {"display_name": "Judicial Review"}}}]}

    async def hein(query, limit=20, start_year=None, end_year=None):
        return [heinonline.HeinHit(title="The Public Sector Equality Duty", journal="Industrial Law Journal",
                                   year="2011", authors=["Fredman, Sandra"], cite="40 Indus. L.J. 405 (2011)",
                                   page_url="https://access.heinonline.com/HOL/Page?handle=hein.journals/indlj40&div=36"),
                heinonline.HeinHit(title="The Public Sector Equality Duty", journal="Judicial Review",
                                   year="2011", authors=["Sales, Justice"], cite="16 Jud. Rev. 1 (2011)")]

    async def core_law(*a, **kw):
        return []

    monkeypatch.setattr(apis, "openalex_search", oa)
    monkeypatch.setattr(core_api, "search_core_law", core_law)
    monkeypatch.setattr(heinonline, "available", lambda: True)
    monkeypatch.setattr(heinonline, "search", hein)
    hits = await core_search.search_papers("public sector equality duty", domain_hint="law")
    by_venue = {h.venue: h for h in hits}
    assert set(by_venue) == {"Judicial Review", "Industrial Law Journal"}
    assert by_venue["Industrial Law Journal"].reference_note == "40 Indus. L.J. 405 (2011)"
    # "Sales, Justice" (Hein's form) still merges with OpenAlex's "Philip Sales".
    assert by_venue["Judicial Review"].found_in == ["openalex", "heinonline"]
    assert by_venue["Judicial Review"].reference_note == "16 Jud. Rev. 1 (2011)"


def test_same_work_rules():
    from academic_mcp.core.search import SearchHit, _same_work

    def h(year, authors):
        return SearchHit(title="t", authors=authors, year=year, found_in=["x"])

    assert _same_work(h(2011, ["Sandra Fredman"]), h("2011", ["Fredman, Sandra"]))
    assert _same_work(h(2011, ["Sandra Fredman"]), h(2012, []))           # online-first year
    assert not _same_work(h(2011, ["Sandra Fredman"]), h(2011, ["Sales, Justice"]))
    assert not _same_work(h(2011, []), h(2015, []))


async def test_auto_hint_runs_law_sources_for_legal_query(stub_sources, monkeypatch):
    called = []

    async def oa(query, limit=10, subfield=None, **kw):
        called.append(subfield)
        return {"results": []}

    async def core_law(*a, **kw):
        called.append("core_law")
        return []

    monkeypatch.setattr(apis, "openalex_search", oa)
    monkeypatch.setattr(core_api, "search_core_law", core_law)
    diag: dict = {}
    await core_search.search_papers("judicial review of automated decisions", diagnostics=diag)
    assert "core_law" in called and apis.OPENALEX_LAW_SUBFIELD in called
    assert diag["domain"] == "law" and "judicial review" in diag["law_auto_reason"]

    called.clear()
    await core_search.search_papers("judicial review of automated decisions", domain_hint="general")
    assert called == [None]


async def test_core_title_search_has_no_exists_filter(monkeypatch):
    """CORE answers HTTP 500 to `_exists_:fullText`; records without files are dropped locally."""
    monkeypatch.setattr(config, "core_api_key", "k")
    seen = {}

    class Client:
        async def get(self, url, headers=None, params=None, timeout=None):
            seen.update(url=url, **params)
            return httpx.Response(200, json={"results": [
                {"id": 1, "title": "How Qualified Immunity Fails", "downloadUrl": None, "fullText": None},
                {"id": 2, "title": "How Qualified Immunity Fails", "downloadUrl": "https://core.ac.uk/download/2.pdf",
                 "fullText": "text"},
            ]}, request=httpx.Request("GET", url))

    hits = await core_api.search_core(title='How "Qualified" Immunity Fails', client=Client())
    assert "_exists_" not in seen["q"] and seen["q"] == 'title:"How Qualified Immunity Fails"'
    assert seen["url"].endswith("/search/works/")
    assert [h["core_id"] for h in hits] == [2]


async def test_core_download_uses_output_id_not_work_id(monkeypatch, tmp_path):
    """/search/works ids are work ids; /outputs/{id}/download needs the output id from downloadUrl."""
    monkeypatch.setattr(config, "core_api_key", "k")
    monkeypatch.setattr(core_api, "_save_bytes_to_cache", lambda key, data: tmp_path / "x.pdf")
    urls = []

    class Client:
        async def get(self, url, **kw):
            urls.append(url)
            return httpx.Response(200, content=b"%PDF-1.4", request=httpx.Request("GET", url))

    assert core_api._output_id("https://core.ac.uk/download/484254864.pdf") == "484254864"
    assert core_api._output_id("https://core.ac.uk/download/pdf/12345.pdf") == "12345"
    assert core_api._output_id("https://repository.example.edu/paper.pdf") is None

    await core_api.download_from_core(357466643, "https://core.ac.uk/download/484254864.pdf", Client())
    assert urls == [f"{core_api.CORE_BASE}/outputs/484254864/download"]

    urls.clear()
    await core_api.download_from_core(357466643, "https://repository.example.edu/paper.pdf", Client())
    assert urls == ["https://repository.example.edu/paper.pdf"]
    assert not any("357466643" in u for u in urls)


async def test_core_download_passes_cloudflare_with_stealth_browser(monkeypatch, tmp_path):
    from academic_mcp import pdf_fetcher

    monkeypatch.setattr(config, "core_api_key", "k")
    monkeypatch.setattr(config, "use_stealth_browser", True)
    monkeypatch.setattr(core_api, "_save_bytes_to_cache", lambda key, data: tmp_path / "x.pdf")
    signed = "https://pdf.core.ac.uk/corefilesystem/pdf/183/484254864.pdf?sig=abc"

    async def browser(url, use_proxy=False):
        assert url == "https://core.ac.uk/download/484254864.pdf"
        return None, "<html>viewer</html>", signed

    class Client:
        async def get(self, url, **kw):
            if url == signed:
                return httpx.Response(200, content=b"%PDF-1.4", request=httpx.Request("GET", url))
            return httpx.Response(403, text="Just a moment", request=httpx.Request("GET", url))

    monkeypatch.setattr(pdf_fetcher, "fetch_with_scrapling", browser)
    path = await core_api.download_from_core(1, "https://core.ac.uk/download/484254864.pdf", Client())
    assert path == tmp_path / "x.pdf"


def test_ssrn_urls_map_to_ssrn_doi():
    from academic_mcp.core.fetch import _ssrn_doi_for_url as f
    assert f("https://papers.ssrn.com/sol3/papers.cfm?abstract_id=3867634") == "10.2139/ssrn.3867634"
    assert f("https://ssrn.com/abstract=3867634") == "10.2139/ssrn.3867634"
    assert f("https://papers.ssrn.com/sol3/Delivery.cfm/SSRN_ID3867634_code1.pdf?abstractid=3867634&mirid=1") \
        == "10.2139/ssrn.3867634"
    assert f("https://example.com/?abstract_id=3867634") is None
    assert f("https://papers.ssrn.com/sol3/cf_dev/AbsByAuth.cfm?per_id=12345") is None


# ── SSRN law papers: signals, Primo free copies, strict title remaps ─────

async def test_ssrn_primo_matches_need_title_and_no_author_conflict(monkeypatch):
    from academic_mcp.core import fetch

    async def primo(title, limit=5):
        return [
            {"title": "The Lost World of Administrative Law", "journal": "Texas law review", "volume": "92",
             "spage": "1137", "year": "2014", "doi": "", "authors": ["Mashaw, Jerry L"],
             "sources": ["ProQuest Central", "HeinOnline Law Journal Library"], "free_urls": []},
            {"title": "The Lost World of Administrative Law", "journal": "TEXAS LAW REVIEW", "authors": [],
             "sources": ["eScholarship Repository"],
             "free_urls": ["https://escholarship.org/content/qt4mp4w888/qt4mp4w888.pdf"]},
            {"title": "The Lost World of Administrative Law", "journal": "Revista de direito administrativo",
             "doi": "10.12660/rda.v282.2023.90154", "authors": ["Silva, Ana"], "sources": [], "free_urls": []},
            {"title": "Citation networks in administrative law books", "journal": "X", "authors": ["Mashaw, J"],
             "sources": ["HeinOnline Law Journal Library"], "free_urls": ["https://wrong.example/x.pdf"]},
        ]

    async def oa(doi):
        return {"authorships": [{"author": {"display_name": "Jerry L. Mashaw"}}]}

    monkeypatch.setattr(apis, "primo_title_records", primo)
    monkeypatch.setattr(apis, "openalex_work", oa)
    matches = await fetch._ssrn_primo_matches("The Lost World of Administrative Law", "10.2139/ssrn.2395276")
    assert [m["journal"] for m in matches] == ["Texas law review", "TEXAS LAW REVIEW"]
    assert [m["author_match"] for m in matches] == [True, False]
    assert fetch._published_in(matches) == "Texas Law Review 92, 1137 (2014)"
    reason = fetch._ssrn_law_reason({"primary_topic": {}}, matches)
    assert "HeinOnline" in reason and "Texas law review" in reason


def test_ssrn_law_reason_from_openalex():
    from academic_mcp.core import fetch

    oa = {"primary_topic": {"subfield": {"id": "https://openalex.org/subfields/3308"}}}
    assert fetch._ssrn_law_reason(oa, []) == "OpenAlex classifies it under Law"
    oa = {"primary_topic": {}, "locations": [{"source": {"display_name": "SSRN Electronic Journal"}},
                                              {"source": {"display_name": "Texas Law Review"}}]}
    assert "Texas Law Review" in fetch._ssrn_law_reason(oa, [])
    assert fetch._ssrn_law_reason({"primary_topic": {}}, []) == ""


async def test_title_search_remap_needs_positive_match(monkeypatch):
    from academic_mcp.core import fetch

    async def titles(doi):
        return ["Citation networks in administrative law books from the civil law world (nineteenth century)"]

    monkeypatch.setattr(fetch, "_published_titles", titles)
    assert not await fetch._same_work("The Lost World of Administrative Law", "10.1/x", strict=True)

    async def none(doi):
        return []

    monkeypatch.setattr(fetch, "_published_titles", none)
    assert await fetch._same_work("Anything", "10.1/x") is True
    assert await fetch._same_work("Anything", "10.1/x", strict=True) is False


async def test_core_title_query_strips_punctuation(monkeypatch):
    monkeypatch.setattr(config, "core_api_key", "k")
    seen = {}

    class Client:
        async def get(self, url, headers=None, params=None, timeout=None):
            seen.update(params)
            return httpx.Response(200, json={"results": []}, request=httpx.Request("GET", url))

    await core_api.search_core(title="Breaking The Colonial 'Time Loop': Judicial Review?", client=Client())
    assert seen["q"] == 'title:"Breaking The Colonial Time Loop Judicial Review"'


async def test_primo_title_records_parses_sources_and_free_links(monkeypatch):
    monkeypatch.setattr(config, "primo_domain", "primo.example")
    monkeypatch.setattr(config, "primo_vid", "INST:VU")
    monkeypatch.setattr(config, "gost_proxy_url", "")
    doc = {"pnx": {
        "addata": {"atitle": ["The Lost World of Administrative Law"], "jtitle": ["TEXAS LAW REVIEW"],
                   "au": ["Mashaw, Jerry L"],
                   "volume": ["92"], "spage": ["1137"], "date": ["2014-01-01"]},
        "display": {"source": ["eScholarship Repository"]},
        "links": {"linktorsrc": ["$$Uhttps://escholarship.org/content/qt4mp4w888/qt4mp4w888.pdf$$EView$$Hfree_for_read$$Pomit_proxy_true"],
                  "linktohtml": ["$$Uhttps://www.proquest.com/docview/1$$EHTML$$Gproquest$$H$$Pomit_proxy_false"]}}}
    seen = {}

    async def fake(client, method, url, params=None, **kw):
        seen.update(params)
        return httpx.Response(200, json={"docs": [doc]}, request=httpx.Request(method, url))

    monkeypatch.setattr(apis, "_request_with_retry", fake)
    recs = await apis.primo_title_records("The Lost World of Administrative Law")
    assert seen["q"] == "title,exact,The Lost World of Administrative Law" and seen["scope"]
    r = recs[0]
    assert (r["journal"], r["volume"], r["spage"], r["year"]) == ("TEXAS LAW REVIEW", "92", "1137", "2014")
    assert r["authors"] == ["Mashaw, Jerry L"]
    assert r["free_urls"] == ["https://escholarship.org/content/qt4mp4w888/qt4mp4w888.pdf"]
