"""Research ledger: recording, reason codes, delivery accounting, reports."""

import json
from types import SimpleNamespace

import pytest

from academic_mcp import ledger, server
from academic_mcp.core.types import FetchedArticle, FetchMode, Section
from mcp.types import TextContent


def _ctx():
    return SimpleNamespace(request=None, meta={}, protocol_version="test")


async def _call(name, **arguments):
    return await server._call_tool_rpc(_ctx(), SimpleNamespace(name=name, arguments=arguments))


def _ledger_of(result) -> str:
    line = result.content[-1].text.rsplit("\n", 1)[-1]
    assert line.startswith("ledger: L-"), line
    return line.split()[1]


# ── pure helpers ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, code", [
    ("HTTP 401 (login required)", "http_401"),
    ("HTTP 403 (blocked or subscription required)", "http_403"),
    ("HTTP 429 (rate limited)", "rate_limited_429"),
    ("HTTP 404 (not found)", "not_found_404"),
    ("browser got text/html (HTTP 503)", "antibot_challenge"),
    ("Cloudflare challenge page", "antibot_challenge"),
    ("ReadTimeout", "timeout"),
    ("not a PDF (text/html); likely a landing or login page", "paywall_detected"),
    ("Only the abstract could be accessed", "html_abstract_only"),
    ("scanned PDF with no text layer", "scanned_no_text_layer"),
    ("network error: ConnectError", "network_error"),
    ("something odd", "other"),
])
def test_reason_codes(text, code):
    assert ledger.reason_code(text) == code
    assert code in ledger.REASON_CODES


def test_stage_names_from_sources():
    assert ledger.stage_for_source("zotero_local") == "zotero_attachment"
    assert ledger.stage_for_source("sqlite_ft_cache") == "zotero_attachment"
    assert ledger.stage_for_source("unpaywall (cached)") == "cache"
    assert ledger.stage_for_source("core.ac.uk") == "core"
    assert ledger.stage_for_source("html_extraction") == "publisher_html"
    assert ledger.stage_for_source("springer (proxied)") == "proxy"


def test_size_flags():
    assert ledger.size_flags(10_000, None) == []
    assert ledger.size_flags(60_000, None) == ["claude_code_saved_to_file"]
    assert ledger.size_flags(60_000, 200_000) == []
    assert set(ledger.size_flags(160_000, None)) == {
        "claude_code_saved_to_file", "claude_code_token_limit", "claude_ai_saved_to_file"}


def test_paper_keys_prefer_doi_and_normalise():
    k1 = ledger.paper_key(doi="https://doi.org/10.1000/ABC")
    k2 = ledger.paper_key(doi="10.1000/abc", title="Whatever")
    assert k1 == k2 == "doi:10.1000/abc"
    assert ledger.PAPER_ID_RE.match(ledger.paper_id_for(k1))
    assert ledger.paper_key(title="  A Title!  ") == "title:a title"


def test_parse_since():
    assert ledger.parse_since("2h") < ledger.parse_since("1m")
    assert ledger.parse_since("2026-12-01T00:00:00Z").startswith("2026-12-01T00:00:00")
    with pytest.raises(ValueError):
        ledger.parse_since("yesterday")


# ── ownership ────────────────────────────────────────────────────────────

def test_ledger_ids_are_unguessable_and_owner_checked():
    s = ledger.store()
    lid, note = s.resolve(None, "alice")
    assert ledger.LEDGER_ID_RE.match(lid) and note is None
    assert s.resolve(lid, "alice") == (lid, None)
    other, note = s.resolve(lid, "mallory")
    assert other != lid and "not found" in note
    assert s.owned_ledgers("mallory", [lid], None) == []
    assert s.owned_ledgers("alice", [lid, "L-bogus"], None) == [lid]


# ── recording through tools/call ─────────────────────────────────────────

def _hit(doi, title, **kw):
    return SimpleNamespace(doi=doi, title=title, authors=["A. Author"], year=2020, venue="J",
                           url=None, zotero_key=kw.get("zotero_key"), in_zotero=kw.get("in_zotero", False),
                           has_oa_pdf=False, retracted=kw.get("retracted", False), found_in=["openalex"],
                           abstract=kw.get("abstract", "An abstract."), zotero_library_type=None,
                           zotero_group_id=None)


