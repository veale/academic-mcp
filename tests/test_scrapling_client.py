"""The shared Scrapling client: auth everywhere, readable errors."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import scrapling_client  # noqa: E402
from academic_mcp.config import config  # noqa: E402

SRC = Path(__file__).parent.parent / "src" / "academic_mcp"


def test_no_module_opens_its_own_scrapling_connection():
    """Every Scrapling connection must go through scrapling_client (auth, timeouts)."""
    offenders = []
    for path in SRC.rglob("*.py"):
        if path.name == "scrapling_client.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"\bstreamable_?http_client\b", text):
            offenders.append(str(path.relative_to(SRC)))
    assert offenders == [], f"open Scrapling sessions via scrapling_client.scrapling_session: {offenders}"


def test_auth_headers(monkeypatch):
    monkeypatch.setattr(config, "scrapling_mcp_auth_token", " tok ")
    assert scrapling_client.auth_headers() == {"Authorization": "Bearer tok"}
    monkeypatch.setattr(config, "scrapling_mcp_auth_token", "")
    assert scrapling_client.auth_headers() is None


def test_describe_error_unwraps_task_groups():
    req = httpx.Request("POST", "http://scrapling-mcp:8000/mcp")
    err = httpx.HTTPStatusError("Client error '401 Unauthorized'", request=req,
                                response=httpx.Response(401, request=req))
    group = BaseExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("inner", [err])])
    text = scrapling_client.describe_error(group)
    assert "401" in text and "SCRAPLING_MCP_AUTH_TOKEN" in text
    assert "TaskGroup" not in text


async def test_session_sends_the_token(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def fake_client(url, http_client):
        seen.update(url=url, headers=dict(http_client.headers))
        raise Stop

    import mcp.client.streamable_http as sh
    monkeypatch.setattr(sh, "streamable_http_client", fake_client)
    monkeypatch.setattr(config, "scrapling_mcp_url", "http://scrapling-mcp:8000/mcp")
    monkeypatch.setattr(config, "scrapling_mcp_auth_token", "secret")
    try:
        async with scrapling_client.scrapling_session():
            pass
    except Stop:
        pass
    assert seen["url"] == "http://scrapling-mcp:8000/mcp"
    assert seen["headers"]["authorization"] == "Bearer secret"
