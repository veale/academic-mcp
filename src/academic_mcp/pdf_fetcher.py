"""Multi-strategy PDF fetcher.

Strategy chain:
  1. Direct HTTP GET (for known OA PDF URLs)
  2. Proxied HTTP GET (route through GOST for institutional access)
  3. Scrapling stealth browser — two modes:
       a) Remote MCP server  (SCRAPLING_MCP_URL set)
       b) Local Chromium      (fallback)

All strategies stream downloads directly to ``config.pdf_cache_dir`` and
return the resulting ``Path``.  No full-file ``bytes`` objects are ever
held in memory, keeping RAM usage near-zero regardless of PDF size.
"""

import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse, urljoin

import httpx

from .config import config

logger = logging.getLogger(__name__)

# Per-request record of download attempts, so a failure can say what each
# source actually returned (HTTP status, HTML instead of PDF, network error).
attempt_log: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "pdf_fetch_attempts", default=None
)


def _note_attempt(url: str, via: str, result: str) -> None:
    log = attempt_log.get()
    if log is not None and len(log) < 40:
        log.append({"url": url, "via": via, "result": result})

_PDF_MAGIC = b"%PDF-"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _cache_path(url: str) -> Path:
    """Deterministic cache path for a URL."""
    h = hashlib.sha256(url.encode()).hexdigest()[:16]
    return config.pdf_cache_dir / f"{h}.pdf"


def _is_pdf_header(data: bytes) -> bool:
    return data[:5] == _PDF_MAGIC


