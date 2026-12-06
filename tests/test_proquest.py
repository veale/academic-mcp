"""ProQuest: MARC parsing, queries, thesis details and Zotero items, the search
cap on theses, and the fetch tiers (docview URLs, DOIs)."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import apis, proquest  # noqa: E402
from academic_mcp.config import config  # noqa: E402
from academic_mcp.core import search as core_search  # noqa: E402
from academic_mcp.core.types import SearchHit  # noqa: E402

# Shaped like the gateway's real answers (December 2026), abstracts shortened.
THESIS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<zs:searchRetrieveResponse xmlns:zs="http://www.loc.gov/zing/srw/"><zs:version>1.2</zs:version>
<zs:numberOfRecords>157</zs:numberOfRecords><zs:records><zs:record><zs:recordSchema>marcxml</zs:recordSchema>
<zs:recordPacking>xml</zs:recordPacking><zs:recordData><record xmlns="http://www.loc.gov/MARC21/slim">
<leader>00000nab a2200000uu 4500</leader>
<controlfield tag="001">3257335369</controlfield>
<datafield tag="020" ind1=" " ind2=" "><subfield code="a">9798297601307</subfield></datafield>
<datafield tag="045" ind1="2" ind2=" "><subfield code="b">d20250101</subfield><subfield code="b">d20251231</subfield></datafield>
<datafield tag="100" ind1="1" ind2=" "><subfield code="a">Lurie, Emma Wittenberg</subfield></datafield>
<datafield tag="245" ind1="1" ind2=" "><subfield code="a">Searching for Accountability: Contested Harms, Algorithmic Audits, and the Governance of Sociotechnical Systems</subfield></datafield>
<datafield tag="260" ind1=" " ind2=" "><subfield code="b">ProQuest Dissertations &amp; Theses</subfield><subfield code="c">2025</subfield></datafield>
<datafield tag="513" ind1=" " ind2=" "><subfield code="a">Dissertation/Thesis</subfield></datafield>
<datafield tag="520" ind1="3" ind2=" "><subfield code="a">This dissertation studies algorithmic audits.</subfield></datafield>
<datafield tag="653" ind1=" " ind2=" "><subfield code="a">Information science</subfield></datafield>
<datafield tag="786" ind1="0" ind2=" "><subfield code="d">ProQuest</subfield><subfield code="t">ProQuest Dissertations &amp; Theses Global</subfield></datafield>
<datafield tag="856" ind1="4" ind2="1"><subfield code="3">Citation/Abstract</subfield><subfield code="u">https://www.proquest.com/docview/3257335369/abstract/embedded/TOKEN?source=fedsrch</subfield></datafield>
<datafield tag="856" ind1="4" ind2="0"><subfield code="3">Full Text - PDF</subfield><subfield code="u">https://www.proquest.com/docview/3257335369/fulltextPDF/embedded/TOKEN?source=fedsrch</subfield></datafield>
</record></zs:recordData></zs:record></zs:records></zs:searchRetrieveResponse>"""

ARTICLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<zs:searchRetrieveResponse xmlns:zs="http://www.loc.gov/zing/srw/"><zs:numberOfRecords>1</zs:numberOfRecords>
<zs:records><zs:record><zs:recordData><record xmlns="http://www.loc.gov/MARC21/slim">
<controlfield tag="001">2676455246</controlfield>
<datafield tag="024" ind1="7" ind2=" "><subfield code="a">10.1017/S0265052522000073</subfield><subfield code="2">doi</subfield></datafield>
<datafield tag="100" ind1="1" ind2=" "><subfield code="a">Johnson, Deborah G</subfield></datafield>
<datafield tag="245" ind1="1" ind2=" "><subfield code="a">ALGORITHMIC ACCOUNTABILITY &lt;i&gt;IN THE MAKING&lt;/i&gt;</subfield></datafield>
<datafield tag="260" ind1=" " ind2=" "><subfield code="b">Cambridge University Press</subfield><subfield code="c">Winter 2021</subfield></datafield>
<datafield tag="513" ind1=" " ind2=" "><subfield code="a">Journal Article</subfield></datafield>
<datafield tag="773" ind1="0" ind2=" "><subfield code="t">Social Philosophy &amp; Policy</subfield><subfield code="g">vol. 38, no. 2 (Winter 2021), p. 111</subfield></datafield>
<datafield tag="786" ind1="0" ind2=" "><subfield code="t">PAIS Index</subfield></datafield>
<datafield tag="856" ind1="4" ind2="0"><subfield code="3">Full Text</subfield><subfield code="u">https://www.proquest.com/docview/2676455246/fulltext/embedded/T</subfield></datafield>
</record></zs:recordData></zs:record></zs:records></zs:searchRetrieveResponse>"""

REPORT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<zs:searchRetrieveResponse xmlns:zs="http://www.loc.gov/zing/srw/"><zs:numberOfRecords>8</zs:numberOfRecords>
<zs:records><zs:record><zs:recordData><record xmlns="http://www.loc.gov/MARC21/slim">
<controlfield tag="001">2496189569</controlfield>
<datafield tag="100" ind1="1" ind2=" "><subfield code="a">New, Joshua</subfield></datafield>
<datafield tag="245" ind1="1" ind2=" "><subfield code="a">How Policymakers Can Foster Algorithmic Accountability</subfield></datafield>
<datafield tag="260" ind1=" " ind2=" "><subfield code="b">Information and Technology and Innovation Foundation</subfield><subfield code="c">May 21, 2018</subfield></datafield>
<datafield tag="513" ind1=" " ind2=" "><subfield code="a">Report</subfield></datafield>
<datafield tag="786" ind1="0" ind2=" "><subfield code="t">Policy File Index</subfield></datafield>
<datafield tag="856" ind1="4" ind2="0"><subfield code="3">Full text outside of ProQuest</subfield><subfield code="u">https://www2.datainnovation.org/2018-algorithmic-accountability.pdf</subfield></datafield>
</record></zs:recordData></zs:record></zs:records></zs:searchRetrieveResponse>"""

DIAG_XML = """<?xml version="1.0" encoding="UTF-8" ?><diagnostics><diagnostic xmlns="http://www.loc.gov/zing/srw/diagnostic/">
<uri>info:srw/diagnostic/1/3</uri><message>Authentication failed: IP_NOT_FOUND</message></diagnostic></diagnostics>"""

DETAILS_HTML = """
<div class="display_record_indexing_fieldname">Business indexing term <br/>Subject:</div>
<div class="display_record_indexing_data">Artificial intelligence</div>
<div class="display_record_indexing_fieldname">Number of pages</div><div class="display_record_indexing_data">102</div>
<div class="display_record_indexing_fieldname">Degree date</div><div class="display_record_indexing_data">2025</div>
<div class="display_record_indexing_fieldname">ISBN</div><div class="display_record_indexing_data">9798297601307</div>
<div class="display_record_indexing_fieldname">Advisor</div><div class="display_record_indexing_data">Mulligan, Deirdre K.</div>
<div class="display_record_indexing_fieldname">Committee member</div><div class="display_record_indexing_data">Cheshire, Coye; Lemley, Mark</div>
<div class="display_record_indexing_fieldname">University/institution</div><div class="display_record_indexing_data">University of California, Berkeley</div>
<div class="display_record_indexing_fieldname">Department</div><div class="display_record_indexing_data">Information Management &amp; Systems</div>
<div class="display_record_indexing_fieldname">University location</div><div class="display_record_indexing_data">United States -- California</div>
<div class="display_record_indexing_fieldname">Degree</div><div class="display_record_indexing_data">Ph.D.</div>
<div class="display_record_indexing_fieldname">Language</div><div class="display_record_indexing_data">English</div>
<div class="display_record_indexing_fieldname">Dissertation/thesis number</div><div class="display_record_indexing_data">32236233</div>
"""


@pytest.fixture
def pq_on(monkeypatch):
    monkeypatch.setattr(config, "proquest_enabled", True)
    monkeypatch.setattr(config, "gost_proxy_url", "socks5://proxy.invalid:1080")


# ── parsing ──────────────────────────────────────────────────────────────

