"""core.citations — citation / reference graph lookups."""

from __future__ import annotations

import asyncio
import logging
import re

from .types import CitationWorkItem, CitationsResult, CitationTreeResult, BookChaptersResult
from .search import reconstruct_abstract as _reconstruct_abstract

logger = logging.getLogger(__name__)


def normalize_exclude_dois(exclude_dois: list[str] | None) -> set[str]:
    """Normalise user-supplied DOIs for exclusion filtering."""
    if not exclude_dois:
        return set()
    from ..zotero import _normalize_doi
    return {_normalize_doi(d) for d in exclude_dois if d}


def _filter_works(works: list[dict], exclude_norm: set[str]) -> tuple[list[dict], int]:
    """Remove works whose normalised DOI is in *exclude_norm*."""
    if not exclude_norm:
        return works, 0
    from ..zotero import _normalize_doi
    kept: list[dict] = []
    dropped = 0
    for w in works:
        raw = (w.get("doi") or "").replace("https://doi.org/", "")
        if raw and _normalize_doi(raw) in exclude_norm:
            dropped += 1
        else:
            kept.append(w)
    return kept, dropped


def _work_to_item(work: dict, zot_index: set[str]) -> CitationWorkItem:
    """Convert an OpenAlex work dict to a CitationWorkItem."""
    from ..zotero import _normalize_doi

    raw_doi = (work.get("doi") or "").replace("https://doi.org/", "")
    doi_norm = _normalize_doi(raw_doi) if raw_doi else None

    authorships = work.get("authorships") or []
    authors = [
        (a.get("author") or {}).get("display_name", "")
        for a in authorships[:4]
    ]

    primary_loc = work.get("primary_location") or {}
    source = primary_loc.get("source") or {}
    oa_id = (work.get("id") or "").split("/")[-1]

    abstract_inv = work.get("abstract_inverted_index")
    abstract = _reconstruct_abstract(abstract_inv) if abstract_inv else None

    return CitationWorkItem(
        title=work.get("title") or "Untitled",
        doi=raw_doi or None,
        openalex_id=oa_id or None,
        authors=authors,
        year=work.get("publication_year"),
        venue=source.get("display_name"),
        cited_by_count=work.get("cited_by_count") or 0,
        abstract=abstract,
        in_zotero=bool(doi_norm and doi_norm in zot_index),
        sources=["openalex"],
        work_type=(work.get("type") or None),
    )


# ---------------------------------------------------------------------------
# Dimensions: a second citation graph, merged with OpenAlex's
# ---------------------------------------------------------------------------

def _dims_enabled(doi: str) -> bool:
    from .. import dimensions
    return dimensions.available() and doi.startswith("10.")


def _looks_like_expression(text: str) -> bool:
    return bool(re.search(r'"|\bAND\b|\bOR\b|\bNOT\b|~\d|\*', text or ""))


def _dim_item(p, zot_index: set[str]) -> CitationWorkItem:
    from ..zotero import _normalize_doi
    from ..fallback_service import normalize_isbn

    doi_norm = _normalize_doi(p.doi) if p.doi else None
    return CitationWorkItem(
        title=p.title or "Untitled",
        doi=p.doi or None,
        authors=p.authors[:4],
        year=p.year,
        venue=p.venue or None,
        cited_by_count=p.times_cited or 0,
        abstract=p.abstract or None,
        in_zotero=bool(doi_norm and doi_norm in zot_index),
        sources=["dimensions"],
        work_type=p.crossref_type or None,
        fcr=p.fcr,
        isbns=[i for i in dict.fromkeys(normalize_isbn(x) for x in p.isbns) if i]
        if p.type in ("chapter", "monograph", "book", "proceeding") else [],
    )


