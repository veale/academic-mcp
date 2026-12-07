"""Webapp API routes added for the refreshed interface: capabilities, search
shaping and diagnostics, Dimensions full text, merged citations, article
failures with hints, documents, export, health and feedback."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp.config import config  # noqa: E402
from academic_mcp.core.types import CitationsResult, FetchedArticle, SearchHit  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "k")
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    import academic_mcp.http.auth as auth_mod
    importlib.reload(auth_mod)
    import academic_mcp.http.app as app_mod
    importlib.reload(app_mod)
    app = app_mod.create_webapp()
    from httpx import ASGITransport, AsyncClient
    # Every route but login needs the session cookie.
    cookie = auth_mod.make_session_cookie()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       cookies={auth_mod._COOKIE_NAME: cookie})


def _hit(title, doi, in_zotero=False):
    return SearchHit(title=title, doi=doi, in_zotero=in_zotero, found_in=["openalex"])


async def test_routes_require_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "k")
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    import academic_mcp.http.app as app_mod
    importlib.reload(app_mod)
    from httpx import ASGITransport, AsyncClient
    async with AsyncClient(transport=ASGITransport(app=app_mod.create_webapp()), base_url="http://t") as c:
        for path in ("/api/capabilities", "/api/fulltext?q=x", "/api/feedback", "/api/sources/health"):
            assert (await c.get(path)).status_code == 401, path


async def test_capabilities(client, monkeypatch):
    monkeypatch.setattr(config, "dimensions_api_key", "x")
    monkeypatch.setattr(config, "overton_api_key", "")
    async with client as c:
        caps = (await c.get("/api/capabilities")).json()
    assert caps["dimensions"] is True and caps["overton"] is False and "reranker" in caps


async def test_pending_article_is_not_a_failure_and_later_becomes_available(client, monkeypatch):
    import asyncio
    from academic_mcp.core import fetch
    from academic_mcp.core.types import FetchedArticle
    monkeypatch.setenv("FETCH_RESPONSE_WAIT_SECONDS", "0.001")
    release = asyncio.Event()

    async def acquire(*args, **kwargs):
        await release.wait()
        return FetchedArticle(doi="10.1234/patient", cache_key="patient", source="web", word_count=500)

    mocked = AsyncMock(side_effect=acquire)
    monkeypatch.setattr(fetch, "fetch_article", mocked)
    async with client as c:
        first = (await c.get("/api/article", params={"doi": "10.1234/patient"})).json()
        assert first["pending"] and first["error"] is None and first["fetch_job"]["id"]
        release.set()
        second = (await c.get("/api/article", params={"doi": "10.1234/patient"})).json()
        assert not second["pending"] and second["word_count"] == 500
    assert mocked.await_count == 1


async def test_pending_search_is_not_reported_as_empty_results(client, monkeypatch):
    import asyncio
    from academic_mcp.core import search
    monkeypatch.setenv("SEARCH_RESPONSE_WAIT_SECONDS", "0.001")
    release = asyncio.Event()

    async def collect(**kwargs):
        await release.wait()
        return [_hit("Late but relevant", "10.1234/late")]

    mocked = AsyncMock(side_effect=collect)
    monkeypatch.setattr(search, "search_papers", mocked)
    monkeypatch.setattr(config, "overton_api_key", "")
    async with client as c:
        first = (await c.get("/api/search", params={"q": "comprehensive research"})).json()
        assert first["pending"] and first["fetch_job"]["id"]
        release.set()
        second = (await c.get("/api/search", params={"q": "comprehensive research"})).json()
        assert not second["pending"] and second["results"][0]["doi"] == "10.1234/late"
    assert mocked.await_count == 1


async def test_html_response_sandboxes_original_publisher_code(client, tmp_path, monkeypatch):
    from academic_mcp import text_cache
    monkeypatch.setattr(text_cache.config, "pdf_cache_dir", tmp_path)
    html = tmp_path / "publisher.html"
    html.write_text("<article>Article</article><script>window.injected=true</script>")
    text_cache.put_cached("10.1234/html", "Article", "browser", [], html_path=str(html))
    async with client as c:
        response = await c.get("/api/article/html", params={"cache_key": text_cache._cache_key("10.1234/html")})
    assert response.status_code == 200
    assert response.headers["content-security-policy"].startswith("sandbox;")
    assert "allow-scripts" not in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_tool_contract_and_acquisition_routes_are_authenticated(client, monkeypatch):
    from academic_mcp import browser_acquisition
    monkeypatch.setattr(browser_acquisition, "status", AsyncMock(return_value={"jobs": [], "counts": {}}))
    monkeypatch.setattr(browser_acquisition, "control", AsyncMock(return_value={"state": "deferred"}))
    async with client as c:
        schema = (await c.get("/api/tool-contract")).json()
        assert len(schema["sha256"]) == 64
        assert any(t["name"] == "fetch_fulltext" for t in schema["tools"])
        assert (await c.get("/api/acquisition")).json()["jobs"] == []
        response = await c.post("/api/acquisition/test", json={"action": "defer"})
        assert response.json()["state"] == "deferred"
        c.cookies.clear()
        assert (await c.get("/api/tool-contract")).status_code == 401
        assert (await c.post("/api/acquisition/test", json={"action": "defer"})).status_code == 401


async def test_search_splits_caps_and_reports_diagnostics(client, monkeypatch):
    from academic_mcp.core import search as core_search

    async def fake(**kw):
        kw["diagnostics"].update({"domain": "law", "law_auto_reason": "the query mentions 'GDPR'",
                                  "timings": {"openalex": 1.0}, "counts": {"openalex": 3}})
        assert kw["domain_hint"] == "auto" and kw["semantic_query"] == "why?"
        return [_hit("L1", "10.1/l1", True), _hit("L2", "10.1/l2", True), _hit("E1", "10.1/e1"),
                _hit("E2", "10.1/e2"), _hit("E3", "10.1/e3")]

    monkeypatch.setattr(core_search, "search_papers", fake)
    monkeypatch.setattr(config, "overton_api_key", "")
    async with client as c:
        body = (await c.get("/api/search", params={"q": "gdpr", "limit": 2, "semantic_query": "why?"})).json()
        assert (await c.get("/api/search", params={"q": "x", "domain_hint": "medicine"})).status_code == 422
    assert [r["title"] for r in body["results"]] == ["L1", "L2", "E1", "E2"]
    assert body["diagnostics"]["law_auto_reason"].startswith("the query")


async def test_fulltext_folds_versions_and_reports_errors(client, monkeypatch):
    from academic_mcp import dimensions, zotero

    monkeypatch.setattr(config, "dimensions_api_key", "x")
    monkeypatch.setattr(zotero, "get_doi_index", AsyncMock(return_value=set()))
    title = "Adtech and Real-Time Bidding under European Data Protection Law"
    pubs = [dimensions.parse_pub({"id": "p1", "doi": "10.2139/ssrn.1", "title": title, "type": "preprint"}),
            dimensions.parse_pub({"id": "p2", "doi": "10.1017/glj.2022.18", "title": title, "type": "article"})]
    search = AsyncMock(return_value=dimensions.SearchPage(total=2, pubs=pubs, by_year=[(2022, 2)]))
    monkeypatch.setattr(dimensions, "search", search)
    async with client as c:
        body = (await c.get("/api/fulltext", params={"q": '"real-time bidding"', "by_year": "true"})).json()
        err = (await c.get("/api/fulltext", params={"q": '"open'})).json()
        assert (await c.get("/api/fulltext")).status_code == 422
    assert body["folded"] == 1 and [r["doi"] for r in body["results"]] == ["10.1017/glj.2022.18"]
    assert body["by_year"] == [[2022, 2]] and search.await_args.kwargs["by_year"]
    assert "Unbalanced" in err["error"]


async def test_citations_pass_keywords_in(client, monkeypatch):
    from academic_mcp.core import citations

    fake = AsyncMock(return_value=CitationsResult(doi="10.1/x", direction="citations", total=0, items=[],
                                                   totals={"openalex": 0, "dimensions": 0}))
    monkeypatch.setattr(citations, "get_citations", fake)
    async with client as c:
        body = (await c.get("/api/citations", params={"doi": "10.1/x", "direction": "in",
                                                      "keywords": "Article 22", "keywords_in": "full_text"})).json()
    assert fake.await_args.kwargs["keywords_in"] == "full_text" and body["totals"]["dimensions"] == 0


async def test_article_failure_is_200_with_hints(client, monkeypatch):
    from academic_mcp.core import fetch

    failed = FetchedArticle(doi="10.1/closed", error="Full text unavailable", source="",
                            failure_hints=["\nWhat each source returned:\n  - x [y]: 403\n"],
                            browser_acquisition={"id": "j1", "state": "queued"})
    monkeypatch.setattr(fetch, "fetch_article", AsyncMock(return_value=failed))
    async with client as c:
        resp = await c.get("/api/article", params={"doi": "10.1/closed"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] == "Full text unavailable" and body["cache_key"] == ""
    assert "403" in body["failure_hints"][0] and body["browser_acquisition"]["id"] == "j1"


async def test_article_accepts_isbn(client, monkeypatch):
    from academic_mcp.core import fetch

    fake = AsyncMock(return_value=FetchedArticle(doi="isbn:9780198818748", error="nope", source=""))
    monkeypatch.setattr(fetch, "fetch_article", fake)
    async with client as c:
        await c.get("/api/article", params={"isbn": "978-0-19-881874-8"})
    assert fake.await_args.args[0].isbn == "978-0-19-881874-8"


async def test_zotero_save_filters_fields(client, monkeypatch):
    from academic_mcp.core import zotero_save

    fake = AsyncMock(return_value=zotero_save.SaveResult(saved=1, items=[
        zotero_save.SavedItem(doi="10.1/x", status="saved", zotero_key="ABCD1234")]))
    monkeypatch.setattr(zotero_save, "save_items", fake)
    async with client as c:
        body = (await c.post("/api/zotero/save", json={"items": [
            {"doi": "10.1/x", "title": "T", "evil": "drop me"}]})).json()
    assert fake.await_args.args[0] == [{"doi": "10.1/x", "title": "T"}]
    assert body["saved"] == 1 and body["items"][0]["zotero_key"] == "ABCD1234"


async def test_export_and_feedback_and_health(client, monkeypatch):
    from academic_mcp import feedback, source_health
    from academic_mcp.core import export

    monkeypatch.setattr(export, "citations_for_dois", AsyncMock(return_value=("@article{x}", ["10.9/none"])))
    monkeypatch.setattr(feedback, "list_items", lambda status, limit: [{"id": "f1", "status": status}])
    monkeypatch.setattr(source_health, "run", AsyncMock(return_value=[
        source_health.ProbeResult("crossref", "ok", 0.2, "fine")]))
    async with client as c:
        exp = (await c.get("/api/export", params={"dois": "10.1/x,10.9/none"})).json()
        fb = (await c.get("/api/feedback", params={"status": "all"})).json()
        run = (await c.post("/api/sources/health/run", json={"full": False})).json()
        last = (await c.get("/api/sources/health")).json()
    assert exp == {"text": "@article{x}", "unresolved": ["10.9/none"]}
    assert fb == [{"id": "f1", "status": None}]
    assert run["results"][0]["status"] == "ok" and last["results"] == run["results"]
