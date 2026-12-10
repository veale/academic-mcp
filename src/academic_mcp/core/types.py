"""Return types for academic_mcp core functions.

All types are Pydantic models so they can be serialised directly to JSON
by the webapp layer (Phase 1+).  Import them in core modules and handlers.
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Libraries
# ---------------------------------------------------------------------------

class ZoteroIndexRefresh(BaseModel):
    doi_count: int
    index_path: str
    connections: dict  # backend -> status dict from zotero.check_connections()
    local_enabled: bool = False
    local_host: str = "localhost"
    local_port: int = 23119
    sqlite_active: bool = False


# ---------------------------------------------------------------------------
# Search / Zotero lookup
# ---------------------------------------------------------------------------

class DoiSearchResult(BaseModel):
    found: bool
    source: str  # "sqlite" | "doi_index"
    title: str | None = None
    doi: str | None = None
    library_name: str | None = None
    library_type: str | None = None
    item_type: str | None = None
    date: str | None = None
    authors: list[str] = []
    abstract: str | None = None
    key: str | None = None
    url: str | None = None


# ---------------------------------------------------------------------------
# Search results
# ---------------------------------------------------------------------------

class ScitePayload(BaseModel):
    supporting: int = 0
    contrasting: int = 0
    mentioning: int = 0
    citing: int = 0
    total: int = 0
    retracted: bool = False


class SearchHit(BaseModel):
    title: str
    authors: list[str] = Field(default_factory=list)
    year: str | int | None = None
    doi: str | None = None
    zotero_key: str | None = None
    abstract: str | None = None
    citations: int | None = None
    venue: str | None = None
    found_in: list[str] = Field(default_factory=list)
    in_zotero: bool = False
    has_oa_pdf: bool = False
    s2_id: str | None = None
    url: str | None = None
    work_type: str | None = None
    container_title: str | None = None
    # ISBN-13s of the book (or of the volume a chapter/proceedings paper is
    # in), for fetch_fulltext(isbn=...).
    isbns: list[str] = Field(default_factory=list)
    # Free-text legal citation line (cases/legislation/bills) shown before the
    # abstract; empty for non-legal items.
    reference_note: str | None = None
    # Top matching passages from the semantic (embedding) search, shown as
    # inset quotes (first as a preview, the rest behind "see more"). Already
    # retrieved for the query, so no extra compute. Semantic_zotero hits only.
    semantic_snippets: list[str] = Field(default_factory=list)
    # Zotero library context — needed for group-aware zotero:// deep links.
    zotero_library_type: str | None = None  # "user" | "group"
    zotero_group_id: int | None = None
    # Internal signals (underscore-prefixed in legacy dict form)
    semantic_similarity: float | None = None
    semantic_zotero_score: float | None = None
    # BM25 score from the FTS5 lexical index (bigger is better); None when the
    # hit came from a source other than the local lexical index.
    lexical_score: float | None = None
    scite_adjust: float | None = None
    primo_proxy_url: str | None = None
    primo_oa_url: str | None = None
    scite: ScitePayload | None = None
    # OpenAlex work id ("W…"): the handle for citation tools when there is no DOI.
    openalex_id: str | None = None
    # Policy documents citing this work (Overton); None when not looked up.
    policy_citations: int | None = None
    # Dimensions: publication id, field citation ratio (1 = field/year
    # average), relative citation ratio, citations in the last two years, and
    # its retraction flag. None when the work was not looked up there.
    dimensions_id: str | None = None
    fcr: float | None = None
    rcr: float | None = None
    recent_citations: int | None = None
    retracted: bool | None = None
    # Ranking prior from Dimensions metrics (added to semantic_similarity).
    dimensions_adjust: float | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Semantic search
# ---------------------------------------------------------------------------

class SemanticHit(BaseModel):
    item_key: str | None = None
    title: str | None = None
    doi: str | None = None
    score: float = 0.0
    rerank_score: float | None = None
    chunk_source: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    chunk_idx: int | None = None
    chunk_count: int | None = None
    snippet: str | None = None
    content_hash: str | None = None
    passage_id: str | None = None
    offsets_valid: bool = False


# ---------------------------------------------------------------------------
# Paper metadata
# ---------------------------------------------------------------------------

class PdfUrlInfo(BaseModel):
    url: str
    source: str


class PaperInfo(BaseModel):
    identifier: str
    title: str
    doi: str | None = None
    s2_id: str | None = None
    authors: list[str] = []
    year: int | str | None = None
    venue: str | None = None
    citation_count: int | None = None
    reference_count: int | None = None
    abstract: str | None = None
    tldr: str | None = None
    pdf_urls: list[PdfUrlInfo] = []
    is_oa: bool = False
    oa_type: str | None = None
    oa_container: str | None = None


# ---------------------------------------------------------------------------
# Citations / references
# ---------------------------------------------------------------------------

class CitationWorkItem(BaseModel):
    title: str
    doi: str | None = None
    openalex_id: str | None = None
    authors: list[str] = []
    year: int | None = None
    venue: str | None = None
    cited_by_count: int = 0
    abstract: str | None = None
    in_zotero: bool = False
    # Which graphs list this link: "openalex", "dimensions".
    sources: list[str] = []
    work_type: str | None = None
    fcr: float | None = None
    isbns: list[str] = []


class CitationsResult(BaseModel):
    doi: str
    direction: str  # "citations" | "references"
    total: int
    items: list[CitationWorkItem]
    dropped: int = 0
    error: str | None = None
    # Totals per graph ("openalex", "dimensions"); `total` is the larger.
    totals: dict[str, int] = {}
    # Notes on how the list was built (e.g. a source that failed).
    notes: list[str] = []


class CitationTreeResult(BaseModel):
    doi: str
    citations: CitationsResult | None = None
    references: CitationsResult | None = None


# ---------------------------------------------------------------------------
# Search in article
# ---------------------------------------------------------------------------

class TermMatch(BaseModel):
    char_start: int
    char_end: int
    snippet: str
    match_start: int | None = None  # offset of match start within snippet
    match_end: int | None = None    # offset of match end within snippet
    section: str | None = None
    bm25_score: float | None = None
    is_bm25: bool = False


class TermResult(BaseModel):
    term: str
    total_hits: int
    matches: list[TermMatch]
    segment_counts: list[int]  # 10 equal-segment counts


class InArticleResult(BaseModel):
    doi: str
    segment_length: int
    sections: list[dict]
    term_results: list[TermResult]


# ---------------------------------------------------------------------------
# PDF highlight geometry
# ---------------------------------------------------------------------------

class Rect(BaseModel):
    x0: float
    y0: float
    x1: float
    y1: float


class PageRects(BaseModel):
    page: int        # 0-indexed page number
    rects: list[Rect]


# ---------------------------------------------------------------------------
# Fetch / article retrieval
# ---------------------------------------------------------------------------

class Section(BaseModel):
    title: str
    char_start: int
    char_end: int
    level: int = 2
    keywords: list[str] = []
    word_count: int = 0
    is_infill: bool = False


class PreviewChunk(BaseModel):
    section_title: str | None  # None for pre-first-heading preamble
    text: str                  # raw text, possibly truncated
    word_count_total: int      # total words in the source section
    word_count_shown: int      # words actually included in text


class FetchMode(str, Enum):
    full = "full"
    sections = "sections"
    section = "section"
    preview = "preview"
    range = "range"


class ArticleId(BaseModel):
    doi: str | None = None
    zotero_key: str | None = None
    url: str | None = None
    # A book by ISBN (10 or 13, hyphens tolerated): the library copy, else
    # the fallback service.
    isbn: str | None = None
    # Any identifier or a title; resolved by core.refs into the fields above.
    ref: str | None = None


class FetchedArticle(BaseModel):
    # Identity
    doi: str
    cache_key: str = ""

    # Source pointers
    pdf_path: str | None = None
    html_path: str | None = None
    source: str = ""

    # Body — raw extracted text only. No headers, no markers, no markdown.
    text: str = ""
    sections: list[dict] = []
    section_detection: str = "unknown"
    word_count: int = 0
    metadata: dict = {}
    truncated: bool = False
    # Length of the whole cleaned text this result was cut from (0 = unknown);
    # the research ledger uses it to say what share of a work was sent.
    total_chars: int = 0

    # Mode result — structured, not pre-rendered
    mode: FetchMode = FetchMode.sections
    matched_section: Section | None = None
    available_sections: list[Section] = []
    range_chars: tuple[int, int] | None = None
    preview_chunks: list[PreviewChunk] = []

    # Provenance: is this text the requested work, and is it the whole work?
    identity: dict | None = None
    content_warnings: list[str] = []
    rejected_sources: list[dict] = []

    # Operational
    auto_import_status: str | None = None
    browser_acquisition: dict | None = None
    attempted_sources: list[str] = []
    error: str | None = None
    failure_hints: list[str] = []


# ---------------------------------------------------------------------------
# Book chapters
# ---------------------------------------------------------------------------

class BookChaptersResult(BaseModel):
    items: list[dict] = []
    book_title: str = ""
    isbns: list[str] = []
    seed_type: str = ""
    seed_doi: str = ""
    error: str | None = None