def merge_graph_items(
    openalex_items: list[CitationWorkItem], dims_items: list[CitationWorkItem],
) -> list[CitationWorkItem]:
    """Union of two citation lists, one row per work, most-cited first.

    Rows match on DOI, or on title and year (±1) when either side has no DOI
    or one is a preprint of the other. The OpenAlex row is kept (it carries
    the OpenAlex id for further graph calls); Dimensions fills gaps and its
    higher citation count is used when the two disagree.
    """
    from ..zotero import _normalize_doi
    from .search import normalize_title, _is_preprint_doi

    out: list[CitationWorkItem] = []
    by_doi: dict[str, CitationWorkItem] = {}
    by_title: dict[str, list[CitationWorkItem]] = {}

    def _find(it: CitationWorkItem) -> CitationWorkItem | None:
        dn = _normalize_doi(it.doi) if it.doi else ""
        if dn and dn in by_doi:
            return by_doi[dn]
        tn = normalize_title(it.title)
        for other in by_title.get(tn, []) if tn else []:
            if it.year and other.year and abs(int(it.year) - int(other.year)) > 1:
                continue
            if not dn or not other.doi or _is_preprint_doi(it.doi) or _is_preprint_doi(other.doi):
                return other
        return None

    for it in [*openalex_items, *dims_items]:
        existing = _find(it)
        if existing is None:
            it = it.model_copy(deep=True)
            out.append(it)
            existing = it
        else:
            for src in it.sources:
                if src not in existing.sources:
                    existing.sources.append(src)
            existing.cited_by_count = max(existing.cited_by_count, it.cited_by_count)
            existing.in_zotero = existing.in_zotero or it.in_zotero
            for name in ("abstract", "venue", "openalex_id", "work_type", "fcr"):
                if not getattr(existing, name) and getattr(it, name):
                    setattr(existing, name, getattr(it, name))
            if not existing.isbns and it.isbns:
                existing.isbns = list(it.isbns)
            if it.doi and not _is_preprint_doi(it.doi) and (not existing.doi or _is_preprint_doi(existing.doi)):
                existing.doi = it.doi
        if existing.doi:
            by_doi.setdefault(_normalize_doi(existing.doi), existing)
        if it.doi:
            by_doi.setdefault(_normalize_doi(it.doi), existing)
        tn = normalize_title(existing.title)
        if tn and existing not in by_title.setdefault(tn, []):
            by_title[tn].append(existing)
    out.sort(key=lambda x: x.cited_by_count, reverse=True)
    return out


async def _dims_side(
    direction: str, doi: str, *, keywords: str | None, in_full_text: bool, limit: int,
    start_year: int | None, end_year: int | None, zot_index_task,
) -> tuple[list[CitationWorkItem], int | None, str]:
    """Dimensions' half of a citation/reference list: (items, total, note)."""
    from .. import dimensions

    try:
        if direction == "citations":
            seed, page = await asyncio.wait_for(dimensions.citing(
                doi, limit=limit, keywords=keywords, in_full_text=in_full_text,
                raw=bool(keywords and _looks_like_expression(keywords)),
                start_year=start_year, end_year=end_year,
            ), timeout=20)
        else:
            seed, page = await asyncio.wait_for(dimensions.references(
                doi, limit=limit, keywords=keywords, start_year=start_year, end_year=end_year,
            ), timeout=20)
    except Exception as exc:
        return [], None, f"Dimensions {direction} unavailable: {dimensions.redact(str(exc))[:200]}"
    if seed is None:
        return [], None, "Not in Dimensions."
    zot_index = await zot_index_task
    return [_dim_item(p, zot_index) for p in page.pubs], page.total, ""


def _filter_items(items: list[CitationWorkItem], exclude_norm: set[str]) -> tuple[list[CitationWorkItem], int]:
    if not exclude_norm:
        return items, 0
    from ..zotero import _normalize_doi
    kept = [i for i in items if not (i.doi and _normalize_doi(i.doi) in exclude_norm)]
    return kept, len(items) - len(kept)