def test_parse_thesis_record():
    total, recs = proquest.parse_response(THESIS_XML)
    assert total == 157 and len(recs) == 1
    r = recs[0]
    assert r.doc_id == "3257335369" and r.is_thesis and r.has_pdf and not r.has_html
    assert r.year == "2025" and r.isbn == "9798297601307"
    assert r.authors == ["Lurie, Emma Wittenberg"]
    assert r.display_authors() == ["Emma Wittenberg Lurie"]
    assert r.database == "ProQuest Dissertations & Theses Global"
    assert r.page_url == "https://www.proquest.com/docview/3257335369"


def test_parse_article_and_report():
    _, (art,) = proquest.parse_response(ARTICLE_XML)
    assert art.title == "ALGORITHMIC ACCOUNTABILITY IN THE MAKING"  # inline <i> dropped
    assert art.doi == "10.1017/S0265052522000073" and art.year == "2021"
    assert art.has_html and not art.has_pdf and not art.is_thesis
    _, (rep,) = proquest.parse_response(REPORT_XML)
    assert rep.external_url.endswith(".pdf") and not rep.has_fulltext
    assert rep.publisher == "Information and Technology and Innovation Foundation"


def test_abstract_paragraphs_rejoined():
    assert proquest._rejoin("in ecosystems.The second chapter (2021).Third, the U.S.A. Then") == (
        "in ecosystems. The second chapter (2021). Third, the U.S.A. Then")


def test_jats_fulltext_normalised():
    frag = ('<sec><title>Introduction</title><p>Risks to health (<xref ref-type="bibr" rid="r1">'
            'Crocco <i>et al.</i>, 2002</xref>), and more text.</p></sec><ref><string-name>A</string-name></ref>')
    assert proquest.normalize_fulltext_html(frag) == (
        "<section><h3>Introduction</h3><p>Risks to health (Crocco <i>et al.</i>, 2002), "
        "and more text.</p></section><p>A</p>")


def test_diagnostics_raise():
    with pytest.raises(proquest.ProQuestError, match="not registered"):
        proquest.parse_response(DIAG_XML)


def test_build_query():
    assert proquest.build_query("algorithmic accountability") == "NOFT(algorithmic accountability)"
    assert proquest.build_query('"data protection" GDPR', 2018, 2024) == (
        'NOFT("data protection" GDPR) AND YR(>=2018) AND YR(<=2024)')
    assert proquest.build_query("audits author:Lurie") == "NOFT(audits) AND AU(Lurie)"
    assert proquest.build_query("a b c", any_term=True) == "NOFT(a OR b OR c)"
    # Parentheses and an unbalanced quote cannot break the MQL.
    assert proquest.build_query('privacy (law "x') == "NOFT(privacy law x)"


async def test_search_loosens_long_keyword_lists(pq_on, monkeypatch):
    seen = []

    async def gateway(mql, databases, limit, sort=None):
        seen.append(mql)
        return (0, []) if len(seen) == 1 else proquest.parse_response(THESIS_XML)

    monkeypatch.setattr(proquest, "_gateway", gateway)
    _, recs = await proquest.search("magnetoreception honeybee navigation")
    assert seen == ["NOFT(magnetoreception honeybee navigation)",
                    "NOFT(magnetoreception OR honeybee OR navigation)"]
    assert recs


async def test_lookup_doi_needs_exact_doi(pq_on, monkeypatch):
    queries = []

    async def gateway(mql, databases, limit, sort=None):
        queries.append(mql)
        return proquest.parse_response(ARTICLE_XML)

    monkeypatch.setattr(proquest, "_gateway", gateway)
    assert (await proquest.lookup_doi("https://doi.org/10.1017/s0265052522000073")).doc_id == "2676455246"
    assert queries[0] == 'DOI("10.1017/s0265052522000073")'
    # A record that merely cites the DOI is not it.
    assert await proquest.lookup_doi("10.1017/OTHER") is None