@pytest.mark.asyncio
async def test_search_records_discovery_and_returns_ledger_line(monkeypatch):
    async def fake_search(args):
        from academic_mcp import ledger as L
        L.note_discovery([_hit("10.1/a", "Paper A", in_zotero=True, zotero_key="ABCD1234"),
                          _hit("10.1/b", "Paper B", retracted=True)],
                         args["query"], abstracts_sent=True)
        return [TextContent(type="text", text="Found 2 papers")]

    monkeypatch.setattr(server, "_handle_search", fake_search)
    first = await _call("search_papers", query="privacy law")
    lid = _ledger_of(first)
    # The model passes it back; the handler never sees ledger_id.
    seen = {}

    async def spy(args):
        seen.update(args)
        return [TextContent(type="text", text="ok")]

    monkeypatch.setattr(server, "_handle_search", spy)
    second = await _call("search_papers", query="more", ledger_id=lid)
    assert _ledger_of(second) == lid
    assert "ledger_id" not in seen

    report = ledger.build_report("local-stdio", [lid])
    rows = {r["doi"]: r for r in report["rows"]}
    assert rows["10.1/a"]["status"] == "abstract_only"
    assert rows["10.1/a"]["zotero"]["present"] and rows["10.1/a"]["zotero"]["item_key"] == "ABCD1234"
    assert rows["10.1/b"]["retraction"]["status"] == "retracted"
    assert rows["10.1/a"]["queries"] == ["privacy law"]
    assert report["calls"] == 2
    assert report["schemaVersion"] == ledger.SCHEMA_VERSION


def _fa(**kw):
    base = dict(doi="10.1/x", source="unpaywall", text="x" * 1000, total_chars=4000,
                metadata={"title": "Paper X", "authors": ["B"], "year": "2021"})
    base.update(kw)
    return FetchedArticle(**base)


@pytest.mark.asyncio
async def test_fetch_full_text_delivery_and_status(monkeypatch):
    async def fake_fetch(args):
        from academic_mcp import ledger as L
        fa = _fa(mode=FetchMode.full)
        L.note_acquisition(fa, [{"url": "https://pub.example/x.pdf", "via": "direct",
                                 "result": "HTTP 403 (blocked or subscription required)"}], [],
                           requested={"doi": "10.1/x"})
        return server._format_fetched_for_mcp(fa)

    monkeypatch.setattr(server, "_handle_fetch_pdf", fake_fetch)
    result = await _call("fetch_fulltext", doi="10.1/x")
    # The delivery record is harvested and not leaked to the client.
    assert all(not (c.meta or {}).get(server.DELIVERY_META) for c in result.content)
    lid = _ledger_of(result)
    row = ledger.build_report("local-stdio", [lid])["rows"][0]
    assert row["status"] == "fetched_now"
    assert row["sent"]["kind"] == "full_text"
    assert row["sent"]["pct"] == 25.0
    assert row["sent"]["total_chars"] == 4000
    detail = ledger.paper_detail("local-stdio", [lid], row["paper_id"])
    acq = next(e for e in detail["events"] if e["kind"] == "acquisition")["data"]
    assert [s["stage"] for s in acq["stages"]] == ["pdf_url", "unpaywall_oa"]
    assert acq["stages"][0]["reason"] == "http_403"
    assert acq["stages"][0]["url"] == "https://pub.example/x.pdf"
    assert ledger.paper_detail("mallory", [lid], row["paper_id"]) is None


@pytest.mark.asyncio
async def test_failed_fetch_records_reason_and_no_delivery(monkeypatch):
    async def fake_fetch(args):
        from academic_mcp import ledger as L
        fa = FetchedArticle(doi="10.1/f", error="Could not retrieve full text", failure_hints=["x"])
        L.note_acquisition(fa, [{"url": "https://a/x", "via": "browser",
                                 "result": "browser got text/html (HTTP 503)"}],
                           [{"source": "core.ac.uk", "found_title": "Other", "reason": "title"}],
                           requested={"doi": "10.1/f"})
        return server._format_fetched_for_mcp(fa)

    monkeypatch.setattr(server, "_handle_fetch_pdf", fake_fetch)
    lid = _ledger_of(await _call("fetch_fulltext", doi="10.1/f"))
    row = ledger.build_report("local-stdio", [lid])["rows"][0]
    assert row["status"] == "failed"
    assert row["last_reason"] == "identity_mismatch"
    assert row["sent"]["kind"] == "none"


