"""CORE.ac.uk API client — 300M+ paper aggregator with 40M+ full-text PDFs.

CORE is an OA aggregator that indexes papers from institutional repositories
worldwide. Its /outputs/{id}/download endpoint returns PDF bytes directly,
bypassing the repository landing page.

API docs: https://api.core.ac.uk/docs/v3
Rate limit (free tier): 5 single requests OR 1 batch request per 10 seconds.
Auth: Authorization: Bearer {CORE_API_KEY}
"""

import logging
from pathlib import Path

import httpx

from .config import config
from .pdf_fetcher import _save_bytes_to_cache, _is_pdf_header

logger = logging.getLogger(__name__)

CORE_BASE = "https://api.core.ac.uk/v3"


def _core_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {config.core_api_key}"}


async def search_core(
    doi: str | None = None,
    title: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Search CORE for a paper by DOI or title.

    Returns list of dicts:
        core_id: int — CORE internal ID
        doi: str | None
        title: str | None
        download_url: str | None — direct PDF link (may need auth or redirect)
        source_fulltext_urls: list[str] — repository URLs for full text
        has_fulltext: bool — whether CORE has indexed the full text
    """
    if not config.core_api_key:
        return []

    if doi:
        q = f"doi:{doi}"
    elif title:
        q = f'title:"{title}" AND _exists_:fullText'
    else:
        return []

    _owned = False
    if client is None:
        client = httpx.AsyncClient(timeout=15.0, follow_redirects=True)
        _owned = True

    try:
        resp = await client.get(
            f"{CORE_BASE}/search/works",
            headers=_core_headers(),
            params={"q": q, "limit": 3},
            timeout=15,
        )
        if resp.status_code != 200:
            logger.debug("CORE search returned %s for q=%r", resp.status_code, q)
            return []

        results = []
        for item in resp.json().get("results") or []:
            results.append({
                "core_id": item.get("id"),
                "doi": item.get("doi"),
                "title": item.get("title"),
                "download_url": item.get("downloadUrl"),
                "source_fulltext_urls": item.get("sourceFulltextUrls") or [],
                "has_fulltext": bool(item.get("fullText")),
            })
        return results
    except Exception as e:
        logger.debug("CORE search failed: %s", e)
        return []
    finally:
        if _owned:
            await client.aclose()


async def download_from_core(
    core_id: int,
    download_url: str | None,
    client: httpx.AsyncClient,
) -> Path | None:
    """Download a PDF from CORE via their /outputs/{id}/download endpoint.

    Tries the CORE API download endpoint first (authenticated, direct bytes).
    Falls back to the item's downloadUrl if the API endpoint fails.
    """
    if not config.core_api_key:
        return None

    # Try the authenticated CORE API download endpoint
    api_url = f"{CORE_BASE}/outputs/{core_id}/download"
    try:
        resp = await client.get(
            api_url,
            headers=_core_headers(),
            timeout=30,
            follow_redirects=True,
        )
        if resp.status_code == 200 and _is_pdf_header(resp.content[:5] if resp.content else b""):
            path = _save_bytes_to_cache(api_url, resp.content)
            if path:
                logger.info("Downloaded PDF from CORE: %s", api_url)
                return path
    except Exception as e:
        logger.debug("CORE API download failed for id=%s: %s", core_id, e)

    # Fall back to the item's own downloadUrl (may point to a repository page)
    if download_url and download_url != api_url:
        try:
            resp = await client.get(download_url, timeout=30, follow_redirects=True)
            if resp.status_code == 200 and _is_pdf_header(resp.content[:5] if resp.content else b""):
                path = _save_bytes_to_cache(download_url, resp.content)
                if path:
                    logger.info("Downloaded PDF from CORE downloadUrl: %s", download_url)
                    return path
        except Exception as e:
            logger.debug("CORE downloadUrl fetch failed for %s: %s", download_url, e)

    return None


# ---------------------------------------------------------------------------
# Law-review search
# ---------------------------------------------------------------------------
#
# Law-school repositories (mostly bepress Digital Commons) are harvested by
# CORE over OAI-PMH, which makes CORE one of the few live, searchable routes
# to law reviews that have no DOI. CORE's search backend rejects
# repository-id, dataProvider and fullText field filters (HTTP 500 "Illegal
# arguments in query", December 2026), but publisher works: these
# repositories put their school in it ("University of Michigan Law School
# Scholarship Repository", "Penn Carey Law: Legal Scholarship Repository").

_CORE_LAW_FILTER = '(publisher:"law" OR publisher:"legal")'
# Every record carries its full text, so pages are kept small.
_CORE_LAW_MAX = 25


def _core_title_key(title: str | None) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


async def search_core_law(
    query: str,
    limit: int = 10,
    start_year: int | None = None,
    end_year: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Search CORE for law-school repository and law-review content.

    The same article is usually harvested from several repositories; copies
    are collapsed by title, keeping the one with a PDF and a DOI. Returns
    dicts with title, authors, year, doi, abstract, venue, url, core_id.
    """
    if not config.core_api_key or not (query or "").strip():
        return []
    terms = query.replace('"', " ").strip()
    q = f"({terms}) AND {_CORE_LAW_FILTER}"
    if start_year:
        q += f" AND yearPublished>={int(start_year)}"
    if end_year:
        q += f" AND yearPublished<={int(end_year)}"
    return await _search_core_law_cached(q, min(max(limit * 2, 10), _CORE_LAW_MAX), client)


async def _search_core_law_uncached(q: str, fetch_n: int, client) -> list[dict]:
    _owned = client is None
    if _owned:
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    try:
        resp = await client.get(
            f"{CORE_BASE}/search/works/",
            headers=_core_headers(),
            params={"q": q, "limit": fetch_n},
            timeout=30,
        )
        if resp.status_code == 429:
            raise RuntimeError("CORE rate limit reached")
        resp.raise_for_status()
        works = resp.json().get("results") or []
    finally:
        if _owned:
            await client.aclose()

    best: dict[str, dict] = {}
    order: list[str] = []
    for w in works:
        key = _core_title_key(w.get("title"))
        if not key:
            continue
        authors = [
            (a.get("name") if isinstance(a, dict) else str(a)).strip()
            for a in (w.get("authors") or [])
        ]
        display = next(
            (link.get("url") for link in (w.get("links") or [])
             if isinstance(link, dict) and link.get("type") == "display"),
            None,
        )
        rec = {
            "title": (w.get("title") or "").strip(),
            "authors": [a for a in authors if a][:10],
            "year": str(w.get("yearPublished") or "") or None,
            "doi": (w.get("doi") or "").strip() or None,
            "abstract": (w.get("abstract") or "").strip() or None,
            "venue": (w.get("publisher") or "").strip() or None,
            "url": w.get("downloadUrl") or display,
            "has_pdf": bool(w.get("downloadUrl")),
            "core_id": w.get("id"),
        }
        score = (rec["has_pdf"], bool(rec["doi"]), bool(rec["abstract"]))
        if key not in best:
            order.append(key)
            best[key] = rec | {"_score": score}
        elif score > best[key]["_score"]:
            best[key] = rec | {"_score": score}
    return [{k: v for k, v in best[k].items() if k != "_score"} for k in order]


def _make_cached():
    from .cache import ttl_cached

    @ttl_cached("core_law_search")
    async def _cached(q: str, fetch_n: int) -> list[dict]:
        return await _search_core_law_uncached(q, fetch_n, None)

    async def call(q: str, fetch_n: int, client) -> list[dict]:
        if client is not None:  # tests inject a client; skip the cache
            return await _search_core_law_uncached(q, fetch_n, client)
        return await _cached(q, fetch_n)

    return call


_search_core_law_cached = _make_cached()
