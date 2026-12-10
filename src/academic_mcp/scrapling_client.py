"""The one way to talk to the remote Scrapling MCP server.

Every caller (PDF fetching, HeinOnline, SSRN cookie sessions) opens its
connection here, so they all send the server's bearer token and share the
same timeouts. Until December 2026 the HeinOnline and SSRN paths built their
own connections without the token; the server answered 401, the MCP client
raised a bare "unhandled errors in a TaskGroup", and the failure was logged
at debug level, so both routes had silently never worked. A test now fails if
any other module opens a Scrapling connection itself.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from .config import config

logger = logging.getLogger(__name__)


class ScraplingUnavailable(RuntimeError):
    """No remote Scrapling server is configured, or the MCP SDK is missing."""


def available() -> bool:
    return bool((config.scrapling_mcp_url or "").strip())


def auth_headers() -> dict[str, str] | None:
    token = (config.scrapling_mcp_auth_token or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else None


def describe_error(exc: BaseException) -> str:
    """A readable cause for an MCP client failure.

    The streamable-HTTP client wraps the real error (an HTTP 401, a refused
    connection) in nested ExceptionGroups whose own message says nothing.
    """
    seen: list[str] = []

    def walk(e: BaseException) -> None:
        subs = getattr(e, "exceptions", None)
        if subs:
            for sub in subs:
                walk(sub)
            return
        msg = str(e).strip() or type(e).__name__
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status and str(status) not in msg:
            msg = f"HTTP {status}: {msg}"
        if msg not in seen:
            seen.append(msg)

    walk(exc)
    text = "; ".join(seen) or type(exc).__name__
    if "401" in text or "403" in text:
        text += " (check SCRAPLING_MCP_AUTH_TOKEN)"
    return text


@asynccontextmanager
async def scrapling_session(
    *, connect_timeout: float = 10, read_timeout: float = 90,
) -> AsyncIterator["object"]:
    """An initialised, authenticated MCP ClientSession on the Scrapling server.

    Raises ScraplingUnavailable when none is configured; connection and auth
    errors propagate (pass them through describe_error for logging).
    """
    url = (config.scrapling_mcp_url or "").strip()
    if not url:
        raise ScraplingUnavailable("SCRAPLING_MCP_URL is not set")
    try:
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from httpx2 import AsyncClient, Timeout
    except ImportError as exc:  # pragma: no cover - depends on install extras
        raise ScraplingUnavailable("MCP client SDK not installed (pip install 'mcp[cli]')") from exc

    async with (
        AsyncClient(headers=auth_headers(), timeout=Timeout(read_timeout, connect=connect_timeout)) as client,
        streamable_http_client(url, http_client=client) as (read_stream, write_stream),
    ):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


# The remote server drives one browser; a second browser call while one is
# running fails with "Scrapling is busy with another browser operation"
# (11 times in three weeks of use, each a lost fetch).
_BUSY = "is busy"
_BUSY_DELAYS = (2.0, 4.0, 8.0, 12.0)


def result_text(result) -> str:
    return "".join(getattr(c, "text", "") or "" for c in getattr(result, "content", None) or [])


async def call_tool(session, name: str, arguments: dict):
    """``session.call_tool`` that waits and retries while the browser is busy."""
    result = await session.call_tool(name, arguments)
    for delay in _BUSY_DELAYS:
        if not (getattr(result, "is_error", False) and _BUSY in result_text(result)):
            break
        logger.info("Scrapling busy; retrying %s in %.0f s", name, delay)
        await asyncio.sleep(delay)
        result = await session.call_tool(name, arguments)
    return result
