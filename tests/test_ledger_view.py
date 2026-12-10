"""Research report view: UI resource, app-only tools, citations and exports."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import ReadResourceRequestParams, TextContent

from academic_mcp import ledger, ledger_actions, server

GOLDEN = Path(__file__).parent / "golden" / "ledger"

CSL_ARTICLE = {
    "id": "x", "type": "article-journal",
    "title": "Demystifying the Draft EU Artificial Intelligence Act",
    "author": [{"family": "Veale", "given": "Michael"}, {"family": "Zuiderveen Borgesius", "given": "Frederik"}],
    "container-title": "Computer Law Review International", "volume": "22", "issue": "4", "page": "97-112",
    "issued": {"date-parts": [[2021]]}, "DOI": "10.9785/cri-2021-220402",
}
CSL_BOOK = {"id": "b", "type": "book", "title": "The Rule of Law", "author": [{"family": "Bingham", "given": "Tom"}],
            "publisher": "Allen Lane", "issued": {"date-parts": [[2010]]}}


def _ctx(owner=None):
    req = SimpleNamespace(scope={"academic_mcp.task_owner": owner}) if owner else None
    return SimpleNamespace(request=req, meta={}, protocol_version="test", session=None)


async def _call(name, owner=None, **arguments):
    return await server._call_tool_rpc(_ctx(owner), SimpleNamespace(name=name, arguments=arguments))


def _hit(doi, title, **kw):
    return SimpleNamespace(doi=doi, title=title, authors=["Ada Lovelace"], year=2020, venue="J", url=None,
                           zotero_key=kw.get("zotero_key"), in_zotero=bool(kw.get("zotero_key")),
                           has_oa_pdf=False, retracted=False, found_in=["openalex"], abstract="Abs.",
                           zotero_library_type=None, zotero_group_id=None)


@pytest.fixture
async def report(monkeypatch):
    """A ledger with three papers: one fetched, one failed, one only listed."""
    async def fake_search(args):
        ledger.note_discovery([_hit("10.1/ok", "Fetched paper"), _hit("10.1/bad", "Failed paper"),
                               _hit(None, "Listed only")], args["query"], abstracts_sent=False)
        from academic_mcp.core.types import FetchedArticle
        ledger.note_acquisition(FetchedArticle(doi="10.1/ok", source="unpaywall", text="t", total_chars=10),
                                [], [], requested={"doi": "10.1/ok"})
        ledger.note_acquisition(FetchedArticle(doi="10.1/bad", error="no"),
                                [{"url": "https://x/y.pdf", "via": "direct", "result": "HTTP 403"}], [],
                                requested={"doi": "10.1/bad"})
        return [TextContent(type="text", text="ok")]

    monkeypatch.setattr(server, "_handle_search", fake_search)
    result = await _call("search_papers", query="q")
    lid = result.content[-1].text.rsplit(" ", 1)[-1]
    rows = {r["title"]: r for r in ledger.build_report("local-stdio", [lid])["rows"]}
    return lid, rows


# ── resource and tool metadata ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_ui_resource_is_declared_and_served():
    listed = await server._list_resources_rpc(None, None)
    res = listed.resources[0]
    assert str(res.uri) == "ui://academic/ledger" and res.mime_type == "text/html;profile=mcp-app"
    read = await server._read_resource_rpc(None, ReadResourceRequestParams(uri="ui://academic/ledger"))
    content = read.contents[0].model_dump(by_alias=True, mode="json")
    assert content["mimeType"] == "text/html;profile=mcp-app"
    assert content["text"].lstrip().lower().startswith("<!doctype html>")
    ui = content["_meta"]["ui"]
    assert ui["permissions"] == {"clipboardWrite": {}}
    assert ui["csp"]["connectDomains"] == [] and ui["prefersBorder"] is True
    from mcp.shared.exceptions import MCPError
    with pytest.raises(MCPError):
        await server._read_resource_rpc(None, ReadResourceRequestParams(uri="ui://academic/other"))


def test_tool_linkage_and_visibility():
    tools = {t.name: t for t in server.TOOLS}
    assert tools["show_research_report"].meta == {"ui": {"resourceUri": "ui://academic/ledger"}}
    for name in ("ledger_get", "ledger_paper_detail", "zotero_recheck", "cite_biblatex",
                 "cite_oscola_note", "export_failed"):
        assert tools[name].meta["ui"]["visibility"] == ["app"]
        assert "ledger_id" not in tools[name].input_schema["properties"]
    assert tools["ledger_get"].annotations.read_only_hint is True
    assert "ui" in server.server.get_capabilities().extensions.__str__() or \
        "io.modelcontextprotocol/ui" in (server.server.extensions or {})


# ── app-only tools ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ledger_get_pages_filters_and_owner(report):
    lid, rows = report
    page = (await _call("ledger_get", ledger_ids=[lid])).structured_content
    assert page["papers_total"] == 3 and page["counts"]["failed"] == 1
    assert page["failed_ids"] == [rows["Failed paper"]["paper_id"]]
    assert {"stages", "events"}.isdisjoint(page["rows"][0])  # compact
    failed = (await _call("ledger_get", ledger_ids=[lid], status=["failed"])).structured_content
    assert [r["title"] for r in failed["rows"]] == ["Failed paper"]
    q = (await _call("ledger_get", ledger_ids=[lid], q="listed")).structured_content
    assert q["matching"] == 1
    paged = (await _call("ledger_get", ledger_ids=[lid], page_size=10, page=5)).structured_content
    assert paged["page"] == 1  # clamped
    denied = await _call("ledger_get", owner="bearer:someone", ledger_ids=[lid])
    assert denied.is_error


@pytest.mark.asyncio
async def test_paper_detail_and_validation(report):
    lid, rows = report
    pid = rows["Failed paper"]["paper_id"]
    detail = (await _call("ledger_paper_detail", ledger_ids=[lid], paper_id=pid)).structured_content
    acq = [e for e in detail["events"] if e["kind"] == "acquisition"][0]["data"]
    assert acq["stages"][0]["reason"] == "http_403"
    assert (await _call("ledger_paper_detail", ledger_ids=[lid], paper_id="../etc")).is_error
    bad = await _call("cite_biblatex", ledger_ids=[lid], paper_ids=["p000000000000"])
    assert bad.is_error and "not in this report" in bad.content[0].text
    bad = await _call("cite_biblatex", ledger_ids=[lid], paper_ids=["DROP TABLE"])
    assert bad.is_error and "Invalid paper id" in bad.content[0].text


@pytest.mark.asyncio
async def test_zotero_recheck_updates_ledger(report, monkeypatch):
    lid, rows = report
    holdings = {"10.1/bad": {"item_key": "ABCD2345", "library_type": "user", "group_id": None,
                             "attachment_key": "EFGH6789", "citation_key": "", "date_modified": "x"}}

    async def holding(doi):
        return holdings.get(doi)

    async def no_sync():
        return None

    monkeypatch.setattr(ledger_actions, "_holding", holding)
    monkeypatch.setattr(ledger_actions, "_sync_mirror", no_sync)
    ids = [rows["Failed paper"]["paper_id"], rows["Listed only"]["paper_id"]]
    r = (await _call("zotero_recheck", ledger_ids=[lid], paper_ids=ids)).structured_content
    by = {x["paper_id"]: x for x in r["results"]}
    assert by[ids[0]]["attachment"] and by[ids[0]]["zotero_uri"] == "zotero://select/library/items/ABCD2345"
    assert by[ids[1]]["checked"] is False
    assert r["now_with_attachment"] == 1
    row = {x["paper_id"]: x for x in ledger.build_report("local-stdio", [lid])["rows"]}[ids[0]]
    assert row["zotero"]["attachment"] and row["zotero"]["item_key"] == "ABCD2345"


def test_zotero_uri_validation():
    assert ledger_actions.zotero_uri("ABCD2345", "groups/42") == "zotero://select/groups/42/items/ABCD2345"
    assert ledger_actions.zotero_uri("abcd2345", "user") is None
    assert ledger_actions.zotero_uri("ABCD2345/../x", "user") is None


# ── citations ────────────────────────────────────────────────────────────

def _golden(name, text):
    path = GOLDEN / name
    if not path.exists():
        path.write_text(text + "\n", encoding="utf-8")
    assert text + "\n" == path.read_text(encoding="utf-8")


def test_oscola_note_form_uses_full_names():
    plain, rich = ledger_actions.render_note(CSL_ARTICLE)
    assert plain.startswith("Michael Veale and Frederik Zuiderveen Borgesius, ‘Demystifying")
    assert plain.endswith("97 <https://doi.org/10.9785/cri-2021-220402>.")
    _golden("oscola_article.txt", plain)
    plain, rich = ledger_actions.render_note(CSL_BOOK)
    assert "<i>The Rule of Law</i>" in rich
    _golden("oscola_book.txt", plain)


def test_approximate_biblatex_golden():
    key = ledger_actions._bib_key(CSL_ARTICLE, set())
    _golden("biblatex_article.bib", ledger_actions.csl_to_biblatex(CSL_ARTICLE, key))
    _golden("ris_article.ris", ledger_actions.csl_to_ris(CSL_ARTICLE))


@pytest.mark.asyncio
async def test_cite_tools_label_sources(report, monkeypatch):
    lid, rows = report

    async def zitem(row):
        return {"item_key": "ABCD2345", "library": "user", "citation_key": "vealeDemystifying2021",
                "version": "v1"} if row["doi"] == "10.1/ok" else None

    class R:
        status_code = 200
        text = "@article{veale_demystifying_2021,\n  title = {Demystifying}\n}"

        def json(self):
            return {"items": [CSL_ARTICLE]}

    async def web(prefix, path, params):
        return R()

    async def csl_for(row, z):
        return (CSL_ARTICLE, "zotero") if z else (CSL_BOOK, "crossref")

    monkeypatch.setattr(ledger_actions, "_zotero_item_for", zitem)
    monkeypatch.setattr(ledger_actions, "_web_api", web)
    monkeypatch.setattr(ledger_actions, "csl_for", csl_for)
    ids = [rows["Fetched paper"]["paper_id"], rows["Failed paper"]["paper_id"]]
    bib = (await _call("cite_biblatex", ledger_ids=[lid], paper_ids=ids)).structured_content
    assert bib["entries"][0]["text"].startswith("@article{vealeDemystifying2021,")
    assert bib["entries"][0]["source"] == "zotero"
    assert bib["entries"][1]["label"].startswith("approximate") and bib["approximate"] == 1
    assert bib["text"].startswith("% 1 of 2 entries are approximate")
    notes = (await _call("cite_oscola_note", ledger_ids=[lid], paper_ids=ids)).structured_content
    assert notes["entries"][0]["text"].startswith("Michael Veale")
    assert notes["entries"][1]["text"].startswith("Tom Bingham")
    # Cached per item and version: no second rendering for the Zotero item.
    monkeypatch.setattr(ledger_actions, "render_note", lambda csl: (_ for _ in ()).throw(AssertionError))
    again = (await _call("cite_oscola_note", ledger_ids=[lid], paper_ids=ids[:1])).structured_content
    assert again["entries"][0]["text"].startswith("Michael Veale")


@pytest.mark.asyncio
async def test_exports(report, monkeypatch):
    lid, rows = report

    async def csl_for(row, z):
        return CSL_ARTICLE, "crossref"

    monkeypatch.setattr(ledger_actions, "csl_for", csl_for)
    ids = [r["paper_id"] for r in rows.values()]
    dois = (await _call("export_failed", ledger_ids=[lid], paper_ids=ids, format="dois")).structured_content
    assert dois["text"].splitlines() == ["10.1/ok", "10.1/bad"] and len(dois["without_doi"]) == 1
    ris = (await _call("export_failed", ledger_ids=[lid], paper_ids=ids[:1], format="ris")).structured_content
    assert ris["filename"].endswith(".ris") and "DO  - 10.9785/cri-2021-220402" in ris["text"]
    bad = await _call("export_failed", ledger_ids=[lid], paper_ids=ids, format="exe")
    assert bad.is_error


def test_crossref_entities_and_markup_are_plain_text():
    work = {"type": "journal-article", "title": ["Humans forget, <i>machines</i> remember"],
            "container-title": ["Computer Law &amp; Security Review"],
            "author": [{"family": "Fosch Villaronga", "given": "Eduard"}], "issued": {"date-parts": [[2018]]}}
    csl = ledger_actions.crossref_to_csl(work, "10.1016/x")
    assert csl["title"] == "Humans forget, machines remember"
    assert csl["container-title"] == "Computer Law & Security Review"
    bib = ledger_actions.csl_to_biblatex(csl, "k")
    assert "Computer Law \\& Security Review" in bib and "&amp;" not in bib
    plain, _ = ledger_actions.render_note(csl)
    assert "Computer Law & Security Review" in plain
