"""Primo request shape — pinned after Primo began rejecting ``search_scope``."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import apis  # noqa: E402
from academic_mcp.config import config  # noqa: E402


@pytest.fixture(autouse=True)
def primo(monkeypatch):
    monkeypatch.setattr(config, "primo_domain", "primo.example")
    monkeypatch.setattr(config, "primo_vid", "INST:VU")
    monkeypatch.setattr(config, "primo_search_scope", "MyInst_and_CI")
    monkeypatch.setattr(config, "gost_proxy_url", "")
    monkeypatch.setattr(config, "search_cache_ttl", 0)  # bypass ttl_cached


def _capture(monkeypatch, status=200, body=None):
    calls: list[dict] = []

    async def fake(client, method, url, params=None, **kw):
        calls.append(dict(params or {}))
        return httpx.Response(status, json=body if body is not None else {"docs": []},
                              request=httpx.Request(method, url))

    monkeypatch.setattr(apis, "_request_with_retry", fake)
    return calls


async def test_search_sends_scope_not_search_scope(monkeypatch):
    calls = _capture(monkeypatch)
    await apis.primo_search("algorithmic accountability", limit=5, start_year=2020)
    params = calls[0]
    assert params["scope"] == "MyInst_and_CI"
    assert "search_scope" not in params
    assert params["q"] == "any,contains,algorithmic accountability"
    assert params["qInclude"] == "facet_searchcreationdate,exact,[2020 TO 9999]"


async def test_rejected_search_is_a_failure_not_an_empty_result(monkeypatch):
    calls = _capture(monkeypatch, status=400, body={})
    with pytest.raises(apis.PrimoRejected):
        await apis.primo_search("anything")
    assert len(calls) == 1  # a 400 is not retried over another route


async def test_law_search_restricts_by_addtitle(monkeypatch):
    calls = _capture(monkeypatch)
    await apis.primo_search_law_reviews("platform regulation", limit=5)
    assert [c["q"] for c in calls] == [
        "any,contains,platform regulation,AND;addtitle,contains,law",
        "any,contains,platform regulation,AND;addtitle,contains,legal",
    ]
    assert all(c["scope"] == "MyInst_and_CI" and "search_scope" not in c for c in calls)
    assert all(c["qInclude"] == "facet_rtype,exact,articles" for c in calls)