def _is_pdf_file(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(5) == _PDF_MAGIC
    except OSError:
        return False


def _save_bytes_to_cache(url: str, data: bytes) -> Path | None:
    """Write raw bytes to the cache dir and return the Path."""
    if not _is_pdf_header(data):
        return None
    dest = _cache_path(url)
    dest.write_bytes(data)
    return dest


async def _stream_to_cache(url: str, resp: httpx.Response) -> Path | None:
    """Stream an httpx response directly to the cache directory.

    Writes to a temporary file first, then atomically renames on success.
    Returns the final ``Path`` or ``None`` if the download is not a PDF.
    """
    dest = _cache_path(url)
    fd, tmp_name = tempfile.mkstemp(dir=config.pdf_cache_dir, suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        header_checked = False
        with open(fd, "wb") as f:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                if not header_checked:
                    if not _is_pdf_header(chunk):
                        logger.debug("Not a PDF: %s", url)
                        ctype = (resp.headers.get("content-type") or "unknown type").split(";")[0]
                        _note_attempt(url, "download", f"not a PDF ({ctype}); likely a landing or login page")
                        return None
                    header_checked = True
                f.write(chunk)
        tmp_path.rename(dest)
        return dest
    except Exception:
        return None
    finally:
        tmp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# PDF content validation
# ---------------------------------------------------------------------------

def _pdf_matches_expected_paper(
    pdf_path: Path,
    expected_title: str,
    expected_authors: list[str] | None = None,
) -> bool:
    """Check that a downloaded PDF is the paper we wanted.

    Rejects CVs, bibliographies, syllabi, and reading lists that mention the
    target paper but are not the paper itself.

    Two checks:
    1. CV/bibliography rejection — if the first two pages contain CV-indicator
       phrases, reject the PDF.
    2. Title word match — at least 40% of significant title words must appear
       in the first 3000 characters of the PDF text.

    Returns True if the PDF looks like the right paper, False if it looks like
    a wrong document. Returns True on any error (benefit of the doubt — let
    the extraction pipeline handle it).
    """
    import fitz  # PyMuPDF

    try:
        doc = fitz.open(pdf_path)
        if len(doc) == 0:
            doc.close()
            return False

        # Extract text from first 2 pages
        first_text = ""
        for page in doc[:min(2, len(doc))]:
            first_text += page.get_text()
        doc.close()

        first_text_lower = first_text[:5000].lower()

        # ── Check 1: CV / bibliography indicators ──────────────────────────
        # "curriculum vitae" alone is decisive — academic papers never contain it.
        if "curriculum vitae" in first_text_lower:
            logger.info("PDF rejected (curriculum vitae detected): %s", pdf_path.name)
            return False

        # Two or more of these phrases → almost certainly a CV or publication list.
        cv_indicators = [
            "selected publications",
            "resume",
            "resumé",
            "résumé",
        ]
        cv_hits = sum(1 for phrase in cv_indicators if phrase in first_text_lower)
        if cv_hits >= 2:
            logger.info(
                "PDF rejected (CV/bibliography detected, %d indicators): %s",
                cv_hits, pdf_path.name,
            )
            return False

        # ── Check 2: Title word match ───────────────────────────────────────
        stopwords = {
            "the", "and", "for", "with", "from", "that", "this", "which",
            "between", "about", "into", "through", "after", "before",
            "their", "there", "these", "those", "other", "some", "such",
            "than", "then", "when", "where", "what", "will", "would",
            "could", "should", "have", "been", "were", "being", "does",
        }
        title_words = [
            w.lower() for w in expected_title.split()
            if len(w) > 3 and w.lower() not in stopwords
        ]

        if not title_words:
            return True  # Can't check — benefit of the doubt

        check_region = first_text_lower[:3000]
        matches = sum(1 for w in title_words if w in check_region)
        match_ratio = matches / len(title_words)

        if match_ratio < 0.4:
            logger.info(
                "PDF rejected (title match %.0f%%, need 40%%): %s — expected '%s'",
                match_ratio * 100, pdf_path.name, expected_title[:60],
            )
            return False

        return True

    except Exception as exc:
        logger.debug("PDF validation failed (assuming OK): %s — %s", pdf_path.name, exc)
        return True  # Can't validate — let it through


# ---------------------------------------------------------------------------
# Strategy 1: Direct HTTP fetch
# ---------------------------------------------------------------------------

async def fetch_direct(url: str) -> Path | None:
    """Simple HTTP GET — works for direct OA PDF links."""
    from .core.fetch_jobs import report_stage

    report_stage("Downloading publisher PDF")
    try:
        async with httpx.AsyncClient(
            timeout=60.0, follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "application/pdf,*/*",
            },
        ) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    logger.debug("Direct fetch of %s returned status=%s", url, resp.status_code)
                    _note_attempt(url, "direct", _status_reason(resp.status_code))
                    return None
                return await _stream_to_cache(url, resp)
    except httpx.RequestError as e:
        logger.debug("Direct fetch failed for %s: %s", url, e)
        _note_attempt(url, "direct", f"network error: {type(e).__name__}")
    return None


def _status_reason(status: int) -> str:
    return {
        401: "HTTP 401 (login required)",
        403: "HTTP 403 (blocked or subscription required)",
        404: "HTTP 404 (not found)",
        429: "HTTP 429 (rate limited)",
    }.get(status, f"HTTP {status}")


# ---------------------------------------------------------------------------
# Strategy 2: Proxied HTTP fetch (via GOST)
# ---------------------------------------------------------------------------

async def fetch_proxied(url: str) -> Path | None:
    """HTTP GET through GOST proxy for institutional access."""
    if not config.gost_proxy_url:
        return None

    try:
        async with httpx.AsyncClient(
            timeout=60.0,
            follow_redirects=True,
            proxy=config.gost_proxy_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "application/pdf,*/*",
            },
        ) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    # Logged, not just noted: proxied refusals were invisible
                    # for months while publishers' bot walls blocked them.
                    logger.warning("Institutional proxy: %s for %s",
                                   _status_reason(resp.status_code), url[:160])
                    _note_attempt(url, "institutional proxy", _status_reason(resp.status_code))
                    return None
                return await _stream_to_cache(url, resp)
    except httpx.RequestError as e:
        logger.warning("Institutional proxy: network error for %s: %s", url[:160], e)
        _note_attempt(url, "institutional proxy", f"network error: {type(e).__name__}")
    return None


# ---------------------------------------------------------------------------
# Strategy 2b: PDF bytes from inside a (proxied) browser session
# ---------------------------------------------------------------------------
#
# Taylor & Francis, OUP and Wiley answer every plain HTTP client, direct or
# through the institutional proxy, with a Cloudflare challenge, and
# ScienceDirect blocks it outright, so subscription PDFs never came through
# the proxy (none in the cache as of December 2026). A stealth browser
# routed through the proxy passes the challenge and is recognised as the
# institution, but a one-shot browser fetch of a PDF returns only Chrome's
# viewer wrapper. So a session is opened, the PDF address loaded (setting the
# cookies), and the bytes fetched from inside the page with fetch(), which
# is same-origin once the page sits on the PDF (OUP redirects to a signed
# silverchair link first). Measured: T&F, OUP and Springer PDFs in ~8 s.