def test_section_and_preview_accounting():
    secs = [Section(title=t, level=2, char_start=i * 100, char_end=i * 100 + 100, word_count=10)
            for i, t in enumerate(["Intro", "Method", "Results"])]
    fa = _fa(mode=FetchMode.section, matched_section=secs[1], available_sections=secs, text="m" * 500)
    d = server._fa_delivery(fa, "text")
    assert d["kind"] == "sections" and d["sections_sent"] == ["Method"]
    assert d["sections_omitted"] == ["Intro", "Results"]
    assert d["pct"] == 12.5
    fa = _fa(mode=FetchMode.sections, available_sections=secs)
    d = server._fa_delivery(fa, "map")
    assert d["kind"] == "section_map" and d["body_chars"] == 0
    assert server._fa_delivery(FetchedArticle(doi="x", error="no"), "") is None


@pytest.mark.asyncio
async def test_truncation_risk_flag(monkeypatch):
    async def big(args):
        fa = _fa(mode=FetchMode.full, text="y" * 60_000, total_chars=60_000)
        return server._format_fetched_for_mcp(fa)

    monkeypatch.setattr(server, "_handle_fetch_pdf", big)
    lid = _ledger_of(await _call("fetch_fulltext", doi="10.1/x"))
    row = ledger.build_report("local-stdio", [lid])["rows"][0]
    assert "claude_code_saved_to_file" in row["sent"]["client_risk"]
    assert ledger.build_report("local-stdio", [lid])["calls_flagged"] == 1


@pytest.mark.asyncio
async def test_pending_acquisition_then_settled():
    scope, token = ledger.begin_call("fetch_fulltext", "u", None, {})
    ledger.note_acquisition_start(doi="10.1/p", prior={"in_cache": True})
    rows = ledger.build_report("u", [scope.ledger_id])["rows"]
    assert rows[0]["status"] == "pending"
    ledger.note_acquisition(_fa(doi="10.1/p", source="unpaywall"), [], [], requested={"doi": "10.1/p"},
                            prior={"in_cache": True})
    ledger.end_call(scope, token, 100, False, [])
    assert ledger.build_report("u", [scope.ledger_id])["rows"][0]["status"] == "cached"


@pytest.mark.asyncio
async def test_zotero_save_and_title_then_doi_merge():
    scope, token = ledger.begin_call("search_papers", "u", None, {})
    ledger.note_discovery([_hit(None, "Untitled Work Z")], "q")
    ledger.note_acquisition(_fa(doi="10.1/z", metadata={"title": "Untitled Work Z"}), [], [],
                            requested={"doi": "10.1/z"})
    ledger.note_zotero_saved(doi="10.1/z", title="Untitled Work Z", item_key="ZZZZ9999", status="saved")
    ledger.end_call(scope, token, 10, False, [])
    report = ledger.build_report("u", [scope.ledger_id])
    assert report["papers_total"] == 1
    row = report["rows"][0]
    assert row["doi"] == "10.1/z" and row["zotero"]["saved_by_academic"]
    assert report["saved_to_zotero"] == 1


@pytest.mark.asyncio
async def test_show_research_report_and_annotate(monkeypatch):
    async def fake_search(args):
        ledger.note_discovery([_hit("10.1/a", "Paper A")], args["query"], abstracts_sent=True)
        return [TextContent(type="text", text="Found")]

    monkeypatch.setattr(server, "_handle_search", fake_search)
    lid = _ledger_of(await _call("search_papers", query="q1"))
    report = await _call("show_research_report", ledger_ids=[lid], title="Test")
    text = report.content[0].text
    assert text.startswith("Test: 1 papers") and f"ledger: {lid}" in text
    assert 3 <= len(text.splitlines()) <= 6
    assert report.structured_content["ledger_ids"] == [lid]
    assert "rows" not in report.structured_content  # bulky data stays behind app-only tools

    ann = await _call("annotate_ledger", ledger_id=lid, used_in_answer=["10.1/A", "10.9/none"])
    assert "Marked 1" in ann.content[0].text and "10.9/none" in ann.content[0].text
    assert ledger.build_report("local-stdio", [lid])["rows"][0]["cited_in_answer"]

    denied = await server._call_tool_rpc(
        SimpleNamespace(request=SimpleNamespace(scope={"academic_mcp.task_owner": "bearer:other"}),
                        meta={}, protocol_version="t"),
        SimpleNamespace(name="annotate_ledger", arguments={"ledger_id": lid, "used_in_answer": ["10.1/a"]}))
    assert denied.is_error


