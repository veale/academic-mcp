from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from ..core import citations as core_citations
from ..core import search as core_search
from ..core.types import CitationsResult, CitationTreeResult
from .app import AuthRequired
from .routes_search import SearchResponse

router = APIRouter()


# ---------------------------------------------------------------------------
# GET /api/citations   ?doi&direction=in|out|tree&limit
# ---------------------------------------------------------------------------

@router.get("/api/citations", dependencies=[AuthRequired])
async def get_citations(
    doi: str = Query(..., min_length=1),
    direction: str = Query("out", pattern="^(in|out|tree)$"),
    limit: int = Query(25, ge=1, le=50),
    keywords: str | None = None,
    keywords_in: str = Query("title_abstract", pattern="^(title_abstract|full_text)$"),
    start_year: int | None = None,
    end_year: int | None = None,
    openalex_id: str | None = None,
):
    """OpenAlex and Dimensions, merged (see core.citations). `in` = works
    citing the DOI, `out` = its references."""
    kw = (keywords or "").strip() or None
    common = dict(keywords=kw, limit=limit, start_year=start_year, end_year=end_year,
                  openalex_id=openalex_id)
    if direction == "in":
        return await core_citations.get_citations(doi, keywords_in=keywords_in, **common)
    if direction == "out":
        return await core_citations.get_references(doi, **common)
    return await core_citations.get_citation_tree(doi, **common)


# ---------------------------------------------------------------------------
# GET /api/citations/search   ?doi&q&direction=in|out
# ---------------------------------------------------------------------------

@router.get("/api/citations/search", dependencies=[AuthRequired])
async def search_citations(
    doi: str = Query(..., min_length=1),
    q: str = Query(..., min_length=1),
    direction: str = Query("out", pattern="^(in|out)$"),
    limit: int = Query(25, ge=1, le=50),
) -> SearchResponse:
    if direction == "in":
        citations_result = await core_citations.get_citations(doi, keywords=q, limit=limit)
    else:
        citations_result = await core_citations.get_references(doi, keywords=q, limit=limit)

    ranked = core_search.search_in_corpus(q, citations_result.items, limit=limit)
    return SearchResponse(results=ranked, query=q)