_IN_PAGE_FETCH = """async (a) => {
  const r = await fetch(location.href, {credentials: 'include'});
  const type = r.headers.get('content-type') || '';
  const b = new Uint8Array(await r.arrayBuffer());
  const head = String.fromCharCode.apply(null, b.subarray(0, 5));
  if (head !== '%PDF-' || b.length > a.max) {
    return {status: r.status, type: type, size: b.length, pdf: head === '%PDF-'};
  }
  let s = '';
  for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
  return {status: r.status, type: type, size: b.length, pdf: true, b64: btoa(s)};
}"""
_IN_PAGE_MAX_BYTES = 60 * 1024 * 1024
# When the address lands on an article page instead of the PDF, its own PDF
# link: ScienceDirect's "pdfft?md5=...&pid=..." for the same article (the
# md5 is tied to that page load, so a link from an earlier visit lands on
# HTML), else the page's citation_pdf_url.
_PAGE_PDF_LINK = """() => {
  const m = location.pathname.match(/\\/pii\\/([^/]+)/);
  const pii = m ? m[1] : null;
  const hrefs = Array.from(document.querySelectorAll('a[href]')).map(a => a.href);
  let next = hrefs.find(h => /\\/pdfft\\?/.test(h) && (!pii || h.includes(pii)));
  if (!next) {
    const meta = document.querySelector('meta[name="citation_pdf_url"]');
    next = meta ? meta.content : null;
  }
  return {next: next && next !== location.href ? next : null};
}"""


def _evaluate_payload(result) -> dict:
    from .scrapling_client import result_text
    structured = getattr(result, "structured_content", None)
    data = structured if isinstance(structured, dict) else None
    if data is None:
        try:
            data = json.loads(result_text(result))
        except Exception:
            return {}
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        data = data["result"]
    return data if isinstance(data, dict) else {}