async def _merged_direction(
    direction: str, doi: str, *, keywords: str | None, keywords_in: str, limit: int,
    start_year: int | None, end_year: int | None, openalex_id: str | None,
    exclude_norm: set[str], zot_index_task,
) -> CitationsResult:
    """OpenAlex and Dimensions lists for one direction, fetched together and merged."""
    from .. import apis

    fetch_limit = min(limit + len(exclude_norm), 200) if exclude_norm else limit
    full_text = keywords_in == "full_text" and bool(keywords) and direction == "citations"
    oa_fn = apis.openalex_citations if direction == "citations" else apis.openalex_references

    async def _oa():
        if full_text:
            return None  # OpenAlex cannot search the citers' full text
        return await oa_fn(doi, search=keywords, limit=fetch_limit, start_year=start_year,
                           end_year=end_year, openalex_id=openalex_id)

    async def _dims():
        if not _dims_enabled(doi):
            return [], None, ""
        return await _dims_side(direction, doi, keywords=keywords, in_full_text=full_text,
                                limit=fetch_limit, start_year=start_year, end_year=end_year,
                                zot_index_task=zot_index_task)

    oa_data, dims = await asyncio.gather(_oa(), _dims(), return_exceptions=True)
    zot_index = await zot_index_task
    notes: list[str] = []
    totals: dict[str, int] = {}
    oa_items: list[CitationWorkItem] = []
    oa_error = None
    if isinstance(oa_data, Exception):
        oa_error = str(oa_data)
        notes.append(f"OpenAlex {direction} unavailable: {oa_error[:200]}")
    elif oa_data is not None:
        oa_items = [_work_to_item(w, zot_index) for w in oa_data.get("results", [])]
        totals["openalex"] = oa_data.get("meta", {}).get("count", len(oa_items))
    dims_items: list[CitationWorkItem] = []
    if isinstance(dims, Exception):
        notes.append(f"Dimensions {direction} unavailable: {dims}")
    else:
        dims_items, dims_total, note = dims
        if dims_total is not None:
            totals["dimensions"] = dims_total
        if note and _dims_enabled(doi):
            notes.append(note)
    if full_text and _dims_enabled(doi):
        notes.append("Filtered by the citing works' FULL TEXT (Dimensions); OpenAlex cannot do this, "
                     "so its citers are not included.")
    if full_text and not _dims_enabled(doi):
        notes.append("keywords_in='full_text' needs Dimensions (DIMENSIONS_API_KEY) and a DOI.")
    if not oa_items and not dims_items and oa_error and "dimensions" not in totals:
        return CitationsResult(doi=doi, direction=direction, total=0, items=[], error=oa_error)
    merged = merge_graph_items(oa_items, dims_items)
    merged, dropped = _filter_items(merged, exclude_norm)
    return CitationsResult(
        doi=doi, direction=direction, total=max(totals.values(), default=len(merged)),
        items=merged[:limit], dropped=dropped, totals=totals, notes=notes,
    )


async def get_citations(
    doi: str,
    *,
    keywords: str | None = None,
    keywords_in: str = "title_abstract",
    limit: int = 25,
    start_year: int | None = None,
    end_year: int | None = None,
    openalex_id: str | None = None,
    exclude_dois: list[str] | None = None,
) -> CitationsResult:
    """Works citing *doi*: OpenAlex and Dimensions, merged and deduplicated.

    ``keywords_in='full_text'`` filters the citers by their full text
    (Dimensions only; OpenAlex cannot).
    """
    from .. import zotero

    zot_task = asyncio.ensure_future(_zot_index())
    return await _merged_direction(
        "citations", doi, keywords=keywords, keywords_in=keywords_in, limit=min(limit, 50),
        start_year=start_year, end_year=end_year, openalex_id=openalex_id,
        exclude_norm=normalize_exclude_dois(exclude_dois), zot_index_task=zot_task,
    )


async def get_references(
    doi: str,
    *,
    keywords: str | None = None,
    limit: int = 25,
    start_year: int | None = None,
    end_year: int | None = None,
    openalex_id: str | None = None,
    exclude_dois: list[str] | None = None,
) -> CitationsResult:
    """Works *doi* cites: OpenAlex and Dimensions, merged and deduplicated."""
    zot_task = asyncio.ensure_future(_zot_index())
    return await _merged_direction(
        "references", doi, keywords=keywords, keywords_in="title_abstract", limit=min(limit, 50),
        start_year=start_year, end_year=end_year, openalex_id=openalex_id,
        exclude_norm=normalize_exclude_dois(exclude_dois), zot_index_task=zot_task,
    )


async def _zot_index() -> set[str]:
    from .. import zotero
    try:
        return await zotero.get_doi_index()
    except Exception:
        return set()


