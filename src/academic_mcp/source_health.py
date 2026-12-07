"""Known-answer probes for each retrieval pathway.

Several routes (HeinOnline and SSRN through Scrapling, proxied PDF fetches,
CORE downloads) failed silently for weeks because every caller treated a
failure as "nothing found" and fell through to the next route. These probes
ask each service a question with a known answer, so a broken route shows up
as a failure instead of as an empty result.

``run()`` returns one result per probe. ``daily_loop()`` runs the full set
once a day and files a feedback item for each newly failing probe (one open
item per probe at a time).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from .config import config

logger = logging.getLogger(__name__)

# A paper every metadata source has held for years.
_KNOWN_DOI = "10.1038/nature14539"  # LeCun, Bengio & Hinton, "Deep learning"
# A subscription article whose publisher PDF needs the proxied browser.
_SUBSCRIPTION_PDF = "https://link.springer.com/content/pdf/10.1007/s13347-025-01023-y.pdf"
# An open-access paper CORE holds a full text for.
_CORE_TITLE = "Demystifying the Draft EU Artificial Intelligence Act"


class Skip(Exception):
    """The service isn't configured here, so there is nothing to check."""


@dataclass
class ProbeResult:
    name: str
    status: str  # "ok", "fail" or "skipped"
    seconds: float
    detail: str


async def _crossref() -> str:
    from .apis import crossref_work
    work = await crossref_work(_KNOWN_DOI)
    title = (work or {}).get("title")
    title = title[0] if isinstance(title, list) and title else title
    assert title, "no record for a DOI Crossref has always resolved"
    return str(title)[:60]


async def _openalex() -> str:
    from .apis import openalex_work
    work = await openalex_work(_KNOWN_DOI)
    assert work and work.get("title"), "no work for a DOI OpenAlex has always resolved"
    return str(work.get("title"))[:60]


async def _semantic_scholar() -> str:
    from .apis import s2_search
    data = await s2_search("deep learning", limit=1)
    assert (data or {}).get("data"), "empty result for 'deep learning'"
    return f"{data.get('total', '?')} results"


async def _unpaywall() -> str:
    from .apis import unpaywall_lookup
    data = await unpaywall_lookup(_KNOWN_DOI)
    assert data, "no record"
    return "is_oa=%s" % data.get("is_oa")


async def _scite() -> str:
    from .scite import get_scite_tallies
    tallies = await get_scite_tallies(_KNOWN_DOI)
    assert tallies and tallies.get("total"), "no tallies for a heavily cited paper"
    return f"{tallies.get('total')} citation statements"


async def _primo() -> str:
    from .apis import primo_search
    if not (config.primo_domain and config.primo_vid):
        raise Skip("PRIMO_DOMAIN/PRIMO_VID not set")
    hits = await primo_search("algorithmic accountability", limit=3)
    assert hits, "empty result for 'algorithmic accountability'"
    return f"{len(hits)} hits"


async def _core_search() -> str:
    from .core_api import search_core
    if not config.core_api_key:
        raise Skip("CORE_API_KEY not set")
    hits = await search_core(title=_CORE_TITLE)
    assert hits, f"no CORE record for {_CORE_TITLE!r}"
    return f"{len(hits)} records"


async def _core_download() -> str:
    import httpx
    from .core_api import download_from_core, search_core
    if not config.core_api_key:
        raise Skip("CORE_API_KEY not set")
    hits = [h for h in await search_core(title=_CORE_TITLE) if h.get("download_url")]
    assert hits, "no CORE record with a download link"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        for hit in hits[:3]:
            path = await download_from_core(hit["core_id"], hit.get("download_url"), client)
            if path:
                return f"{path.stat().st_size // 1024} KB"
    raise AssertionError("CORE listed a download but none arrived")


async def _heinonline() -> str:
    from . import heinonline
    if not heinonline.available():
        raise Skip("HeinOnline is not configured")
    hits = await heinonline.search("platform regulation", limit=5)
    assert hits, "empty result for 'platform regulation' (proxy login lapsed?)"
    return f"{len(hits)} hits"