async def fetch_pdf_in_browser(url: str, use_proxy: bool = True) -> Path | None:
    """Download a PDF through a stealth browser session (proxied when configured)."""
    if not config.use_stealth_browser or not (config.scrapling_mcp_url or "").strip():
        return None
    from .scrapling_client import call_tool, describe_error, result_text, scrapling_session
    from .core.fetch_jobs import report_stage
    import uuid

    report_stage("Retrieving PDF through the publisher browser")

    session_id = f"pdf-{uuid.uuid4().hex[:10]}"
    open_args: dict = {"session_type": "stealthy", "session_id": session_id, "solve_cloudflare": True}
    if use_proxy and config.gost_proxy_url:
        open_args["proxy"] = config.gost_proxy_url
    try:
        async with scrapling_session(read_timeout=180) as session:
            close_session = True
            try:
                opened = await call_tool(session, "open_session", open_args)
                if opened.is_error:
                    close_session = False
                    logger.warning("Browser PDF fetch: could not open a session: %s", result_text(opened)[:200])
                    return None
                async def load_and_read(target: str, lean: bool) -> dict | None:
                    # Lean loads (no images, fonts, media) cut ScienceDirect
                    # from ~95 s to ~35 s, but Cloudflare's challenge on T&F
                    # then fails, so a challenge is retried with everything.
                    page = await call_tool(session, "browser_fetch", {
                        "url": target, "session_id": session_id, "solve_cloudflare": True,
                        "timeout": 45000, "disable_resources": lean,
                    })
                    if page.is_error:
                        logger.info("Browser PDF fetch: %s failed: %s", target[:160], result_text(page)[:200])
                        return None
                    got = await call_tool(session, "browser_evaluate", {
                        "session_id": session_id, "expression": _IN_PAGE_FETCH,
                        "arg": {"max": _IN_PAGE_MAX_BYTES},
                    })
                    if got.is_error:
                        logger.info("Browser PDF fetch: in-page fetch failed for %s: %s",
                                    target[:160], result_text(got)[:200])
                        return {}
                    return _evaluate_payload(got)

                # At most three loads: lean; then the page's own PDF link
                # (ScienceDirect), lean; then the address with everything
                # loaded (Cloudflare challenges on T&F, OUP's redirect).
                data = await load_and_read(url, lean=True)
                if data is None:
                    _note_attempt(url, "browser", "page load failed")
                    return None
                challenged = data.get("status") in (403, 429, 503)
                if not data.get("pdf") and not challenged:
                    link = await call_tool(session, "browser_evaluate", {
                        "session_id": session_id, "expression": _PAGE_PDF_LINK})
                    target = "" if link.is_error else (_evaluate_payload(link).get("next") or "")
                    if target and target != url:
                        logger.info("Browser PDF fetch: following the page's PDF link %s", target[:160])
                        data = await load_and_read(target, lean=True) or data
                if not data.get("pdf"):
                    data = await load_and_read(url, lean=False) or data
                if data.get("b64"):
                    raw = base64.b64decode(data["b64"])
                    if _is_pdf_header(raw):
                        path = _save_bytes_to_cache(url, raw)
                        if path:
                            logger.info("Browser PDF fetch%s: %s (%d bytes)",
                                        " via institutional proxy" if "proxy" in open_args else "",
                                        url[:160], len(raw))
                        return path
                reason = (f"browser got {data.get('type') or 'no content'} (HTTP {data.get('status')})"
                          if data else "browser returned nothing")
                logger.info("Browser PDF fetch: no PDF at %s: %s", url[:160], reason)
                _note_attempt(url, "browser", reason)
                return None
            finally:
                if close_session:
                    try:
                        async with asyncio.timeout(10):
                            await session.call_tool("close_session", {"session_id": session_id})
                    except Exception:
                        logger.debug("Could not close the publisher browser session", exc_info=True)
    except Exception as exc:
        logger.warning("Browser PDF fetch failed for %s: %s", url[:160], describe_error(exc))
    return None


async def fetch_pdf_url(url: str, use_proxy: bool = False) -> tuple[Path | None, str]:
    """A publisher PDF link: plain HTTP, then the proxy, then a proxied browser.

    Returns (path, how) with how one of "direct", "proxied", "browser".
    """
    path = await fetch_direct(url)
    if path:
        return path, "direct"
    if use_proxy:
        path = await fetch_proxied(url)
        if path:
            return path, "proxied"
    path = await fetch_pdf_in_browser(url, use_proxy=use_proxy)
    return (path, "browser") if path else (None, "")


# ---------------------------------------------------------------------------
# Strategy 3: Scrapling stealth browser
# ---------------------------------------------------------------------------

def _build_tool_args(url: str, tool_name: str = "", use_proxy: bool = False) -> dict:
    """Build argument dict for a Scrapling MCP tool call.

    Always includes ``url``.  When calling ``stealthy_fetch``, also sets
    ``solve_cloudflare=True`` and ``extraction_type="html"`` (we need raw
    HTML to find PDF links, not Markdown).  Adds ``proxy`` when
    ``GOST_PROXY_URL`` is configured so the remote browser routes through
    the institution's network.
    """
    args: dict = {"url": url, "extraction_type": "html", "main_content_only": False}
    if tool_name in {"stealthy_fetch", "browser_fetch_once"}:
        args["solve_cloudflare"] = True
        args["timeout"] = 45000
        args["google_search"] = False
    elif tool_name in {"get", "make_request"}:
        args["timeout"] = 30
    if use_proxy and config.gost_proxy_url:
        args["proxy"] = config.gost_proxy_url
    return args