async def get_citation_tree(
    doi: str,
    *,
    keywords: str | None = None,
    limit: int = 10,
    start_year: int | None = None,
    end_year: int | None = None,
    openalex_id: str | None = None,
    exclude_dois: list[str] | None = None,
) -> CitationTreeResult:
    """Both directions concurrently, each merged across OpenAlex and Dimensions."""
    from .. import apis

    limit = min(limit, 25)
    exclude_norm = normalize_exclude_dois(exclude_dois)

    # Resolve the OpenAlex id once rather than in each direction.
    if not openalex_id:
        try:
            openalex_id = await apis._resolve_openalex_filter_id(doi)
        except Exception:
            openalex_id = None

    zot_task = asyncio.ensure_future(_zot_index())
    common = dict(keywords=keywords, keywords_in="title_abstract", limit=limit,
                  start_year=start_year, end_year=end_year, openalex_id=openalex_id,
                  exclude_norm=exclude_norm, zot_index_task=zot_task)
    cits, refs = await asyncio.gather(
        _merged_direction("citations", doi, **common),
        _merged_direction("references", doi, **common),
    )
    return CitationTreeResult(doi=doi, citations=cits, references=refs)


# ---------------------------------------------------------------------------
# Book chapters
# ---------------------------------------------------------------------------

BOOK_TYPES: frozenset[str] = frozenset({"book", "edited-book", "monograph", "reference-book"})
CHAPTER_TYPES: frozenset[str] = frozenset({"book-chapter", "reference-entry", "book-part", "book-section"})


def _page_sort_key(item: dict) -> tuple:
    """Sort chapters by first page number when available; otherwise by title."""
    page = item.get("page") or ""
    first = page.split("-")[0].strip()
    try:
        return (0, int(first))
    except (TypeError, ValueError):
        return (1, (item.get("title") or [""])[0].lower())


async def get_book_chapters(
    doi: str,
    isbn: str,
    keywords: str | None,
    limit: int,
) -> BookChaptersResult:
    """Resolve book chapters from Crossref given a seed DOI or ISBN."""
    from .. import apis
    from ..zotero import _normalize_doi

    raw_doi = doi.replace("https://doi.org/", "").replace("http://doi.org/", "") or None
    seed: dict | None = None
    seed_type: str = ""
    isbns: list[str] = []
    container_title: str | None = None

    if raw_doi:
        try:
            seed = await apis.crossref_work(raw_doi)
        except Exception as e:
            logger.debug("Crossref lookup failed for %s: %s", raw_doi, e)
        if seed:
            seed_type = (seed.get("type") or "").lower()
            isbns = [apis._normalize_isbn(i) for i in (seed.get("ISBN") or []) if i]
            ct_list = seed.get("container-title") or []
            if ct_list:
                container_title = ct_list[0]
            elif seed_type in BOOK_TYPES:
                title_list = seed.get("title") or []
                container_title = title_list[0] if title_list else None

    if isbn:
        isbns.insert(0, apis._normalize_isbn(isbn))
    isbns = list(dict.fromkeys([i for i in isbns if i]))

    if not isbns and not container_title:
        return BookChaptersResult(
            seed_doi=raw_doi or "",
            error=(
                f"Could not resolve a book identifier from {doi or isbn}. "
                "Crossref returned no ISBN or container-title. Try passing the ISBN directly "
                "via the 'isbn' parameter."
            ),
        )

    items: list[dict] = []
    seen: set[str] = set()
    for _isbn in isbns:
        try:
            batch = await apis.crossref_book_chapters(isbn=_isbn, keywords=keywords, limit=limit)
        except Exception as e:
            logger.warning("Crossref chapter query failed for ISBN %s: %s", _isbn, e)
            continue
        for it in batch:
            d = (it.get("DOI") or "").lower()
            if d and d not in seen:
                seen.add(d)
                items.append(it)

    if not items and container_title:
        try:
            batch = await apis.crossref_book_chapters(
                container_title=container_title, keywords=keywords, limit=limit,
            )
        except Exception as e:
            logger.warning("Crossref chapter query failed for title %r: %s", container_title, e)
            batch = []
        for it in batch:
            d = (it.get("DOI") or "").lower()
            if d and d not in seen:
                seen.add(d)
                items.append(it)

    items.sort(key=_page_sort_key)
    items = items[:limit]

    book_title = container_title or ""
    if seed and seed_type in BOOK_TYPES and not book_title:
        title_list = seed.get("title") or []
        book_title = title_list[0] if title_list else ""

    return BookChaptersResult(
        items=items,
        book_title=book_title,
        isbns=isbns,
        seed_type=seed_type,
        seed_doi=raw_doi or "",
    )
