# Webapp API

All endpoints mount under `/webapp`.  Auth endpoints and `/api/health` are open; everything else requires a valid session cookie (set by `POST /api/auth/login`).

Interactive docs: `/webapp/api/docs`

## Auth

| Method | Path | Body / Params | Response |
|--------|------|---------------|----------|
| GET | `/api/health` | — | `{ok: true}` |
| POST | `/api/auth/login` | `{password}` | `{ok: true}` + cookie |
| POST | `/api/auth/logout` | — | `{ok: true}` |

## Search

| Method | Path | Params | Notes |
|--------|------|--------|-------|
| GET | `/api/search` | `q`, `semantic_query`, `limit`, `zotero_only`, `exclude_local`, `semantic`, `include_scite`, `domain_hint` (`auto`\|`law`\|`general`), `source`, `policy_counts`, `start_year`, `end_year` | Unified search pipeline; library and elsewhere each capped at `limit`; `diagnostics` gives per-source timings and counts, the domain used and why law mode switched on |
| GET | `/api/semantic` | `q`, `k`, `library_id` | Semantic Zotero search |
| GET | `/api/paper` | `doi` | Single-paper metadata |

## Article

| Method | Path | Params | Notes |
|--------|------|--------|-------|
| GET | `/api/article` | `doi` \| `zotero_key` \| `url` \| `isbn` \| `ref`; `document`, `use_proxy` | Fetch article (or any document at `url` with `document=true`); returns `cache_key`, viewer availability and provenance (`identity`, `content_warnings`, `rejected_sources`). A failure is a 200 with `cache_key=""`, `error`, `failure_hints` and `browser_acquisition` |
| GET | `/api/article/text` | `cache_key` | Extracted text + section index |
| GET | `/api/article/html` | `cache_key` | Cleaned HTML (404 when unavailable) |
| GET | `/api/article/pdf` | `cache_key` | PDF bytes; Range supported |
| GET | `/api/article/highlights` | `cache_key`, `q`, `k` | BM25 passages + PDF page rects |
| GET | `/api/article/in_article` | `cache_key`, `q` | BM25 search with dispersion heatmap |

**Viewer selection rule:** call `/api/article` first; the `viewers` field tells you which of `{pdf, html, text}` are available for that `cache_key`.

## Citations

| Method | Path | Params | Notes |
|--------|------|--------|-------|
| GET | `/api/citations` | `doi`, `direction` (`in`\|`out`\|`tree`), `limit`, `keywords`, `keywords_in` (`title_abstract`\|`full_text`), `start_year`, `end_year` | OpenAlex and Dimensions merged; `totals` per index, `sources` per item |
| GET | `/api/citations/search` | `doi`, `q`, `direction` (`in`\|`out`), `limit` | Keyword-filtered citations |

## Zotero

| Method | Path | Params | Notes |
|--------|------|--------|-------|
| GET | `/api/zotero/libraries` | — | All Zotero libraries |
| GET | `/api/zotero/search` | `q`, `limit` | Lexical Zotero search |
| GET | `/api/zotero/deeplink` | `zotero_key` | `{select_url, open_pdf_url}` for desktop hand-off |

## Research tools

| Method | Path | Params | Notes |
|--------|------|--------|-------|
| GET | `/api/capabilities` | — | Which optional sources are configured, and the reranker |
| GET | `/api/fulltext` | `q` \| `cites_doi` \| `similar_to`; `search_in`, `types`, `start_year`, `end_year`, `sort`, `by_year`, `limit`, `offset` | Dimensions full-text search; preprints folded into published versions |
| GET | `/api/policy` | `q` \| `cites_doi` \| `id`; `country`, `source_type`, `start_year`, `end_year`, `page` | Overton policy documents |
| GET | `/api/books` | `q`, `limit`, `start_year`, `end_year`, `free_only`, `order` | Google Books, with `zotero_key` when the ISBN is in the library |
| GET | `/api/discover` | `dois` (comma-separated), `limit` | Related work by citation-graph position |
| GET | `/api/paper/summary` | `doi` | Metadata, Dimensions metrics, policy uptake, `in_zotero` |
| GET | `/api/export` | `dois`, `fmt` (`bibtex`\|`csl-json`) | `{text, unresolved}` |
| POST | `/api/zotero/save` | `{items: [{doi, title, authors, year, venue, work_type}]}` | Explicit save to Zotero; other keys are dropped |
| GET | `/api/sources/health` | — | Last source-health report |
| POST | `/api/sources/health/run` | `{full, only}` | Run the source-health probes |
| GET | `/api/feedback` | `status`, `limit` | Feedback queue |

## Interface

The single-page app (`webapp/`) is React with TanStack Router and Query, styled by one hand-written stylesheet (`src/index.css`): Times New Roman, black on white, one text size. Pages: Search, Full text, Citations (cited by, references, related), Policy, Books, Marked (a list of ticked works kept in the browser, for BibTeX/CSL-JSON export, adding to Zotero together, and related-work discovery), Status, and the reader. Pages for unconfigured sources are hidden. With no field focused, `/` jumps to the main field, `s f c p b m t` switch pages and `?` lists the keys.