async def fetch_with_scrapling(
    url: str, use_proxy: bool = False
) -> tuple[Path | None, str | None, str | None]:
    """Use a stealth browser to fetch a page.

    Returns ``(pdf_path, html_content, final_url)``:

    * ``(path, None, None)`` — a PDF was obtained and saved to cache.
    * ``(None, html, url)`` — the page returned HTML (MCP path only).
    * ``(None, None, None)`` — stealth browser disabled or fetch failed.

    If ``SCRAPLING_MCP_URL`` is set → connects to the remote Scrapling MCP
    server over Streamable HTTP.  The HTML response is returned raw so the
    caller can decide whether to extract article text or follow PDF links.

    If ``SCRAPLING_MCP_URL`` is unset → uses a local ``StealthyFetcher``
    which handles PDF-link following internally and always returns a path
    or None (html is always ``None`` for the local path).
    """
    if not config.use_stealth_browser:
        return None, None, None

    from .core.fetch_jobs import report_stage

    report_stage("Loading the publisher page in a browser")
    mcp_url = (config.scrapling_mcp_url or "").strip()
    if mcp_url:
        return await _scrapling_via_mcp(url, mcp_url, use_proxy=use_proxy)

    path = await _scrapling_local(url, use_proxy=use_proxy)
    return path, None, None


# ── Remote: MCP client over Streamable HTTP ──────────────────────────────
#
# The remote Scrapling MCP server (``scrapling mcp --http``) exposes its
# scraping capability as one or more MCP tools.  We discover the tool at
# runtime, call it with {url, proxy?}, and handle two response shapes:
#
#   1. PDF bytes (base64-encoded text or EmbeddedResource blob)
#      → decode and save to cache.
#
#   2. HTML (publisher landing page)
#      → extract PDF links, make a second tool call.
#
# Scrapling uses the Streamable HTTP transport (MCP spec March 2025) at the
# /mcp endpoint.  The old SSE transport (mcp.client.sse) is incompatible
# with this and returns HTTP 400. Connections are opened by scrapling_client.
# --------------------------------------------------------------------------

# Prefer stealthy_fetch — it has fingerprint spoofing and solve_cloudflare.
# Fall back to fetch (plain Playwright) then get (HTTP-only).
_TOOL_CANDIDATES = ("browser_fetch_once", "stealthy_fetch", "fetch", "make_request", "get")


async def _scrapling_via_mcp(
    url: str, mcp_url: str, use_proxy: bool = False
) -> tuple[Path | None, str | None, str | None]:
    """Connect to a remote Scrapling MCP server and call its scraping tool.

    Returns ``(pdf_path, html_content, final_url)``:

    * ``(path, None, None)`` — response was a PDF; path is cached on disk.
    * ``(None, html, url)`` — response was HTML; caller decides what to do.
    * ``(None, None, None)`` — connection or tool error.

    Unlike the previous implementation, this function makes only **one** MCP
    call. PDF-link following (the second call) is the caller's responsibility
    so the HTML can be used for article extraction first.
    """
    from .scrapling_client import ScraplingUnavailable, describe_error, scrapling_session

    try:
        async with scrapling_session() as session:
            tool_name = await _discover_tool(session)
            if not tool_name:
                return None, None, None

            args = _build_tool_args(url, tool_name, use_proxy=use_proxy)
            result = await _mcp_call(session, tool_name, args)
            if result is None:
                return None, None, None

            # Did we get a PDF directly?
            path = _decode_pdf_from_result(result, url)
            if path:
                return path, None, None

            # Return HTML to the caller — they decide whether to extract
            # article text or follow a PDF download link.
            structured = getattr(result, "structured_content", None)
            raw_text = json.dumps(structured) if structured else _text_from_result(result)
            if not raw_text:
                logger.debug("Scrapling MCP returned no content for %s", url)
                return None, None, None

            html, final_url = _unwrap_scrapling_response(raw_text)
            return None, html, final_url or url

    except ScraplingUnavailable as e:
        logger.warning("Scrapling MCP unavailable: %s", e)
    except Exception as e:
        logger.warning("Scrapling MCP session failed for %s: %s", url, describe_error(e))
    return None, None, None


async def _discover_tool(session) -> str | None:
    """Pick the best scraping tool from the remote server."""
    try:
        listing = await session.list_tools()
        available = {t.name for t in listing.tools}

        for candidate in _TOOL_CANDIDATES:
            if candidate in available:
                logger.debug("Using remote Scrapling tool: %s", candidate)
                return candidate

        logger.warning("Scrapling MCP exposes no recognised fetch tool (available: %s)", sorted(available))
    except Exception as e:
        logger.debug("MCP tool discovery failed: %s", e)
    return None


