"""Regression tests for queue liveness, text revisions and patient acquisition."""

import asyncio
import gc
import json
import struct
from unittest.mock import AsyncMock

import pytest
import fitz

from academic_mcp import pdf_extractor, pdf_work, server, text_cache
from academic_mcp.core import fetch, fetch_jobs, in_article
from academic_mcp.core.highlights import load_charmap, offsets_to_pdf_rects
from academic_mcp.core.passages import align_hit


async def test_doi_lock_stays_registered_while_waiter_wakes():
    lock = await fetch._get_doi_lock("10.1234/concurrency")
    await lock.acquire()
    waiter = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()
    assert await fetch._get_doi_lock("10.1234/concurrency") is lock
    await waiter
    assert await fetch._get_doi_lock("10.1234/concurrency") is lock
    lock.release()
    del waiter, lock
    gc.collect()
    assert "10.1234/concurrency" not in fetch._doi_locks


def test_failed_atomic_write_retains_previous_article(tmp_path, monkeypatch):
    monkeypatch.setattr(text_cache.config, "pdf_cache_dir", tmp_path)
    text_cache.put_cached("10.1234/atomic", "Original", "pdf", [])
    original = text_cache._cache_path("10.1234/atomic").read_bytes()

    def fail(source, target):
        raise OSError("disk write failed")

    monkeypatch.setattr(type(tmp_path), "replace", fail)
    with pytest.raises(OSError, match="disk write failed"):
        text_cache.put_cached("10.1234/atomic", "Replacement", "pdf", [])
    assert text_cache._cache_path("10.1234/atomic").read_bytes() == original
    assert len(list(tmp_path.iterdir())) == 1


async def test_equal_length_text_replacement_invalidates_bm25(monkeypatch):
    article = text_cache.CachedArticle("10.1234/bm25", "alpha " * 100 + "filler " * 1000, "pdf")
    monkeypatch.setattr(fetch, "verified_cached", AsyncMock(side_effect=lambda _: article))
    in_article._bm25_cache.clear()
    assert (await in_article.search_in_article(article.doi, ["alpha concept"])).term_results[0].matches
    article.text = article.text.replace("alpha", "omega")
    assert not (await in_article.search_in_article(article.doi, ["alpha concept"])).term_results[0].matches


async def test_response_wait_and_old_article_deadline_do_not_cancel_retrieval(monkeypatch):
    monkeypatch.setenv("ARTICLE_FETCH_TIMEOUT_SECONDS", "0.001")
    release = asyncio.Event()
    calls = 0

    async def acquire():
        nonlocal calls
        calls += 1
        await release.wait()
        return "important file"

    done, _ = await fetch_jobs.wait_for_result("slow", acquire, 0.01)
    assert not done
    assert fetch_jobs.status("slow")["state"] == "running"
    done, _ = await fetch_jobs.wait_for_result("slow", acquire, 0.01)
    assert not done and calls == 1
    release.set()
    assert await fetch_jobs.wait_for_result("slow", acquire, 0) == (True, "important file")


async def test_client_disconnect_does_not_cancel_shared_job():
    started, release = asyncio.Event(), asyncio.Event()

    async def acquire():
        started.set()
        await release.wait()
        return "file"

    client = asyncio.create_task(fetch_jobs.wait_for_result("disconnect", acquire, 0))
    await started.wait()
    client.cancel()
    with pytest.raises(asyncio.CancelledError):
        await client
    assert not fetch_jobs._jobs["disconnect"][0].cancelled()
    release.set()
    assert await fetch_jobs.wait_for_result("disconnect", acquire, 0) == (True, "file")


async def test_mcp_pending_response_can_be_collected_without_refetching(monkeypatch):
    monkeypatch.setenv("FETCH_RESPONSE_WAIT_SECONDS", "0.001")
    release = asyncio.Event()

    async def acquire(args):
        await release.wait()
        return [server.TextContent(type="text", text="complete article")]

    mock = AsyncMock(side_effect=acquire)
    monkeypatch.setattr(server, "_fetch_pdf_response", mock)
    args = {"doi": "10.1234/patient"}
    assert "not a retrieval failure" in (await server._handle_fetch_pdf(args))[0].text
    release.set()
    assert (await server._handle_fetch_pdf(args))[0].text == "complete article"
    assert mock.await_count == 1


async def test_slow_search_finishes_all_sources_after_response_wait(monkeypatch):
    monkeypatch.setenv("SEARCH_RESPONSE_WAIT_SECONDS", "0.001")
    release = asyncio.Event()

    async def comprehensive(args):
        await release.wait()
        return [server.TextContent(type="text", text="complete merged results")]

    mocked = AsyncMock(side_effect=comprehensive)
    monkeypatch.setattr(server, "_search_response", mocked)
    args = {"query": "important comprehensive research"}
    pending = await server._handle_search(args)
    assert "search continues" in pending[0].text
    release.set()
    assert (await server._handle_search(args))[0].text == "complete merged results"
    assert mocked.await_count == 1