def test_urls():
    u = "https://www.proquest.com/dissertations-theses/searching-accountability/docview/3257335369/se-2?accountid=1"
    assert proquest.is_proquest_url(u) and proquest.doc_id_from_url(u) == "3257335369"
    assert not proquest.is_proquest_url("https://www.proquest.com/")
    assert not proquest.is_proquest_url("https://example.org/docview/3257335369")


# ── thesis metadata ──────────────────────────────────────────────────────

def test_details_and_thesis_item():
    details = proquest.parse_details(DETAILS_HTML)
    assert details["Subject"] == "Artificial intelligence"
    assert details["University/institution"] == "University of California, Berkeley"
    _, (rec,) = proquest.parse_response(THESIS_XML)
    item = proquest.zotero_item(rec, details)
    assert item["itemType"] == "thesis"
    assert item["thesisType"] == "PhD thesis"
    assert item["university"] == "University of California, Berkeley"
    assert item["place"] == "California, United States"
    assert item["numPages"] == "102" and item["date"] == "2025" and item["language"] == "English"
    assert item["archiveLocation"] == "32236233"
    assert item["url"] == "https://www.proquest.com/docview/3257335369"
    assert item["creators"] == [
        {"creatorType": "author", "lastName": "Lurie", "firstName": "Emma Wittenberg"},
        {"creatorType": "contributor", "lastName": "Mulligan", "firstName": "Deirdre K."},
    ]
    assert "Department: Information Management & Systems" in item["extra"]
    assert "ISBN: 9798297601307" in item["extra"]
    assert "ProQuest document ID: 3257335369" in item["extra"]


@pytest.mark.parametrize("degree,expected", [
    ("Ph.D.", "PhD thesis"), ("D.Phil.", "PhD thesis"), ("M.A.", "M.A. thesis"),
    ("LL.M.", "LL.M. thesis"), ("Ed.D.", "Ed.D. dissertation"), ("Dr.", "Doctoral thesis"),
    ("", ""),
])
def test_thesis_type(degree, expected):
    assert proquest.thesis_type(degree) == expected


def test_article_and_report_items():
    _, (art,) = proquest.parse_response(ARTICLE_XML)
    item = proquest.zotero_item(art)
    assert item["itemType"] == "journalArticle"
    assert (item["volume"], item["issue"], item["pages"]) == ("38", "2", "111")
    assert item["DOI"] == "10.1017/S0265052522000073"
    _, (rep,) = proquest.parse_response(REPORT_XML)
    item = proquest.zotero_item(rep)
    assert item["itemType"] == "report" and item["institution"].startswith("Information and Technology")
    assert item["url"].endswith(".pdf")


# ── the website ──────────────────────────────────────────────────────────

async def test_intermediate_redirect_and_pdf(pq_on, monkeypatch, tmp_path):
    monkeypatch.setattr(proquest, "_SITE_GAP", 0)
    hop = ('<script>pi([["pages/IntermediateRedirectForEzProxy",{"part1":"https://www.proq",'
           '"part2":"uest.com/docview/42/fulltextPDF/embedded/T?parentSessionId=x"}]])</script>')
    media = "https://media.proquest.com/media/hms/PFT/2/abc?_a=1&amp;_s=2"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://www.proquest.com/docview/42/fulltextPDF":
            return httpx.Response(302, headers={"location": "https://www.proquest.com/intermediateredirectforezproxy"})
        if url.endswith("intermediateredirectforezproxy"):
            return httpx.Response(200, text=hop)
        if "/embedded/" in url:
            return httpx.Response(200, text=f'<a href="{media}#view=fitH">PDF</a>')
        if url.startswith("https://media.proquest.com/"):
            assert "&_s=2" in url  # &amp; decoded
            return httpx.Response(200, content=b"%PDF-1.6 thesis")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(proquest, "_site_client",
                        lambda: httpx.AsyncClient(transport=transport, follow_redirects=True))
    from academic_mcp import pdf_fetcher
    saved = {}

    def save(key, data):
        saved[key] = data
        p = tmp_path / "x.pdf"
        p.write_bytes(data)
        return p

    monkeypatch.setattr(pdf_fetcher, "_save_bytes_to_cache", save)
    path = await proquest.fetch_pdf("42")
    assert path and saved == {"proquest:42": b"%PDF-1.6 thesis"}