async def _mcp_call(session, tool_name: str, arguments: dict):
    """Call a remote MCP tool. Returns the ``CallToolResult`` or None."""
    try:
        from .scrapling_client import call_tool
        result = await call_tool(session, tool_name, arguments)
        if result.is_error:
            err = "".join(
                getattr(c, "text", "") for c in result.content
            )
            logger.warning(
                "MCP tool %s error for %s: %s",
                tool_name, arguments.get("url"), err[:300],
            )
            return None
        return result
    except Exception as e:
        logger.debug("MCP tool %s call failed: %s", tool_name, e)
    return None


def _decode_pdf_from_result(result, url: str) -> Path | None:
    """Try to extract PDF bytes from any content block in the result.

    Handles two encodings:
      • ``EmbeddedResource`` with a base64 ``blob`` field.
      • ``TextContent`` whose text is base64-encoded PDF data
        (starts with ``JVBER`` = base64 of ``%PDF-``).
    """
    for item in result.content:
        raw: bytes | None = None

        # EmbeddedResource
        if hasattr(item, "resource"):
            blob = getattr(item.resource, "blob", None)
            if blob:
                try:
                    raw = base64.b64decode(blob)
                except Exception:
                    pass

        # Base64-encoded TextContent
        if raw is None and hasattr(item, "text") and item.text:
            text = item.text.strip()
            if text.startswith("JVBER") or text.startswith("data:application/pdf"):
                if text.startswith("data:") and "," in text:
                    text = text.split(",", 1)[1]
                try:
                    raw = base64.b64decode(text)
                except Exception:
                    pass

        if raw and _is_pdf_header(raw):
            return _save_bytes_to_cache(url, raw)

    return None


def _text_from_result(result) -> str | None:
    """Concatenate all TextContent blocks from a tool result."""
    parts = [
        item.text for item in result.content
        if hasattr(item, "text") and item.text
    ]
    return "\n".join(parts) if parts else None


def _unwrap_scrapling_response(text: str) -> tuple[str, str]:
    """Unwrap a Scrapling MCP JSON response into (html, final_url).

    Scrapling's ``stealthy_fetch`` tool wraps the page HTML in a JSON
    envelope::

        {"status": 200, "content": ["<body>...</body>", ""], "url": "..."}

    The ``content`` field is a list of HTML strings that need to be joined.
    When ``item.text`` contains this JSON, the raw text is not parseable as
    HTML directly — attribute values with escaped quotes cause regex patterns
    to fail.

    Returns the raw ``text`` unchanged (and an empty final_url) if it cannot
    be parsed as a Scrapling JSON response.
    """
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return text, ""

    if not isinstance(data, dict):
        return text, ""

    # Reject non-200 HTTP status codes inside the JSON wrapper.
    # Scrapling returns {"status": 403, "content": [...]} for blocked pages
    # rather than raising an exception, so an empty body with status 200 is
    # fine (handled below) but a 4xx/5xx should be treated as a fetch failure.
    if isinstance(data.get("result"), dict):
        data = data["result"]
    status = data.get("status")
    if status is not None and not (isinstance(status, int) and 200 <= status < 300):
        logger.debug("Scrapling returned HTTP %s inside JSON wrapper", status)
        return "", ""

    final_url: str = data.get("url", "") or ""
    content = data.get("content", "")

    if isinstance(content, list):
        html = "\n".join(str(c) for c in content if c)
    elif isinstance(content, str):
        html = content
    else:
        html = text

    return html, final_url


def _extract_pdf_link_from_html(html: str, base_url: str) -> str | None:
    """Extract a PDF download link from raw HTML.

    Lightweight regex-based counterpart to ``_extract_pdf_link_from_page``
    (which requires a Scrapling response object with ``.css()``).
    """
    patterns = [
        r'<a[^>]+href=["\']([^"\']*\.pdf(?:\?[^"\']*)?)["\']',
        r'<a[^>]+href=["\']([^"\']*/pdf/[^"\']*)["\']',
        r'<a[^>]+data-track-action=["\'](?:[Dd]ownload ?[Pp][Dd][Ff])["\'][^>]+href=["\']([^"\']+)["\']',
        r'<a[^>]+href=["\']([^"\']+)["\'][^>]+data-track-action=["\'](?:[Dd]ownload ?[Pp][Dd][Ff])["\']',
        r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)["\']',
    ]
    for pattern in patterns:
        match = re.search(pattern, html, re.IGNORECASE)
        if match:
            # Attribute values are HTML-escaped: ScienceDirect's PDF link is
            # "pdfft?md5=...&amp;pid=...". Only ampersands are decoded
            # (html.unescape would turn "&sect" into "§").
            href = re.sub(r"&(?:amp|#38|#x26);", "&", match.group(1))
            if href.startswith("//"):
                return f"https:{href}"
            if href.startswith("/"):
                parsed = urlparse(base_url)
                return f"{parsed.scheme}://{parsed.netloc}{href}"
            if href.startswith("http"):
                return href
            return urljoin(base_url, href)
    return None