@pytest.mark.asyncio
async def test_report_since_includes_unlinked_calls(monkeypatch):
    async def fake_search(args):
        ledger.note_discovery([_hit(f"10.1/{args['query']}", args["query"])], args["query"])
        return [TextContent(type="text", text="Found")]

    monkeypatch.setattr(server, "_handle_search", fake_search)
    await _call("search_papers", query="one")
    await _call("search_papers", query="two")  # model forgot ledger_id
    report = ledger.build_report("local-stdio", [], since="1h")
    assert report["papers_total"] == 2 and len(report["ledger_ids"]) == 2
    assert ledger.build_report("someone-else", [], since="1h")["papers_total"] == 0


@pytest.mark.asyncio
async def test_ledger_failure_never_breaks_the_tool(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(ledger, "store", boom)

    async def fake_search(args):
        ledger.note_discovery([_hit("10.1/a", "A")], "q")
        return [TextContent(type="text", text="Found")]

    monkeypatch.setattr(server, "_handle_search", fake_search)
    result = await _call("search_papers", query="q")
    assert result.content[0].text == "Found" and not result.is_error


@pytest.mark.asyncio
async def test_non_ledger_tools_unchanged(monkeypatch):
    monkeypatch.setattr(server.feedback, "list_items", lambda status, limit: [])
    result = await _call("list_feedback")
    assert "ledger:" not in result.content[0].text


@pytest.mark.asyncio
async def test_background_prewarm_failure_is_not_a_failure():
    scope, token = ledger.begin_call("search_papers", "u", None, {})
    ledger.note_discovery([_hit("10.1/w", "Warm")], "q", abstracts_sent=True)
    ledger.end_call(scope, token, 10, False, [])

    async def prewarm():
        ledger.mark_background()
        ledger.note_acquisition_start(doi="10.1/w")
        ledger.note_acquisition(FetchedArticle(doi="10.1/w", error="HTTP 403"), [], [], requested={"doi": "10.1/w"})

    token = ledger._scope.set(scope)  # the prewarm task inherits the call's context
    import asyncio
    await asyncio.create_task(prewarm())
    ledger._scope.reset(token)
    row = ledger.build_report("u", [scope.ledger_id])["rows"][0]
    assert row["status"] == "abstract_only"
    detail = ledger.paper_detail("u", [scope.ledger_id], row["paper_id"])
    assert any(e["kind"] == "acquisition" and e["data"]["background"] for e in detail["events"])


@pytest.mark.asyncio
async def test_search_records_only_displayed_hits(monkeypatch):
    from academic_mcp.core.types import SearchHit
    hits = [SearchHit(doi=f"10.1/{i}", title=f"Paper {i}", abstract="A" * 600, found_in=["openalex"])
            for i in range(12)]

    async def collect(args, diagnostics=None):
        return hits

    monkeypatch.setattr(server, "_collect_search_results", collect)
    monkeypatch.setattr(server.overton, "available", lambda: False)
    result = await _call("search_papers", query="q", limit=5, semantic=False)
    lid = _ledger_of(result)
    report = ledger.build_report("local-stdio", [lid])
    assert report["papers_total"] == 5
    assert report["rows"][0]["sent"]["body_chars"] == 400  # the abstract is cut at 400 in the listing


@pytest.mark.asyncio
async def test_titles_and_venues_are_plain_text():
    scope, token = ledger.begin_call("search_papers", "u", None, {})
    hit = _hit("10.1/e", "On <i>Entities</i> &amp; Tags")
    hit.venue = "Law &amp; Security"
    ledger.note_discovery([hit], "q")
    ledger.end_call(scope, token, 1, False, [])
    row = ledger.build_report("u", [scope.ledger_id])["rows"][0]
    assert row["title"] == "On Entities & Tags" and row["venue"] == "Law & Security"


@pytest.mark.asyncio
async def test_doi_less_zotero_item_is_one_paper():
    scope, token = ledger.begin_call("search_papers", "u", None, {})
    ledger.note_discovery([_hit(None, "A DOI-less chapter", zotero_key="V9EFIU9A", in_zotero=True)], "q")
    ledger.note_acquisition_start(zotero_key="V9EFIU9A")
    ledger.note_acquisition(FetchedArticle(doi="zotero:V9EFIU9A", source="zotero_local", text="t",
                                           metadata={"zotero_key": "V9EFIU9A"}),
                            [], [], requested={"zotero_key": "V9EFIU9A"})
    ledger.end_call(scope, token, 1, False, [])
    rows = ledger.build_report("u", [scope.ledger_id])["rows"]
    assert len(rows) == 1 and rows[0]["title"] == "A DOI-less chapter" and rows[0]["status"] == "in_zotero"
