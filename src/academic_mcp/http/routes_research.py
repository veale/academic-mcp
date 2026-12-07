"""Webapp routes for the research tools beyond search and reading:
capabilities, Dimensions full-text search, policy documents (Overton),
books (Google Books), related work, paper summaries, citation export,
saving to Zotero, source health and the feedback inbox."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..config import config
from ..core.types import SearchHit
from .app import AuthRequired

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# GET /api/capabilities — which optional sources are configured
# ---------------------------------------------------------------------------

@router.get("/api/capabilities", dependencies=[AuthRequired])
async def capabilities() -> dict:
    from .. import dimensions, fallback_service, google_books, heinonline, overton, proquest
    return {
        "dimensions": dimensions.available(),
        "overton": overton.available(),
        "google_books": google_books.available(),
        "proquest": proquest.available(),
        "heinonline": heinonline.available(),
        "primo": bool(config.primo_domain and config.primo_vid),
        "core": bool(config.core_api_key),
        "fallback_service": fallback_service.db_available(),
        "semantic_default": config.semantic_default_on,
        "reranker": (config.reranker_primary or "none"),
    }


# ---------------------------------------------------------------------------
# GET /api/fulltext — Dimensions body-text / cites / similar search
# ---------------------------------------------------------------------------

class FulltextResponse(BaseModel):
    total: int
    offset: int
    results: list[SearchHit]
    by_year: list[tuple[int, int]] = []
    folded: int = 0
    error: str | None = None


@router.get("/api/fulltext", dependencies=[AuthRequired])
async def fulltext(
    q: str = "",
    cites_doi: str = "",
    similar_to: str = "",
    search_in: str = Query("full_text", pattern="^(full_text|full_text_exact|title_abstract|title)$"),
    types: str = "",
    start_year: int | None = None,
    end_year: int | None = None,
    sort: str = Query("relevance", pattern="^(relevance|citations)$"),
    by_year: bool = False,
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0, le=5000),
) -> FulltextResponse:
    from .. import dimensions, zotero
    from ..core import search as core_search

    if not dimensions.available():
        raise HTTPException(status_code=503, detail="Dimensions is not configured (DIMENSIONS_API_KEY).")
    q, cites_doi, similar_to = q.strip(), cites_doi.strip(), similar_to.strip()
    if not (q or cites_doi or similar_to):
        raise HTTPException(status_code=422, detail="Give a query, a DOI it must cite, or a passage.")
    type_list = [t for t in types.split(",") if t] or None
    try:
        if similar_to:
            page = await dimensions.similar(similar_to, limit=limit + offset, start_year=start_year,
                                            end_year=end_year, types=type_list)
            page.pubs = page.pubs[offset:]
        else:
            cites_id = None
            if cites_doi:
                seed = await dimensions.lookup_doi(cites_doi)
                if seed is None:
                    return FulltextResponse(total=0, offset=offset, results=[],
                                            error=f"{cites_doi} is not in Dimensions.")
                cites_id = seed.id
            page = await dimensions.search(
                dimensions.raw_expression(q) if q else "", index=search_in, limit=limit, skip=offset,
                start_year=start_year, end_year=end_year, types=type_list, cites_id=cites_id,
                by_year=by_year, sort="times_cited" if sort == "citations" else "relevance",
            )
    except dimensions.DimensionsError as exc:
        return FulltextResponse(total=0, offset=offset, results=[], error=dimensions.redact(str(exc)))
    zot_index = await zotero.get_doi_index()
    hits = [core_search.dimensions_hit(p, zot_index) for p in page.pubs]
    folded = _fold_versions(hits)
    return FulltextResponse(total=page.total, offset=offset, results=folded,
                            by_year=page.by_year, folded=len(hits) - len(folded))


def _fold_versions(hits: list[SearchHit]) -> list[SearchHit]:
    """One row per work: a preprint and its published version are folded."""
    from ..core import search as core_search

    out: list[SearchHit] = []
    by_title: dict[str, int] = {}
    for h in hits:
        key = core_search.normalize_title(h.title)
        if key and key in by_title:
            i = by_title[key]
            if out[i].work_type == "posted-content" and h.work_type != "posted-content":
                out[i] = h
            continue
        if key:
            by_title[key] = len(out)
        out.append(h)
    return out


# ---------------------------------------------------------------------------
# GET /api/policy — Overton policy documents
# ---------------------------------------------------------------------------

@router.get("/api/policy", dependencies=[AuthRequired])
async def policy(
    q: str = "",
    cites_doi: str = "",
    id: str = "",
    country: str = "",
    source_type: str = "",
    start_year: int | None = None,
    end_year: int | None = None,
    page: int = Query(1, ge=1, le=50),
) -> dict:
    from .. import overton, zotero

    if not overton.available():
        raise HTTPException(status_code=503, detail="Overton is not configured (OVERTON_API_KEY).")
    try:
        found = await overton.search_documents(
            q or None, cites_doi=cites_doi or None, policy_document_id=id or None,
            country=country or None, source_type=source_type or None,
            start_year=start_year, end_year=end_year, page=page,
        )
    except overton.OvertonError as exc:
        return {"total": 0, "page": page, "pages": 0, "documents": [], "error": overton.redact(str(exc))}
    zot_index = await zotero.get_doi_index()
    docs = []
    for d in found.documents:
        row = asdict(d)
        row["scholarly_refs"] = [
            {**r, "in_zotero": zotero._normalize_doi(r["doi"]) in zot_index}
            for r in row.get("scholarly_refs") or []
        ]
        docs.append(row)
    return {"total": found.total, "page": found.page, "pages": found.pages,
            "description": found.description, "documents": docs, "error": None}


# ---------------------------------------------------------------------------
# GET /api/books — Google Books
# ---------------------------------------------------------------------------

@router.get("/api/books", dependencies=[AuthRequired])
async def books(
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=40),
    start_year: int | None = None,
    end_year: int | None = None,
    free_only: bool = False,
    order: str = Query("relevance", pattern="^(relevance|newest)$"),
) -> dict:
    from .. import google_books, zotero_sqlite

    if not google_books.available():
        raise HTTPException(status_code=503, detail="Google Books is not enabled (GOOGLE_BOOKS_API_KEY).")
    try:
        found = await google_books.search(q, limit=limit, start_year=start_year, end_year=end_year,
                                          free_only=free_only, order=order)
    except Exception as exc:
        return {"total": 0, "results": [], "error": str(exc)[:300]}
    for rec in found.get("results") or []:
        rec["zotero_key"] = None
        for isbn in rec.get("isbns") or []:
            try:
                item = await zotero_sqlite.search_by_isbn(isbn)
            except Exception:
                item = None
            if item is not None:
                rec["zotero_key"] = item.key
                break
    return {**found, "error": None}


# ---------------------------------------------------------------------------
# GET /api/discover — related work by citation-graph position
# ---------------------------------------------------------------------------

@router.get("/api/discover", dependencies=[AuthRequired])
async def discover(
    dois: str = Query(..., min_length=3, description="Comma-separated seed DOIs"),
    limit: int = Query(25, ge=1, le=50),
):
    from ..core import discover as core_discover
    return await core_discover.discover_related([d for d in dois.split(",") if d.strip()], limit=limit)


# ---------------------------------------------------------------------------
# GET /api/paper/summary — metadata, Dimensions metrics, policy uptake
# ---------------------------------------------------------------------------

@router.get("/api/paper/summary", dependencies=[AuthRequired])
async def paper_summary(doi: str = Query(..., min_length=3)) -> dict:
    from .. import dimensions, overton, zotero
    from ..core import paper as core_paper

    async def _dims():
        if not dimensions.available():
            return None
        try:
            pub = await asyncio.wait_for(dimensions.lookup_doi(doi), 8)
        except Exception:
            return None
        return asdict(pub) if pub else None

    async def _uptake():
        if not overton.available():
            return None
        return await overton.uptake_line_or_none(doi)

    info, dims, uptake = await asyncio.gather(
        core_paper.get_paper(doi), _dims(), _uptake(), return_exceptions=True)
    if isinstance(info, Exception):
        raise HTTPException(status_code=404, detail=f"No record for {doi}: {info}")
    try:
        in_zotero = zotero._normalize_doi(info.doi or doi) in await zotero.get_doi_index()
    except Exception:
        in_zotero = False
    return {
        "in_zotero": in_zotero,
        "paper": info.model_dump(),
        "dimensions": dims if not isinstance(dims, Exception) else None,
        "policy_uptake": uptake if not isinstance(uptake, Exception) else None,
    }


# ---------------------------------------------------------------------------
# GET /api/export — BibTeX / CSL-JSON for DOIs
# ---------------------------------------------------------------------------

@router.get("/api/export", dependencies=[AuthRequired])
async def export(
    dois: str = Query(..., min_length=3, description="Comma-separated DOIs"),
    fmt: str = Query("bibtex", pattern="^(bibtex|csl-json)$"),
) -> dict:
    from ..core import export as core_export
    wanted = [d.strip() for d in dois.split(",") if d.strip()][:100]
    text, unresolved = await core_export.citations_for_dois(wanted, fmt)
    return {"text": text, "unresolved": unresolved}


# ---------------------------------------------------------------------------
# POST /api/zotero/save — add works to the Zotero library (explicit action)
# ---------------------------------------------------------------------------

class SaveRequest(BaseModel):
    items: list[dict]


@router.post("/api/zotero/save", dependencies=[AuthRequired])
async def zotero_save(body: SaveRequest):
    from ..core import zotero_save as core_save
    items = [{k: v for k, v in it.items() if k in ("doi", "title", "authors", "year", "venue", "work_type")}
             for it in body.items if isinstance(it, dict)]
    result = await core_save.save_items(items)
    return result.model_dump()


# ---------------------------------------------------------------------------
# Source health and feedback
# ---------------------------------------------------------------------------


@router.get("/api/tool-contract", dependencies=[AuthRequired])
async def tool_contract() -> dict:
    from .. import tool_contract as schema
    from ..server import list_tools
    visible = await list_tools()
    return {"sha256": schema.digest(), "tools": [t.model_dump(mode="json", exclude_none=True) for t in visible]}


@router.get("/api/acquisition", dependencies=[AuthRequired])
async def acquisition_status() -> dict:
    from .. import browser_acquisition
    return await browser_acquisition.status()


class AcquisitionAction(BaseModel):
    action: str


@router.post("/api/acquisition/{job_id}", dependencies=[AuthRequired])
async def acquisition_control(job_id: str, body: AcquisitionAction) -> dict:
    from .. import browser_acquisition
    try:
        result = await browser_acquisition.control(job_id, body.action)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if result is None:
        raise HTTPException(status_code=404, detail="Unknown acquisition job")
    return result

_last_health: dict = {}


@router.get("/api/sources/health", dependencies=[AuthRequired])
async def sources_health_last() -> dict:
    return _last_health or {"ran_at": None, "full": False, "results": []}


class HealthRunRequest(BaseModel):
    full: bool = False
    only: list[str] | None = None


@router.post("/api/sources/health/run", dependencies=[AuthRequired])
async def sources_health_run(body: HealthRunRequest) -> dict:
    from .. import source_health
    results = await source_health.run(full=body.full, only=body.only or None)
    report = {"ran_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "full": body.full,
              "results": source_health.as_dicts(results)}
    if not body.only:
        _last_health.clear()
        _last_health.update(report)
    return report


@router.get("/api/feedback", dependencies=[AuthRequired])
async def feedback_list(
    status: str = Query("open", pattern="^(open|triaged|in_progress|resolved|wont_fix|all)$"),
    limit: int = Query(30, ge=1, le=100),
) -> list[dict]:
    from .. import feedback
    try:
        return await asyncio.to_thread(feedback.list_items, None if status == "all" else status, limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