# ── search: theses join, but only a few ──────────────────────────────────

@pytest.fixture
def stub_sources(monkeypatch):
    from academic_mcp import lexical_index, zotero
    from academic_mcp.core import background

    for k, v in {"semantic_default_on": False, "prewarm_enabled": False, "reranker_primary": "none",
                 "reranker_fallback": "none", "primo_domain": "", "primo_vid": "",
                 "core_api_key": "", "search_cache_ttl": 0}.items():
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


def _thesis(i: int) -> proquest.ProQuestRecord:
    return proquest.ProQuestRecord(doc_id=str(1000 + i), title=f"Thesis number {i} on platform audits and harms",
                                   authors=[f"Author{i}, A"], year="2024", doc_type="Dissertation/Thesis",
                                   abstract="An abstract.", has_pdf=True)


def _oa_results(n: int) -> dict:
    return {"results": [{"id": f"https://openalex.org/W{i}", "title": f"Paper {i} about something else entirely",
                         "doi": f"10.1/p{i}", "publication_year": 2020, "authorships": [],
                         "cited_by_count": 0, "primary_location": {"source": {"display_name": "J"}}}
                        for i in range(n)]}


async def test_theses_join_search_but_are_capped(stub_sources, pq_on, monkeypatch):
    async def theses(query, limit=10, start_year=None, end_year=None):
        return [_thesis(i) for i in range(6)]

    async def oa(query, limit=10, **kw):
        return _oa_results(10)

    monkeypatch.setattr(proquest, "search_theses", theses)
    monkeypatch.setattr(apis, "openalex_search", oa)
    diag: dict = {}
    hits = await core_search.search_papers("platform audits", limit=10, diagnostics=diag)
    assert diag["counts"]["proquest_theses"] == 6
    t = [h for h in hits if h.work_type == "dissertation"]
    assert len(t) == 6 and t[0].url == "https://www.proquest.com/docview/1000"
    assert t[0].found_in == ["proquest_theses"] and t[0].isbns == []
    top = hits[:10]
    assert sum(h.work_type == "dissertation" for h in top) == core_search.thesis_cap(10) == 3


async def test_thesis_query_lifts_the_cap(stub_sources, pq_on, monkeypatch):
    async def theses(query, limit=10, start_year=None, end_year=None):
        return [_thesis(i) for i in range(6)]

    async def oa(query, limit=10, **kw):
        return _oa_results(8)

    monkeypatch.setattr(proquest, "search_theses", theses)
    monkeypatch.setattr(apis, "openalex_search", oa)
    hits = await core_search.search_papers("platform audits", limit=5, source="proquest")
    assert all(h.work_type == "dissertation" for h in hits) and len(hits) == 6
    assert core_search.wants_theses("doctoral theses on platform audits")
    assert core_search.wants_theses(None, ["PhD research on audits"])
    assert not core_search.wants_theses("platform audits", "how are audits done?")


def test_cap_keeps_library_theses_and_order():
    def hit(title, thesis=False, zot=False):
        return SearchHit(title=title, work_type="dissertation" if thesis else None, in_zotero=zot)

    rows = [hit("t1", True), hit("p1"), hit("t2", True), hit("z", True, True), hit("p2"), hit("t3", True)]
    out = core_search.cap_theses(rows, 5)  # cap 1
    assert [h.title for h in out] == ["t1", "p1", "z", "p2", "t2", "t3"]


async def test_no_proquest_without_proxy(stub_sources, monkeypatch):
    monkeypatch.setattr(config, "proquest_enabled", True)
    monkeypatch.setattr(config, "gost_proxy_url", "")

    async def theses(*a, **kw):
        raise AssertionError("ProQuest must not run without the institutional proxy")

    async def oa(query, limit=10, **kw):
        return {"results": []}

    monkeypatch.setattr(proquest, "search_theses", theses)
    monkeypatch.setattr(apis, "openalex_search", oa)
    diag: dict = {}
    await core_search.search_papers("platform audits", diagnostics=diag)
    assert "proquest_theses" not in diag["counts"]