_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def repository_pdf_urls(html: str, page_url: str, citation_pdf_url: str = "") -> list[str]:
    """Candidate file URLs on an institutional repository item page.

    Handle and item pages (DSpace, EPrints, OJS) are landing pages, not
    files. DSpace 7 is the awkward case: its ``citation_pdf_url`` can omit
    the UI base path (``/renate`` at TIB), and its ``/bitstreams/<uuid>/
    download`` links are app routes, so each bitstream is also tried through
    the REST API (``<ui>/server/api/core/bitstreams/<uuid>/content``).
    The item's main file (the one ``citation_pdf_url`` names) comes first.
    """
    parsed = urlparse(page_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    base = re.search(r'<base\s+href=["\']([^"\']+)["\']', html or "", re.I)
    ui_root = urljoin(origin + "/", base.group(1)).rstrip("/") if base else origin
    if not ui_root.startswith(origin):
        ui_root = origin
    urls: list[str] = []

    def add(url: str) -> None:
        if url and url not in urls:
            urls.append(url)

    uuids: list[str] = []
    for found in re.findall(r"/bitstreams?/(" + _UUID + r")(?:/download|/content)?", citation_pdf_url or "", re.I):
        uuids.append(found.lower())
    for found in re.findall(r'href=["\'][^"\']*/bitstreams/(' + _UUID + r')/download', html or "", re.I):
        if found.lower() not in uuids:
            uuids.append(found.lower())
    if citation_pdf_url and not uuids:
        add(urljoin(page_url, citation_pdf_url))
    for uuid in uuids[:3]:
        add(f"{ui_root}/bitstreams/{uuid}/download")
        add(f"{ui_root}/server/api/core/bitstreams/{uuid}/content")
        add(f"{origin}/server/api/core/bitstreams/{uuid}/content")
    # DSpace 5/6 and EPrints link files directly.
    for href in re.findall(
        r'href=["\']([^"\']*(?:/bitstream/handle/|/bitstream/\d|/files/)[^"\']*\.pdf[^"\']*)["\']'
        r'|href=["\']([^"\']*/\d+/\d+/[^"\'/]+\.pdf)["\']',
        html or "", re.I,
    ):
        add(urljoin(page_url, href[0] or href[1]))
    if citation_pdf_url and uuids:
        add(urljoin(page_url, citation_pdf_url))
    return urls[:6]


# ── Local: Scrapling StealthyFetcher in a thread ─────────────────────────

async def _scrapling_local(url: str, use_proxy: bool = False) -> Path | None:
    """Spin up a local Chromium via Scrapling, offloaded to a thread.

    The GOST proxy URL is passed directly to ``StealthyFetcher.fetch()``
    so the local browser routes through the institution's network.
    """
    try:
        from scrapling import StealthyFetcher
    except ImportError:
        logger.warning(
            "Scrapling not installed. Install with: "
            "pip install 'academic-mcp-server[stealth]'"
        )
        return None

    def _run() -> Path | None:
        try:
            fetcher = StealthyFetcher()

            fetch_kwargs: dict = {}
            if use_proxy and config.gost_proxy_url:
                fetch_kwargs["proxy"] = config.gost_proxy_url

            response = fetcher.fetch(url, **fetch_kwargs)

            content = response.get_content()
            if isinstance(content, bytes):
                path = _save_bytes_to_cache(url, content)
                if path:
                    return path

            # HTML response — look for a PDF link on the page
            pdf_link = _extract_pdf_link_from_page(response, url)
            if pdf_link:
                logger.info("Found PDF link on page: %s", pdf_link)
                pdf_response = fetcher.fetch(pdf_link, **fetch_kwargs)
                pdf_content = pdf_response.get_content()
                if isinstance(pdf_content, bytes):
                    path = _save_bytes_to_cache(pdf_link, pdf_content)
                    if path:
                        return path
        except Exception as e:
            logger.debug("Local Scrapling fetch failed for %s: %s", url, e)
        return None

    return await asyncio.to_thread(_run)


def _extract_pdf_link_from_page(response, base_url: str) -> str | None:
    """Extract a PDF link from a Scrapling response using CSS selectors.

    This works with the local Scrapling response object (which has a
    ``.css()`` method).  The MCP path uses ``_extract_pdf_link_from_html``
    instead, which operates on raw HTML strings.
    """
    try:
        selectors = [
            'a[href$=".pdf"]',
            'a[href*="/pdf/"]',
            'a[href*="pdf"]',
            'a.download-link[href*="pdf"]',
            'a[id*="pdf"]',
            'a[data-track-action="Download PDF"]',
            'a[href*="epdf"]',
            'a[data-track-action="download pdf"]',
            'a[class*="pdf"]',
            'a[class*="download"]',
        ]
        for selector in selectors:
            links = response.css(selector)
            if links:
                href = links[0].attrib.get("href", "")
                if href:
                    if href.startswith("//"):
                        return f"https:{href}"
                    elif href.startswith("/"):
                        parsed = urlparse(base_url)
                        return f"{parsed.scheme}://{parsed.netloc}{href}"
                    elif href.startswith("http"):
                        return href
    except Exception as e:
        logger.debug("PDF link extraction failed: %s", e)
    return None


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

async def fetch_pdf(
    candidate_urls: list[dict[str, str]],
    doi: str | None = None,
    use_proxy: bool = False,
    skip_doi_scrapling: bool = False,
) -> tuple[Path | None, str | None]:
    """Try all strategies to fetch a PDF.

    Args:
        candidate_urls: List of {url, source} from collect_pdf_urls()
        doi: Optional DOI for constructing publisher URLs
        use_proxy: Whether to route through institutional proxy
        skip_doi_scrapling: Skip the Scrapling call on the DOI URL.  Set this
            when the caller has already issued that call (e.g. to capture HTML
            for article extraction) and wants to avoid a duplicate round-trip.

    Returns:
        (pdf_path, source_description) or (None, None)
    """
    # Evict stale cache entries before potentially writing new ones
    config.evict_cache_lru()

    # Strategy 1: Try direct fetch on all candidate URLs
    for candidate in candidate_urls:
        url = candidate["url"]
        source = candidate["source"]

        cached = _cache_path(url)
        if cached.exists() and _is_pdf_file(cached):
            logger.info("Cache hit for %s", url)
            return cached, f"{source} (cached)"

        path = await fetch_direct(url)
        if path:
            return path, f"{source} (direct)"

    # Strategy 2: Try proxied fetch if enabled
    if use_proxy and config.gost_proxy_url:
        for candidate in candidate_urls:
            url = candidate["url"]
            source = candidate["source"]
            path = await fetch_proxied(url)
            if path:
                return path, f"{source} (proxied)"

        if doi:
            doi_url = f"https://doi.org/{doi}" if not doi.startswith("http") else doi
            path = await fetch_proxied(doi_url)
            if path:
                return path, "doi_redirect (proxied)"

    # Strategy 3: Scrapling stealth browser
    if config.use_stealth_browser:
        for candidate in candidate_urls:
            url = candidate["url"]
            source = candidate["source"]
            pdf_path, _html, _url = await fetch_with_scrapling(url, use_proxy=use_proxy)
            if pdf_path:
                return pdf_path, f"{source} (scrapling)"

        if doi and not skip_doi_scrapling:
            doi_url = f"https://doi.org/{doi}" if not doi.startswith("http") else doi
            pdf_path, _html, _url = await fetch_with_scrapling(doi_url, use_proxy=use_proxy)
            if pdf_path:
                return pdf_path, "doi_redirect (scrapling)"

    return None, None