async def _proquest() -> str:
    from . import proquest
    if not proquest.available():
        raise Skip("ProQuest is not configured (needs GOST_PROXY_URL)")
    total, records = await proquest.search("algorithmic accountability", limit=3)
    assert records, "no theses for 'algorithmic accountability' (exit IP no longer registered?)"
    return f"{total} theses match"


async def _proquest_pdf() -> str:
    from . import proquest
    if not proquest.available():
        raise Skip("ProQuest is not configured (needs GOST_PROXY_URL)")
    _, records = await proquest.search("algorithmic accountability", limit=10)
    rec = next((r for r in records if r.has_pdf), None)
    assert rec, "no thesis with a PDF among the first ten"
    path = await proquest.fetch_pdf(rec.doc_id)
    assert path, f"no PDF for ProQuest document {rec.doc_id} (signed media link changed?)"
    return f"{path.stat().st_size // 1024} KB"


async def _overton() -> str:
    from . import overton
    if not overton.available():
        raise Skip("OVERTON_API_KEY not set")
    page = await overton.search_documents("artificial intelligence")
    results = getattr(page, "results", None) or getattr(page, "documents", None)
    assert results, "empty result for 'artificial intelligence'"
    return f"{len(results)} documents"


async def _dimensions() -> str:
    from . import dimensions
    if not dimensions.available():
        raise Skip("DIMENSIONS_API_KEY not set")
    pub = await dimensions.lookup_doi("10.1093/idpl/ipx005")
    assert pub and pub.times_cited, "no record for a known DOI (key expired or revoked?)"
    return f"{pub.id}, cited {pub.times_cited}"


async def _zotero_web_api() -> str:
    from .zotero import _web_api_get, zot_config
    if not zot_config.web_api_available:
        raise Skip("Zotero Web API not configured")
    response = await _web_api_get("/items/top", {"limit": 1, "format": "keys"})
    assert response is not None, "no answer from api.zotero.org (key revoked?)"
    return f"library version {response.headers.get('Last-Modified-Version', '?')}"


async def _scrapling() -> str:
    from . import scrapling_client
    if not scrapling_client.available():
        raise Skip("SCRAPLING_MCP_URL not set")
    async with scrapling_client.scrapling_session() as session:
        tools = await session.list_tools()
    names = {t.name for t in tools.tools}
    missing = {"open_session", "browser_fetch", "browser_evaluate", "close_session"} - names
    assert not missing, f"server lacks {sorted(missing)}"
    return f"{len(names)} tools"


async def _browser_pdf() -> str:
    from . import pdf_fetcher, scrapling_client
    if not scrapling_client.available():
        raise Skip("SCRAPLING_MCP_URL not set")
    path = await pdf_fetcher.fetch_pdf_in_browser(_SUBSCRIPTION_PDF, use_proxy=True)
    assert path, "no PDF for a Springer article (proxy login or browser broken?)"
    return f"{path.stat().st_size // 1024} KB"


async def _google_books() -> str:
    from . import google_books
    if not google_books.available():
        raise Skip("Google Books not enabled (GOOGLE_BOOKS_API_KEY)")
    rec = await google_books.by_isbn("9781787355774")  # UCL Press, 2021
    assert rec and "Smartphones" in rec["title"], "no record for a known ISBN"
    return rec["title"][:60]


async def _fallback_service() -> str:
    from . import fallback_service
    if not fallback_service.db_configured() and not fallback_service.api_configured():
        raise Skip("fallback service not configured")
    parts = []
    if fallback_service.db_configured():
        assert fallback_service.db_available(), "Fallback Mapping DB file not found"
        info = await asyncio.to_thread(fallback_service.db_info)
        parts.append(f"mapping DB ok ({len(info)} metadata keys)")
    if fallback_service.api_configured():
        # Asks for no file, so nothing is spent.
        probes = await fallback_service.probe_urls(force=True)
        up = [p["url"] for p in probes if p["ok"]]
        assert up, "no Fallback URL answers: " + "; ".join(f"{p['url']}: {p['detail']}" for p in probes)
        parts.append(f"{len(up)}/{len(probes)} Fallback URLs up"
                     + (" via proxy" if config.fallback_proxy_url else ""))
    return ", ".join(parts)


Probe = Callable[[], Awaitable[str]]

