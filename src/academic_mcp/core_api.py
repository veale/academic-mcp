"""CORE.ac.uk API client — 300M+ paper aggregator with 40M+ full-text PDFs.

CORE is an OA aggregator that indexes papers from institutional repositories
worldwide. Its /outputs/{id}/download endpoint returns PDF bytes directly,
bypassing the repository landing page.

API docs: https://api.core.ac.uk/docs/v3
Rate limit (free tier): 5 single requests OR 1 batch request per 10 seconds.
Auth: Authorization: Bearer {CORE_API_KEY}
"""

import logging
import re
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
        # CORE rejects field-existence filters (`_exists_:fullText` gives
        # HTTP 500 since late 2026), so records without a file are dropped
        # below instead.
        # Punctuation inside the phrase (":", "'", "?") also gives HTTP 500.
        q = 'title:"{}"'.format(" ".join(re.sub(r"[^\w\s-]", " ", title).split()))
    else:
        return []

    _owned = False
    if client is None:
        client = httpx.AsyncClient(timeout=15.0, follow_redirects=True)
        _owned = True

    try:
        resp = await client.get(
            f"{CORE_BASE}/search/works/",
            headers=_core_headers(),
            params={"q": q, "limit": 3 if doi else 8},
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning("CORE search returned %s for q=%r", resp.status_code, q)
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
        if title and not doi:
            # Only records with a file are useful here, best-documented first.
            results = [r for r in results if r["download_url"] or r["source_fulltext_urls"]]
            results.sort(key=lambda r: (not r["has_fulltext"], not r["download_url"]))
            results = results[:3]
        return results
    except Exception as e:
        logger.debug("CORE search failed: %s", e)
        return []
    finally:
        if _owned:
            await client.aclose()


def _output_id(download_url: str | None) -> str | None:
    """The CORE output id in a core.ac.uk download link, if it is one."""
    m = re.search(r"core\.ac\.uk/(?:download/(?:pdf/)?|outputs/)(\d+)", download_url or "")
    return m.group(1) if m else None


async def download_from_core(
    core_id: int,
    download_url: str | None,
    client: httpx.AsyncClient,
) -> Path | None:
    """Download a work's PDF from CORE.

    *core_id* is the id ``/search/works`` returns: a WORK id. The download
    endpoint ``/outputs/{id}/download`` takes an OUTPUT id, a different
    number space, so a work id there fetches some unrelated paper (work
    357466643 "How Qualified Immunity Fails" served output 357466643, a
    medical article) or a 403. The output id is taken from the work's
    ``downloadUrl`` (``core.ac.uk/download/<output id>.pdf``) instead; the
    work id is never used for a download.
    """
    if not config.core_api_key:
        return None

    output_id = _output_id(download_url)
    if output_id is None:
        api_url = ""
    else:
        api_url = f"{CORE_BASE}/outputs/{output_id}/download"
    try:
        if not api_url:
            raise LookupError("no output id")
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
        logger.debug("CORE API download failed for work %s: %s", core_id, e)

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

    # Since late 2026 core.ac.uk/download answers plain HTTP with a Cloudflare
    # challenge. The stealth browser passes it and lands on a short-lived
    # signed storage link (pdf.core.ac.uk/corefilesystem/...?sig=...), which
    # then downloads over plain HTTP.
    if output_id and config.use_stealth_browser:
        from . import pdf_fetcher
        core_link = f"https://core.ac.uk/download/{output_id}.pdf"
        try:
            pdf_path, _html, final_url = await pdf_fetcher.fetch_with_scrapling(core_link)
            if pdf_path:
                logger.info("Downloaded PDF from CORE via stealth browser: %s", core_link)
                return pdf_path
            if final_url and final_url.startswith("https://pdf.core.ac.uk/"):
                resp = await client.get(final_url, timeout=60, follow_redirects=True)
                if resp.status_code == 200 and _is_pdf_header(resp.content[:5] if resp.content else b""):
                    path = _save_bytes_to_cache(core_link, resp.content)
                    if path:
                        logger.info("Downloaded PDF from CORE's signed link for %s", core_link)
                        return path
        except Exception as e:
            logger.info("CORE stealth-browser download failed for %s: %s", core_link, e)
    logger.info("CORE: no PDF for work %s (%s)", core_id, download_url or "no downloadUrl")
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
