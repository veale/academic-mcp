"""Configuration loaded from environment / .env file."""

import logging
import os
from pathlib import Path
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


@dataclass
class Config:
    # ── External API keys ────────────────────────────────────────────
    unpaywall_email: str = field(
        default_factory=lambda: os.getenv("UNPAYWALL_EMAIL", "")
    )
    semantic_scholar_api_key: str = field(
        default_factory=lambda: os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")
    )
    openalex_api_key: str = field(
        default_factory=lambda: os.getenv("OPENALEX_API_KEY", "")
    )

    # ── Ex Libris Primo ──────────────────────────────────────────────
    primo_domain: str = field(
        default_factory=lambda: os.getenv("PRIMO_DOMAIN", "")
    )
    primo_vid: str = field(
        default_factory=lambda: os.getenv("PRIMO_VID", "")
    )
    primo_tab: str = field(
        default_factory=lambda: os.getenv("PRIMO_TAB", "Everything")
    )
    primo_search_scope: str = field(
        default_factory=lambda: os.getenv("PRIMO_SEARCH_SCOPE", "MyInst_and_CI")
    )

    # ── GOST proxy (institutional access) ────────────────────────────
    # Passed to httpx for proxied fetches *and* forwarded to the remote
    # Scrapling MCP server / local StealthyFetcher as the ``proxy`` arg.
    gost_proxy_url: str = field(
        default_factory=lambda: os.getenv("GOST_PROXY_URL", "")
    )
    institutional_proxy_auto: bool = field(
        default_factory=lambda: os.getenv("INSTITUTIONAL_PROXY_AUTO", "true").lower()
        in ("true", "1", "yes")
    )

    # ── Stealth browser ──────────────────────────────────────────────
    use_stealth_browser: bool = field(
        default_factory=lambda: os.getenv("USE_STEALTH_BROWSER", "true").lower()
        in ("true", "1", "yes")
    )

    # Remote Scrapling MCP server (``scrapling mcp --http``).
    # When set, the fetcher acts as a Streamable HTTP MCP client and calls
    # the remote tool instead of launching a local Chromium instance.
    # Example: http://scrapling-mcp:8000/mcp
    scrapling_mcp_url: str = field(
        default_factory=lambda: os.getenv("SCRAPLING_MCP_URL", "")
    )
    scrapling_mcp_auth_token: str = field(
        default_factory=lambda: os.getenv("SCRAPLING_MCP_AUTH_TOKEN", "")
    )

    # ── PDF cache ────────────────────────────────────────────────────
    pdf_cache_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("PDF_CACHE_DIR", "~/.cache/academic-mcp/pdfs")
        ).expanduser()
    )
    pdf_cache_max_bytes: int = field(
        default_factory=lambda: int(
            os.getenv("PDF_CACHE_MAX_BYTES", str(2 * 1024 * 1024 * 1024))
        )
    )

    # ── Context limits ───────────────────────────────────────────────
    max_context_length: int = field(
        default_factory=lambda: int(os.getenv("MAX_CONTEXT_LENGTH", "100000"))
    )
    # Upper bound on text extracted and cached per document.  Responses are
    # still limited to MAX_CONTEXT_LENGTH; long works are read with
    # mode='range' / search_in_article over the whole cached text.
    extract_max_chars: int = field(
        default_factory=lambda: int(os.getenv("EXTRACT_MAX_CHARS", "4000000"))
    )

    # ── External-API response cache ──────────────────────────────────
    # Agent loops re-issue near-identical searches; a short TTL turns the
    # repeats into instant hits and keeps Semantic Scholar from 429ing.
    # Set SEARCH_CACHE_TTL=0 to disable caching entirely.
    search_cache_ttl: float = field(
        default_factory=lambda: float(os.getenv("SEARCH_CACHE_TTL", "900"))
    )
    search_cache_maxsize: int = field(
        default_factory=lambda: int(os.getenv("SEARCH_CACHE_MAXSIZE", "256"))
    )

    # ── Lexical (FTS5) index over the Zotero library ─────────────────
    # A BM25-ranked SQLite FTS5 mirror of the library, kept in the cache dir
    # and synced incrementally like the semantic index. Replaces the
    # `LIKE '%term%'` table scans in zotero_sqlite.search_items.
    lexical_index_enabled: bool = field(
        default_factory=lambda: os.getenv("LEXICAL_INDEX_ENABLED", "true").lower()
        in ("true", "1", "yes")
    )
    # Characters of .zotero-ft-cache full text indexed per item. The index is
    # roughly the size of the text it holds, so this is the main disk-size
    # knob. 0 indexes metadata only (title/authors/abstract/venue/tags).
    fts_fulltext_max_chars: int = field(
        default_factory=lambda: int(os.getenv("FTS_FULLTEXT_MAX_CHARS", "30000"))
    )

    # ── Background article prewarm ───────────────────────────────────
    # After a search, opportunistically pull full text for the top few local
    # hits into the article cache so the likely next fetch_fulltext is instant.
    prewarm_enabled: bool = field(
        default_factory=lambda: os.getenv("PREWARM_ENABLED", "true").lower()
        in ("true", "1", "yes")
    )
    prewarm_max_articles: int = field(
        default_factory=lambda: int(os.getenv("PREWARM_MAX_ARTICLES", "3"))
    )

    # ── Auto-import to Zotero ─────────────────────────────────────────
    # When enabled, PDFs fetched from the web (not from Zotero) are
    # automatically added to the local Zotero library with full metadata.
    # Requires Zotero desktop to be running (local API at localhost:23119).
    # The .article.json text cache is kept; only the PDF moves to Zotero.
    auto_import_to_zotero: bool = field(
        default_factory=lambda: os.getenv("AUTO_IMPORT_TO_ZOTERO", "false").lower()
        in ("true", "1", "yes")
    )

    # ── CORE.ac.uk (OA paper aggregator, 300M+ papers) ───────────────
    core_api_key: str = field(
        default_factory=lambda: os.getenv("CORE_API_KEY", "")
    )

    # ── HeinOnline (law journals, via the institutional proxy) ───────
    # Used only when GOST_PROXY_URL is set: law searches (domain_hint='law')
    # and reading HeinOnline articles. Set false to switch it off.
    heinonline_enabled: bool = field(
        default_factory=lambda: os.getenv("HEINONLINE_ENABLED", "true").lower()
        in ("true", "1", "yes")
    )

    # ── ProQuest (theses, Policy File, full text; via the institutional proxy) ──
    # Used only when GOST_PROXY_URL is set and the proxy's exit IP is
    # registered with ProQuest: thesis search in search_papers, Policy File in
    # search_policy, docview URLs and a full-text tier for DOIs.
    proquest_enabled: bool = field(
        default_factory=lambda: os.getenv("PROQUEST_ENABLED", "true").lower()
        in ("true", "1", "yes")
    )

    # ── Overton (policy documents and their citations of research) ───
    # Personal key from app.overton.io ("Generate API call"); 1 call/second.
    overton_api_key: str = field(
        default_factory=lambda: os.getenv("OVERTON_API_KEY", "").strip()
    )

    # ── Dimensions (full-text search, citations, field-normalised metrics) ──
    # Key from app.dimensions.ai (API access); 30 requests/minute per IP.
    dimensions_api_key: str = field(
        default_factory=lambda: os.getenv("DIMENSIONS_API_KEY", "").strip()
    )
    # Add Dimensions title/abstract hits to search_papers (when a key is set).
    dimensions_in_search: bool = field(
        default_factory=lambda: os.getenv("DIMENSIONS_IN_SEARCH", "true").lower()
        in ("true", "1", "yes")
    )
    # Largest relevance bonus search_papers gives for a high field citation
    # ratio, as a fraction of the spread between the best and 10th-best
    # reranker scores (0 turns the prior off; retracted works still sink).
    dimensions_rank_weight: float = field(
        default_factory=lambda: float(os.getenv("DIMENSIONS_RANK_WEIGHT", "0.15") or 0)
    )

    # ── Last-resort fallback service (DOI / ISBN → file) ─────────────
    # A read-only SQLite "Fallback Mapping DB" maps DOIs and ISBNs to file
    # MD5s; a download API at FALLBACK_URL_1 (then _2, _3 if the first is
    # offline) turns an MD5 into a download link. Used only when every other
    # tier has failed or is very likely to fail. See README "Fallback service".
    fallback_db_path: str = field(
        default_factory=lambda: os.getenv("FALLBACK_DB_PATH", "").strip()
    )
    fallback_urls: list[str] = field(
        default_factory=lambda: [
            u.strip().rstrip("/") for u in (
                os.getenv("FALLBACK_URL_1", ""), os.getenv("FALLBACK_URL_2", ""),
                os.getenv("FALLBACK_URL_3", ""),
            ) if u.strip()
        ]
    )
    fallback_api_path: str = field(
        default_factory=lambda: os.getenv("FALLBACK_API_PATH", "/dyn/api/fast_download.json").strip()
    )
    fallback_api_key: str = field(
        default_factory=lambda: os.getenv("FALLBACK_API_KEY", "").strip()
    )
    # Every request to the fallback URLs and their download links goes
    # through this proxy when set (http://, https:// or socks5://).
    fallback_proxy_url: str = field(
        default_factory=lambda: os.getenv("FALLBACK_PROXY_URL", "").strip()
    )
    # Formats tried, most machine-readable first. Others are listed by the
    # lookup tool but never downloaded automatically.
    fallback_formats: list[str] = field(
        default_factory=lambda: [
            f.strip().lower() for f in os.getenv("FALLBACK_FORMATS", "epub,pdf").split(",") if f.strip()
        ]
    )
    # Use the fallback before the slow browser tiers when those are very
    # likely to fail (a book, or a closed paper with no institutional proxy).
    fallback_early: bool = field(
        default_factory=lambda: os.getenv("FALLBACK_EARLY", "true").lower()
        in ("true", "1", "yes")
    )
    # Downloads attempted per request (each may count against an allowance).
    # Files from the fallback service are not auto-imported into Zotero
    # unless this is set (AUTO_IMPORT_TO_ZOTERO must also be on).
    fallback_auto_import: bool = field(
        default_factory=lambda: os.getenv("FALLBACK_AUTO_IMPORT", "false").lower()
        in ("true", "1", "yes")
    )
    fallback_max_downloads: int = field(
        default_factory=lambda: max(1, int(os.getenv("FALLBACK_MAX_DOWNLOADS", "2")))
    )

    # ── Google Books (opt-in book search, ISBN metadata) ─────────────
    google_books_api_key: str = field(
        default_factory=lambda: os.getenv("GOOGLE_BOOKS_API_KEY", "").strip()
    )
    # Defaults to on when a key is set; the API also answers without one,
    # at a much lower daily quota.
    google_books_enabled: bool = field(
        default_factory=lambda: os.getenv(
            "GOOGLE_BOOKS_ENABLED", "true" if os.getenv("GOOGLE_BOOKS_API_KEY", "").strip() else "false",
        ).lower() in ("true", "1", "yes")
    )

    # ── Web search fallback ──────────────────────────────────────────
    # Serper.dev: Google results. 2,500 free queries (no CC), then $1/1K.
    serper_api_key: str = field(
        default_factory=lambda: os.getenv("SERPER_API_KEY", "")
    )
    # Brave Search: Own index. $5/mo free credits (~1K queries).
    brave_search_api_key: str = field(
        default_factory=lambda: os.getenv("BRAVE_SEARCH_API_KEY", "")
    )

    # ── SSRN authenticated access ────────────────────────────────────
    # JSON array of cookies exported from Firefox.
    ssrn_cookies: str = field(
        default_factory=lambda: os.getenv("SSRN_COOKIES", "")
    )

    # ── Semantic index provider ──────────────────────────────────────
    # Controls which embedder is used to build and query the Zotero
    # semantic index. In every case, vectors are stored locally (Chroma)
    # and query-time ANN runs locally — cloud providers only compute the
    # embedding for the text being indexed or for the query string.
    #
    #   SEMANTIC_PROVIDER   local | openai | gemini   (default: local)
    #   SEMANTIC_MODEL      provider-specific model name; any string the
    #                       provider accepts (see README for suggestions).
    #                       Defaults:
    #                         local  -> all-MiniLM-L6-v2
    #                         openai -> text-embedding-3-small
    #                         gemini -> gemini-embedding-001
    semantic_provider: str = field(
        default_factory=lambda: os.getenv("SEMANTIC_PROVIDER", "local").lower()
    )
    semantic_model: str = field(
        default_factory=lambda: os.getenv("SEMANTIC_MODEL", "").strip()
    )
    openai_api_key: str = field(
        default_factory=lambda: os.getenv("OPENAI_API_KEY", "")
    )
    gemini_api_key: str = field(
        default_factory=lambda: os.getenv("GEMINI_API_KEY", "")
    )

    # ── Local llama-server (OpenAI-compatible) ───────────────────────
    # When SEMANTIC_PROVIDER=openai and OPENAI_BASE_URL is set, the embedding
    # client talks to a local llama-server instead of api.openai.com.
    # No API key validation is enforced when the base URL is localhost.
    openai_base_url: str = field(
        default_factory=lambda: os.getenv("OPENAI_BASE_URL", "").strip()
    )

    # ── Bulk-mode embedding endpoint (optional) ───────────────────────
    # When SemanticIndex.sync() runs (the bulk path: full reindex or large
    # incremental top-up), the OpenAI client may be redirected to a
    # different endpoint with these overrides.  Search and incremental
    # single-item embedding (interactive path) always use the regular
    # OPENAI_BASE_URL / OPENAI_API_KEY.
    #
    # Typical use: cloud bulk + local interactive.  Set BULK_OPENAI_BASE_URL
    # to a cloud provider (DeepInfra, Together, OpenAI) for a fast one-time
    # backfill, leave OPENAI_BASE_URL pointing at your local llama-server
    # for ongoing low-latency queries.  SEMANTIC_MODEL must be the same on
    # both endpoints — the vectors must be in one space or the index is
    # poisoned.
    #
    # Any unset BULK_* var falls back to the corresponding OPENAI_* value,
    # so leaving these blank reproduces the prior single-endpoint behaviour.
    bulk_openai_base_url: str = field(
        default_factory=lambda: os.getenv("BULK_OPENAI_BASE_URL", "").strip()
    )
    bulk_openai_api_key: str = field(
        default_factory=lambda: os.getenv("BULK_OPENAI_API_KEY", "")
    )
    # When true (default), the interactive/query path also falls back to the
    # BULK_OPENAI_* endpoint when OPENAI_BASE_URL / OPENAI_API_KEY are blank.
    # Set to false to keep interactive queries strictly on the non-bulk endpoint.
    bulk_openai_fallback_query: bool = field(
        default_factory=lambda: os.getenv("BULK_OPENAI_FALLBACK_QUERY", "true").lower()
        in ("true", "1", "yes")
    )

    # ── Cross-encoder reranker (applied to semantic_search_zotero) ────
    # Provider chain: try `reranker_primary` first; on failure fall back to
    # `reranker_fallback`. Each may be one of:
    #   "openrouter"  — POST /v1/rerank to OpenRouter (cohere/rerank-v3.5 default)
    #   "local"       — sentence-transformers CrossEncoder loaded in-process
    #   "none"        — no reranking; bi-encoder order returned unchanged
    reranker_primary: str = field(
        default_factory=lambda: os.getenv("RERANKER_PRIMARY", "openrouter").lower()
    )
    reranker_fallback: str = field(
        default_factory=lambda: os.getenv("RERANKER_FALLBACK", "none").lower()
    )

    # Local cross-encoder model ID for sentence-transformers CrossEncoder.
    cross_reranker_model: str = field(
        default_factory=lambda: os.getenv("CROSS_RERANKER_MODEL", "BAAI/bge-reranker-v2-m3")
    )

    # OpenRouter rerank settings.
    openrouter_api_key: str = field(
        default_factory=lambda: os.getenv("OPENROUTER_API_KEY", "")
    )
    openrouter_rerank_model: str = field(
        default_factory=lambda: os.getenv("OPENROUTER_RERANK_MODEL", "cohere/rerank-v3.5")
    )
    # Override the rerank model for the search_papers (cross-source) reranker
    # specifically, leaving the cross-encoder Zotero reranker on the higher-
    # quality default. Useful for cost — e.g. set this to a cheaper model
    # if you do many search_papers calls.
    openrouter_api_rerank_model: str = field(
        default_factory=lambda: os.getenv(
            "OPENROUTER_API_RERANK_MODEL",
            os.getenv("OPENROUTER_RERANK_MODEL", "cohere/rerank-v3.5"),
        )
    )
    openrouter_base_url: str = field(
        default_factory=lambda: os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    )

    # Over-fetch multiplier applied to per-source limits in search_papers
    # when reranking is enabled. Higher → bigger candidate pool for the
    # reranker to choose from → better top-N quality. Capped at 50/source
    # to avoid hammering APIs.
    reranker_overfetch: int = field(
        default_factory=lambda: max(1, int(os.getenv("RERANKER_OVERFETCH", "4")))
    )
    reranker_overfetch_cap: int = field(
        default_factory=lambda: max(5, int(os.getenv("RERANKER_OVERFETCH_CAP", "50")))
    )

    # Number of chunks to retrieve from Chroma BEFORE reranking.
    # semantic_search_zotero(k=10) fetches cross_reranker_fetch=50 chunks,
    # reranks them, and returns the top 10.
    cross_reranker_fetch: int = field(
        default_factory=lambda: int(os.getenv("CROSS_RERANKER_FETCH", "50"))
    )

    # ── Semantic Zotero default ──────────────────────────────────────
    # When true (default), search_papers / search_and_read blend semantic
    # Zotero hits in parallel with the lexical sources. Set to false to
    # opt out globally; per-call `semantic=false` still overrides.
    semantic_default_on: bool = field(
        default_factory=lambda: os.getenv("SEMANTIC_DEFAULT_ON", "true").lower()
        in ("true", "1", "yes")
    )

    # ── PDF extraction backend ───────────────────────────────────────
    # When true, use pymupdf4llm for Markdown extraction (tables, multi-column,
    # bold/italic). Falls back to extract_text_with_sections on failure or if
    # the package is not installed. Default: false (existing pipeline).
    use_pymupdf4llm: bool = field(
        default_factory=lambda: os.getenv("USE_PYMUPDF4LLM", "true").lower()
        in ("true", "1", "yes")
    )

    def __post_init__(self):
        self.pdf_cache_dir.mkdir(parents=True, exist_ok=True)

    @property
    def proxy_dict(self) -> dict | None:
        """Return proxy config for httpx if GOST proxy is set."""
        if self.gost_proxy_url:
            return {
                "http://": self.gost_proxy_url,
                "https://": self.gost_proxy_url,
            }
        return None

    # ------------------------------------------------------------------
    # LRU cache eviction
    # ------------------------------------------------------------------

    def evict_cache_lru(self) -> None:
        """Delete the oldest cached files until the directory is under the
        size cap.

        Only touches ``*.pdf``, ``*.tmp``, and ``*.zip.tmp`` — never the
        DOI index JSON or other metadata files.  Files are sorted by
        modification time (oldest first) so recently-used papers survive.
        """
        evictable_suffixes = {
            ".pdf", ".tmp", ".article.json", ".charmap.bin",
            # fetch_document downloads
            ".docx", ".pptx", ".xlsx", ".xls", ".epub", ".doc",
        }
        try:
            entries = []
            total = 0
            for f in self.pdf_cache_dir.iterdir():
                if not f.is_file():
                    continue
                if f.suffix not in evictable_suffixes:
                    continue
                size = f.stat().st_size
                mtime = max(f.stat().st_mtime, f.stat().st_atime)
                entries.append((mtime, size, f))
                total += size

            if total <= self.pdf_cache_max_bytes:
                return

            entries.sort(key=lambda e: e[0])
            freed = 0
            target = total - self.pdf_cache_max_bytes
            for mtime, size, path in entries:
                try:
                    path.unlink()
                    freed += size
                    if freed >= target:
                        break
                except OSError:
                    pass

            logger.info(
                "Cache eviction: freed %.1f MB (was %.1f MB, cap %.1f MB)",
                freed / (1024 * 1024),
                total / (1024 * 1024),
                self.pdf_cache_max_bytes / (1024 * 1024),
            )
        except OSError as e:
            logger.debug("Cache eviction scan failed: %s", e)


config = Config()