# Cheap probes: a handful of API calls, a few seconds in all.
QUICK: dict[str, Probe] = {
    "crossref": _crossref,
    "openalex": _openalex,
    "semantic_scholar": _semantic_scholar,
    "unpaywall": _unpaywall,
    "scite": _scite,
    "primo": _primo,
    "core_search": _core_search,
    "heinonline": _heinonline,
    "proquest": _proquest,
    "overton": _overton,
    "dimensions": _dimensions,
    "zotero_web_api": _zotero_web_api,
    "scrapling": _scrapling,
    "fallback_service": _fallback_service,
    "google_books": _google_books,
}
# Slow probes that move whole files: run daily, or on request.
FULL: dict[str, Probe] = {
    "core_download": _core_download,
    "proquest_pdf": _proquest_pdf,
    "browser_pdf_via_proxy": _browser_pdf,
}


async def _run_one(name: str, probe: Probe, timeout: float) -> ProbeResult:
    started = time.monotonic()
    try:
        detail = await asyncio.wait_for(probe(), timeout)
        status = "ok"
    except Skip as exc:
        status, detail = "skipped", str(exc)
    except asyncio.TimeoutError:
        status, detail = "fail", f"timed out after {timeout:.0f} s"
    except Exception as exc:  # every failure is a finding, whatever its type
        status, detail = "fail", f"{type(exc).__name__}: {exc}"[:500]
    return ProbeResult(name, status, round(time.monotonic() - started, 1), detail)


async def run(full: bool = False, only: list[str] | None = None) -> list[ProbeResult]:
    """Run the quick probes concurrently, then the slow ones in turn."""
    probes = dict(QUICK, **FULL) if full or only else dict(QUICK)
    if only:
        probes = {k: v for k, v in probes.items() if k in set(only)}
    quick = [n for n in probes if n in QUICK]
    results = list(await asyncio.gather(*(_run_one(n, probes[n], 60) for n in quick)))
    for name in (n for n in probes if n not in QUICK):  # one browser at a time
        results.append(await _run_one(name, probes[name], 180))
    return results


def format_report(results: list[ProbeResult]) -> str:
    mark = {"ok": "OK  ", "fail": "FAIL", "skipped": "skip"}
    failing = [r.name for r in results if r.status == "fail"]
    head = (f"{len(failing)} of {len(results)} pathways failing: {', '.join(failing)}"
            if failing else f"All {sum(r.status == 'ok' for r in results)} checked pathways working.")
    lines = [f"{mark[r.status]} {r.name:<22} {r.seconds:>6.1f}s  {r.detail}" for r in results]
    return head + "\n\n" + "\n".join(lines)


_SUMMARY_PREFIX = "Health check: "


def file_failures(results: list[ProbeResult]) -> list[str]:
    """File one feedback item per failing probe unless one is already open."""
    from . import feedback

    open_items = feedback.list_items(status="open", limit=100) + feedback.list_items(
        status="triaged", limit=100)
    already = {i["summary"] for i in open_items if i.get("tool_name") == "source_health"}
    filed = []
    for r in results:
        summary = f"{_SUMMARY_PREFIX}{r.name} failing"
        if r.status != "fail" or summary in already:
            continue
        item = feedback.submit({
            "category": "bug", "severity": "high", "summary": summary,
            "tool_name": "source_health", "client": "daily health check",
            "details": (f"The daily source health check found the {r.name} pathway failing.\n\n"
                        f"{r.detail}\n\nFull report:\n{format_report(results)}"),
            "reproduction_steps": [f"source_health(only=['{r.name}'])"],
        })
        filed.append(item["id"])
    return filed


async def daily_loop(hour: int = 5) -> None:
    """Run every probe once a day at ``hour`` local time and file failures."""
    if os.getenv("SOURCE_HEALTH_DAILY", "true").lower() not in ("true", "1", "yes"):
        return
    while True:
        now = datetime.now()
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            results = await run(full=True)
            filed = file_failures(results)
            logger.info("Daily health check: %s",
                        format_report(results).splitlines()[0]
                        + (f" (filed {', '.join(filed)})" if filed else ""))
        except Exception as exc:
            logger.warning("Daily health check could not run: %s", exc)


def as_dicts(results: list[ProbeResult]) -> list[dict]:
    return [asdict(r) for r in results]