async def test_batch_does_not_consume_slots_needed_by_its_individual_jobs(monkeypatch):
    monkeypatch.setenv("BATCH_FETCH_WAIT_SECONDS", "0.001")
    release = asyncio.Event()
    started = set()

    async def acquire(args):
        started.add(args["doi"])
        await release.wait()
        return [server.TextContent(type="text", text="ready")]

    monkeypatch.setattr(server, "_fetch_pdf_response", acquire)
    monkeypatch.setattr(text_cache, "get_cached", lambda doi: None)
    args = {"dois": [f"10.1234/parallel-{i}" for i in range(4)]}
    await server._handle_batch_sections(args)
    for _ in range(20):
        if len(started) == 4:
            break
        await asyncio.sleep(0)
    assert len(started) == 4
    release.set()
    await asyncio.gather(*(task for task, _ in list(fetch_jobs._jobs.values())))


def test_cache_key_cannot_escape_cache_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(text_cache.config, "pdf_cache_dir", tmp_path)
    assert text_cache.load_by_cache_key("../../other-cache") is None


def test_markdown_charmap_maps_both_pages_and_ignores_formatting(tmp_path):
    path = tmp_path / "two-pages.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Hello World")
        pdf.new_page().insert_text((50, 50), "Second page content")
        pdf.save(path)
    text = "# **Hello World**\n\nSecond page content"
    data = pdf_extractor.build_charmap_bytes(path, text, markdown=True)
    assert len(data) == len(text) * 18
    assert struct.unpack_from(">Hffff", data, text.index("Hello") * 18)[1] > 0
    assert struct.unpack_from(">Hffff", data, text.index("Second") * 18)[0] == 1
    assert data[:18] == bytes(18)
    # Exercise the default extraction worker, not just the alignment helper.
    result = pdf_work._extract(path, True)
    assert len(result["_charmap"]) == len(result["text"]) * 18


def test_stale_and_legacy_charmaps_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(text_cache.config, "pdf_cache_dir", tmp_path)
    doi, text = "10.1234/map", "hello"
    article = text_cache.put_cached(doi, text, "pdf", [])
    key = text_cache._cache_key(doi)
    data = struct.pack(">Hffff", 0, 1, 2, 3, 4) * len(text)
    text_cache.charmap_path(key).write_bytes(data)
    assert load_charmap(key, article) is None
    text_cache.put_charmap(key, text, data)
    assert offsets_to_pdf_rects(key, [(0, 5)])
    text_cache.put_cached(doi, "world", "pdf", [])
    assert offsets_to_pdf_rects(key, [(0, 5)]) == []


def test_semantic_offsets_realign_or_become_unavailable():
    text = "A new preface. A distinctive passage about research methods. End."
    article = text_cache.CachedArticle("10.1234/passage", text, "pdf")
    snippet = "A distinctive passage about research methods."
    hit = {"char_start": 0, "char_end": 20, "content_hash": "old", "snippet": "Title\n\n" + snippet}
    aligned = align_hit(hit, article)
    assert aligned["offsets_valid"]
    assert text[aligned["char_start"]:aligned["char_end"]] == snippet
    assert text_cache.content_hash(text) in aligned["passage_id"]
    assert not align_hit({**hit, "snippet": "An absent passage that cannot be found"}, article)["offsets_valid"]
    ambiguous = text_cache.CachedArticle(article.doi, snippet + snippet, "pdf")
    assert not align_hit(hit, ambiguous)["offsets_valid"]


async def test_range_request_cannot_silently_use_a_different_text_revision(monkeypatch):
    from academic_mcp.core.types import ArticleId, FetchedArticle
    result = FetchedArticle(doi="10.1234/revision", text="A current passage", source="pdf", metadata={"content_hash": "current"})
    monkeypatch.setattr(fetch, "_fetch_article", AsyncMock(return_value=result))
    stale = await fetch.fetch_article(ArticleId(doi=result.doi), mode="range", expected_content_hash="old")
    assert stale.error.startswith("text_changed:") and not stale.text
    current = await fetch.fetch_article(ArticleId(doi=result.doi), mode="range", expected_content_hash="current")
    assert current.text == result.text and not current.error


async def test_mcp_transport_advertises_and_executes_new_inputs(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from academic_mcp.core.types import FetchedArticle

    mocked = AsyncMock(return_value=FetchedArticle(doi="isbn:9780198818748", text="Text", mode="full"))
    monkeypatch.setattr(fetch, "fetch_article", mocked)
    async with create_connected_server_and_client_session(server.server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert {"isbn", "ref", "expected_content_hash"} <= tools["fetch_fulltext"].inputSchema["properties"].keys()
        assert "defer" in tools["browser_acquisition"].inputSchema["properties"]["action"]["enum"]
        result = await client.call_tool("fetch_fulltext", {"isbn": "9780198818748", "mode": "full"})
        assert not result.isError
    assert mocked.call_args.args[0].isbn == "9780198818748"


def test_tool_contract_detects_plugin_drift():
    from academic_mcp.tool_contract import contract, differences
    live = contract()
    assert differences(live) == {"missing": [], "extra": [], "changed": []}
    old = json.loads(json.dumps(live))
    old["tools"] = [t for t in old["tools"] if t["name"] != "fetch_document"]
    paper = next(t for t in old["tools"] if t["name"] == "fetch_fulltext")
    paper["inputSchema"]["properties"].pop("isbn")
    diff = differences(old)
    assert "fetch_document" in diff["missing"] and "fetch_fulltext" in diff["changed"]
