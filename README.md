# Academic Research MCP Server

An MCP server that searches academic papers and books, fetches full text (by DOI, ISBN, Zotero key or URL), and returns content ready for LLM context windows. Designed for zero-RAM PDF handling, HTML article extraction, native async I/O, and Zotero-first retrieval.

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                        MCP Server                                │
│                                                                  │
│  Tools:                                                          │
│  ├── search_papers       (Zotero + S2 + OpenAlex + Primo)        │
│  │     domain_hint: auto | law | general  (law → law sources)   │
│  │     include_scite: true  (Scite tallies + retraction signals)   │
│  │     semantic: true       (blend semantic Zotero hits)            │
│  ├── search_zotero       (search your Zotero library)            │
│  ├── search_by_doi       (instant DOI lookup via SQLite)         │
│  ├── get_paper           (metadata by DOI)                       │
│  ├── scite_enrich        (citation tallies + retraction signal)  │
│  ├── scite_check_retractions (library retraction scan)           │
│  ├── fetch_fulltext      (multi-strategy HTML + PDF extraction)  │
│  │     doi | isbn | zotero_key | url | ref (any of these)        │
│  │     mode: full | sections | preview | section | range         │
│  │     source: auto | html                                       │
│  ├── search_books        (Google Books, opt-in; books → ISBN →   │
│  │                        fetch_fulltext(isbn=...))              │
│  ├── fallback_lookup     (files the fallback service lists for a │
│  │                        DOI/ISBN; shown when it is configured) │
│  ├── fetch_document      (any PDF/Word/PPT/Excel URL → Markdown)  │
│  ├── search_policy       (Overton: policy docs + policy uptake)  │
│  ├── search_publication_text (Dimensions: body-text phrase,      │
│  │                        proximity, cites-and-mentions, similar)│
│  ├── search_in_article   (BM25 search + dispersion heatmap)      │
│  ├── search_in_corpus    (ranked passages across many cached PDFs)│
│  ├── search_and_read     (combined search → full text)           │
│  ├── discover_related    (citation-graph related-work discovery) │
│  ├── find_pdf_urls       (list available URLs)                   │
│  ├── list_zotero_libraries (all libraries + item counts)         │
│  ├── zotero_save_items   (add search results to your library)    │
│  ├── export_citations    (DOIs → BibTeX / CSL-JSON)              │
│  └── refresh_zotero_index  (rebuild DOI + FTS5 cache + diagnostics)│
│  ├── semantic_search_zotero (vector search over Zotero index)     │
│  ├── semantic_index_status / semantic_index_rebuild               │
│  ├── zotero_import_status (auto-import queue + error diagnostics) │
│  └── source_health       (known-answer check of every pathway)   │
│                                                                  │
│  search_papers / search_zotero: hybrid BM25 (FTS5) + semantic    │
│  fusion; pooled HTTP clients + short-TTL cache; diagnostics=true  │
│  for per-source timings.                                         │
│                                                                  │
│  Content Retrieval Priority:                                     │
│  ┌──────────────────────────────────────────────────────────┐    │
│  │ TEXT CACHE (instant — .article.json in pdf_cache_dir)    │    │
│  │    Checked before all other sources.  Written on first   │    │
│  │    successful extraction.  Subject to LRU eviction.      │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 0. SQLITE / ZOTERO (local library — fastest path)        │    │
│  │    a) .zotero-ft-cache  (pre-extracted fulltext on disk) │    │
│  │    b) Local storage PDF  (~/Zotero/storage/<key>/)       │    │
│  │    c) Local WebDAV dir   (skip HTTP, read zip from disk) │    │
│  │    d) WebDAV over HTTP   (stream zip → extract to cache) │    │
│  │    e) Zotero Web/local API fallback                      │    │
│  │    • zotero_key with no attachment → promotes item url   │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 0.5 URL TIER  (doi-less items — theses, reports, etc.)   │    │
│  │    a) HeinOnline article URL → proxied HTTP → PDF        │    │
│  │    a') ProQuest docview URL → record → PDF or HTML text  │    │
│  │    b) .pdf extension → direct HTTP fetch                 │    │
│  │    c) HEAD probe for application/pdf content-type        │    │
│  │    d) Stealth browser → landing page extraction          │    │
│  │       Stable cache key: url:<sha256-16>                  │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 1. SSRN DOI REMAP  (if doi starts with 10.2139/ssrn.)    │    │
│  │    a) OpenAlex / S2 / Crossref → published DOI, OA URLs  │    │
│  │    b) Strict title search in OpenAlex / S2 / CORE        │    │
│  │    c) Primo (library catalogue): published version,      │    │
│  │       free repository copy, law-journal signal           │    │
│  │    d) Re-enter pipeline with published DOI if found      │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 2. DIRECT HTTP (Unpaywall / S2 / OpenAlex OA URLs)       │    │
│  │    Fast HTTP GET, no browser, handles arXiv/PMC          │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 3. CORE.ac.uk  (300M+ papers, 40M+ PDFs)                 │    │
│  │    DOI lookup → title search (punctuation stripped)      │    │
│  │    → output id → /outputs/{id}/download                  │    │
│  │    → else the record's source full-text URLs             │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 4. WEB SEARCH  (Serper / Brave)                          │    │
│  │    "Title" filetype:pdf + author — trusted domains only  │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 4b. PROQUEST  (aggregated journals, by DOI)              │    │
│  │    DOI("…") lookup → publisher PDF, plain HTTP through   │    │
│  │    the proxy; HTML-only full text waits until after 5    │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 5. DOI LANDING PAGE  (stealth browser)                   │    │
│  │    a) citation_pdf_url → direct → proxied → browser      │    │
│  │    b) Repository / free-copy links on the page           │    │
│  │    c) HTML article text via trafilatura (≥1500 words)    │    │
│  │    d) <a>-tag PDF link → direct → proxied → browser      │    │
│  │    e) GOST proxy on candidate URLs                       │    │
│  │    f) Proxied browser on candidate URLs (last resort)    │    │
│  │    Browser PDF = in-page fetch in a Scrapling session,   │    │
│  │    so Cloudflare-fronted publishers (T&F, OUP, Wiley,    │    │
│  │    ScienceDirect) work; a PDF is preferred to page text  │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 6. HEINONLINE  (law reviews; automatic for law papers)   │    │
│  │    Title search → article → PDF, plain HTTP through      │    │
│  │    the proxy (signed in by IP).  Requires GOST_PROXY_URL │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 7. SSRN COOKIES  (authenticated SSRN access)             │    │
│  │    Scrapling session + injected cookies from Firefox     │    │
│  │    Requires SSRN_COOKIES + SCRAPLING_MCP_URL             │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 8. FALLBACK SERVICE  (optional; DOI or ISBN)             │    │
│  │    Fallback Mapping DB lookup runs alongside the tiers   │    │
│  │    above; a file is downloaded only when they fail, or   │    │
│  │    first when they are very likely to (a whole book, or  │    │
│  │    a closed work with no institutional proxy).  MD5 and  │    │
│  │    identity verified.  See "Fallback service" below.     │    │
│  ├──────────────────────────────────────────────────────────┤    │
│  │ 9. LLM FALLBACK  (actionable failure message)            │    │
│  │    Hands the item to the user's Zotero Connector         │    │
│  │    (via the library proxy) or asks for an attachment     │    │
│  └──────────────────────────────────────────────────────────┘    │
│                                                                  │
│  Every PDF is identity-checked against the expected record       │
│  (title, authors, declared DOI) before it is cached or saved.    │
│                                                                  │
│  Background (non-blocking):                                      │
│  ├── ZOTERO AUTO-IMPORT  (AUTO_IMPORT_TO_ZOTERO=true)            │
│  │    Web-fetched PDFs → Crossref metadata → Zotero library      │
│  └── SOURCE HEALTH  (daily 05:00; source_health tool)            │
│       Known-answer probe per pathway; files feedback on failure  │
└──────────────────────────────────────────────────────────────────┘
```

## Reading documents at any URL (`fetch_document`)

Web scrapers (e.g. a Scrapling MCP server) return raw bytes for PDFs and Office
files. `fetch_document(url=...)` downloads the file (plain HTTP, then the
institutional proxy with `use_proxy=true`, then the Scrapling stealth browser
to get past bot challenges), converts it to Markdown, caches it under
`url:<sha256-16>` and returns it with the same navigation as `fetch_fulltext`:
`mode='auto'` (whole text when short, otherwise a section map), `sections`,
`section`, `preview`, `range`, and `search_in_article(ref=...)`.

- **PDF** — the server's PDF pipeline (pymupdf4llm Markdown, heading
  detection, OCR for scans); markitdown is the fallback.
- **Word, PowerPoint, Excel (.xlsx/.xls), EPUB, CSV** — Microsoft
  [markitdown](https://github.com/microsoft/markitdown). Slides and sheets
  become sections; long documents with no headings get keyword chunks.
- **HTML pages** — main-content text (trafilatura, markitdown fallback) plus a
  list of the document links on the page.

It is meant for any research, not only scholarly work, so it skips the DOI
identity checks and never auto-imports to Zotero. With
`save_to_zotero=true` it creates a Zotero `document` item with the URL (PDFs
attached, tagged `fetched-document`), skipping URLs already in the library.
Office conversion needs the `documents` extra (`uv sync --extra documents`;
included in the Docker image). `DOCUMENT_MAX_BYTES` caps downloads (default
150 MB).

## Policy documents and policy uptake (Overton)

With `OVERTON_API_KEY` set, the server uses [Overton](https://www.overton.io):
about 35 million policy documents from governments, parliaments, regulators,
central banks, intergovernmental bodies (OECD, WHO, World Bank, UN, EU) and
think tanks, with their reference lists mined for citations of research. The
scholarly sources don't cover this grey literature, and they don't record
citations from it, so Overton adds two things: policy documents themselves, and
the links between policy and research.

- **`search_policy`** — `query` searches the documents' full text (with
  `"phrases"`, `AND/OR/NOT` and `title:`) and shows each match with its page. It
  can filter by `country` (Overton's names: `UK`, `USA`, `EU`, `IGO`, …),
  `source_type` (`government`, `think tank`, `igo`, `other`), `source`,
  `region`, `language` and years. `cites_doi` lists every policy document
  citing a paper, with the sentence that cites it and the page.
  `policy_document_id` shows one document with the **scholarly works it cites**,
  marking those already in Zotero. `kind='articles'` searches the research that
  policy cites, ranked by policy citations.
- **`get_paper` / `get_citations`** end with a *policy uptake* line for DOIs:
  how many policy documents cite the work, from which countries, and a few
  examples. The lookup runs alongside the scholarly lookups and is dropped
  silently if Overton is slow or failing.
- **Policy-citation markers on result lists.** Each paper shown by
  `search_papers`, `get_citations` and `get_references` gets a line such as
  *Policy: cited by 45 policy document(s)*. All the DOIs on a page go through
  one batch: Overton's `generate_id_set.php` turns up to 50 DOIs into a set id,
  then one `articles.php?dois=set:…` call returns them all. That is two calls
  per 50 papers, about 4 s. Every DOI's answer is cached, including "not
  cited", so a later `get_paper` on any of those papers makes no call. If the
  batch takes more than 6 s the markers are left off; the lookup finishes in
  the background and fills the cache anyway. `policy_counts=false` turns this
  off in `search_papers`.
- **`search_papers(include_policy=true)`** adds a separate *POLICY DOCUMENTS*
  list after the papers. Policy documents are kept out of the paper ranking,
  since most have no DOI and they aren't the same kind of source.
- **`fetch_document(url, policy_document_id=...)`** reads the PDF (Overton
  doesn't serve full text). The Overton record supplies the real title, the
  issuing body and the date. It is applied only when the URL is on the same
  site as the document. With `save_to_zotero=true` the document is saved as a
  Zotero **report** with institution, date, place and `Overton: <id>` in Extra,
  instead of as a bare `document`. URLs from a recent `search_policy` are
  recognised without the id.

Overton allows one call a second per key and blocks keys that keep exceeding
that. All calls go through one lock that spaces them at least 1.1 s apart. A
429 response gets a single 5-second back-off. Answers are cached for six hours,
so `get_paper`, then `get_citations`, then `search_policy` on the same DOI
costs one call. The key is personal (in the Overton app, use Export →
"Generate API call") and is redacted from all output and logs. When no key is
set, `search_policy` is hidden from the tool list.

## Dimensions: full-text search, a second citation graph, field-normalised metrics

With `DIMENSIONS_API_KEY` set, the server uses the
[Dimensions](https://www.dimensions.ai) API (Digital Science). Dimensions
holds ~150M publications with references and, for about 70% of them, the full
text, including closed-access work. It searches that text even when the text
cannot be viewed. It was measured against the sources already used here
(OpenAlex, Semantic Scholar, Unpaywall) on legal and technical queries
before integration:

| What | Finding | Used for |
|---|---|---|
| Body-text search | Phrases, AND/OR/NOT, wildcards and proximity over full text; finds papers that *use* a term in the body (e.g. 225 for `"agonistic machine learning"`, from the paper that coined it). No other source here can do this. No snippet of the match is returned. | `search_publication_text` |
| Title/abstract search | Most of its top results are absent from OpenAlex's top 25 for the same query | an extra source in `search_papers` |
| Citations | Union with OpenAlex adds ~10–20% more citing works, mostly book chapters, monographs and preprints; can also filter citers by *their full text* | `get_citations` / `get_references` / `get_citation_tree` |
| Metrics | Field citation ratio (1 = field-and-year average), citations in the last two years, retraction flag | result lines, `get_paper`, ranking prior |
| Book context | `isbn` and `book_doi` of the volume a chapter is in | ISBNs on chapter hits; chapter → whole-book fetch |
| PDF links | `linkout` equals the Unpaywall location for every OA work sampled | not used (no gain) |

- **`search_publication_text`** — `query` in Dimensions' query language:
  `"exact phrase"`, `AND` (the default between words), `OR`, `NOT`, brackets,
  `regulat*`, `"words near each other"~10`. `search_in` picks the full text
  (stemmed or exact forms), titles and abstracts, or titles. `cites_doi`
  keeps only works citing that DOI ("who cites X *and* discusses Y in the
  body"). `similar_to` takes a passage instead of a query (concept-based
  similarity). `by_year=true` adds counts per year, which shows how a term's
  use has spread. Results are in Dimensions' text-relevance order and are not
  reranked. Preprint and published versions of one work are folded together.
  To see where a hit matches, fetch it and use `search_in_article`.
- **`search_papers`** adds Dimensions' title/abstract hits to the pool
  (`source='dimensions'` for those alone; `DIMENSIONS_IN_SEARCH=false` turns
  it off). Every candidate with a DOI gets Dimensions' metrics in one batch
  call (up to 400 DOIs) that runs alongside the reranker. Each result shows
  `Dimensions: FCR …`, and retracted works are tagged `[RETRACTED]`. Long
  keyword queries that match too little with all terms are retried with any
  term. `author:Name` filters on the returned authors.
- **Ranking prior.** After the reranker, each result's relevance score gets
  a bonus of `S × min(1, ln(1+FCR)/ln(101))`: FCR 1 earns 15% of S, FCR 10
  half, and FCR 100 or more all of it. Works under two years old have no FCR
  yet and are treated as field average. S is `DIMENSIONS_RANK_WEIGHT` (default
  0.15) times the spread between the best and the 10th-best relevance score.
  Rerankers spread their scores very differently: measured live, Cohere
  rerank-4-pro put the top ten within 0.03–0.06 of each other, so a fixed
  bonus would have acted as a citation boost. Scaled this way, a highly cited
  work moves past neighbours that are nearly as relevant, never past a clearly
  better one. Retracted works go below all others in their list.
- **Citation tools** query OpenAlex and Dimensions together and merge them.
  Rows are matched on DOI, or on title and year when a preprint meets its
  published version. Each row keeps the OpenAlex id, the higher citation count
  and the FCR. Rows found only in Dimensions are marked, and the header shows
  both totals. `get_citations(keywords_in='full_text')` filters citers by their
  full text (Dimensions only). If either source fails, the other still answers
  and a note says so.
- **`get_paper`** adds a `Dimensions:` line (citations, recent citations, FCR,
  retraction).

The API allows 30 requests a minute per IP. All calls go through one
sliding-window limiter (27 a minute), and the sign-in token is reused for 90
minutes and renewed on a 401. Queries and DOI lookups are cached for six
hours, including DOIs Dimensions does not have. A typical `search_papers` call
uses two requests and `get_citations` two. The key is redacted from errors and
logs. Without a key, `search_publication_text` is hidden and everything else
behaves as before.

## Books

### Finding books: `search_books` (Google Books, opt-in)

`search_papers` is built for articles and covers books only patchily.
`search_books` is a separate search over Google Books for monographs, edited
volumes, textbooks and older or public-domain works. It is kept apart on
purpose: Google ranks every edition, reprint and sales listing by its own
relevance, which does not mix with the de-duplicated article ranking, so
when a question needs both, the model runs both.

* Query with a topic plus fielded filters: `title`, `author`, `subject`,
  `publisher`, `isbn`, `start_year`/`end_year`, `language`, `free_only`,
  `order` (`relevance` | `newest`).
* Editions sharing an ISBN are merged into one hit.
* Each hit shows its ISBN, whether it is already in the Zotero library, and
  how to read it: `fetch_fulltext(zotero_key=...)` for a library copy,
  `fetch_fulltext(isbn=...)` otherwise, or for a public-domain volume without
  an ISBN, `fetch_fulltext(url=<Google's PDF link>)`.
* Enabled when `GOOGLE_BOOKS_API_KEY` is set. `GOOGLE_BOOKS_ENABLED=true`
  enables it without a key, at Google's much lower anonymous quota.

### ISBNs in other results

`search_papers` shows ISBNs for books, book chapters and proceedings papers
(from Primo, the Zotero ISBN field, and Crossref for OpenAlex and Semantic
Scholar hits, which carry none). `get_paper` and `get_book_chapters` show
them too, each with a `fetch_fulltext(isbn=...)` hint for the whole book or
volume.

### Reading a book by ISBN

`fetch_fulltext(isbn=...)` — or `ref="ISBN 978-..."`; ISBN-10 or ISBN-13,
hyphens allowed — reads a whole book, trying in order:

1. the Zotero copy, matched on the item's ISBN field;
2. if Crossref knows the book's DOI, the whole DOI pipeline, so open-access
   copies listed by OpenAlex and Unpaywall (OAPEN, DOAB, repositories,
   publishers) come first;
3. if Google Books lists the volume as public domain, Google's own PDF;
4. the [fallback service](#fallback-service), if configured.

The text is checked against the book's record (Crossref, else Google Books),
cached under `isbn:<ISBN-13>`, and navigated like any article
(`mode='sections'`, `search_in_article(doi='isbn:...')`).

### Chapters fall back to the whole book

When `fetch_fulltext(doi=...)` cannot read a book chapter or proceedings
paper on its own, it tries the book that contains it, by ISBN, through the
route above. That covers a library copy of the book, an open-access copy of
the whole book under the book's DOI, Google Books and the fallback service.
The ISBNs come from the chapter's Crossref record, or from Dimensions when
Crossref has none. The result is checked against the *book's* record and
cached under `isbn:`, never under the chapter DOI. It comes back flagged
`whole_volume`, with the chapter's title and printed pages and a pointer to
`search_in_article(doi='isbn:...')` to find it. If the book cannot be read
either, the failure message lists what was tried for each ISBN.

## Fallback service

An optional last resort for works with a DOI or an ISBN, used only when the
sources above fail. It is configured entirely through the environment and
the server makes no assumption about who runs it; it may be a service you
run yourself.

### Parts

* **Fallback Mapping DB** (`FALLBACK_DB_PATH`) — a read-only SQLite file
  mapping DOIs and ISBNs to file MD5 hashes, with each file's format, size,
  title, author, language and year. Tables: `files`, `identifiers`
  (`kind` = `doi` | `isbn`; ISBNs stored as ISBN-13, DOIs lower-cased) and
  `metadata`; MD5s are stored as 16 raw bytes. It is opened read-only and
  reopened automatically when the file is replaced.
* **Fallback URL 1, 2, 3** (`FALLBACK_URL_1` … `FALLBACK_URL_3`) — base URLs
  of a JSON download API at `FALLBACK_API_PATH`. A request
  `?md5=<32 hex>&key=<FALLBACK_API_KEY>` is answered with
  `{"download_url": "..."}` or `{"download_url": null, "error": "..."}`.
  URL 2 and URL 3 are used only when an earlier one cannot be reached or
  answers with a server error.

### When it is used

* While the other sources are tried, the Mapping DB is looked up and the
  first working Fallback URL found, in the background; nothing is
  downloaded yet. For a chapter or proceedings paper with no file of its
  own, the volume's ISBNs (from Crossref) are looked up too.
* A file is downloaded only when every other source has failed, or straight
  away when they are very likely to fail: no open copy is known and either
  the work is a whole book or no institutional proxy is configured. Set
  `FALLBACK_EARLY=false` to always wait for the other sources. Open-access
  copies always come first.

### Choosing and checking a copy

* Copies are ranked by title match with the requested record, then whether
  the listing flags problems, then format in `FALLBACK_FORMATS` order (by
  default EPUB, then PDF: the most machine-readable first). Other formats
  are listed but never downloaded automatically.
* At most `FALLBACK_MAX_DOWNLOADS` files are requested per call. A refusal
  about the key or the download allowance stops further requests.
* A downloaded file must hash to the MD5 it was requested under. Its text
  then passes the same identity check as every other source and must
  positively match the requested title.
* A whole volume returned for a chapter is cached under `isbn:<ISBN-13>`,
  checked against the volume's own title and DOI, and flagged
  `whole_volume`. EPUB text is flagged `no_page_numbers`.
* Files from this source are not auto-imported into Zotero unless
  `FALLBACK_AUTO_IMPORT=true`.
* The key is sent only to the Fallback URLs and is blanked from logs.

### Tools

* `fallback_lookup(identifier)` lists every file the Mapping DB holds for a
  DOI or ISBN, without downloading anything (shown only when a Mapping DB
  is configured).
* `fetch_fulltext(doi=... | isbn=..., fallback_file=<md5>)` reads a chosen
  copy instead of the automatic choice, e.g. another edition.
* `source_health` checks the Mapping DB and which Fallback URLs answer,
  without requesting a file.

### Routing through a proxy

`FALLBACK_PROXY_URL` (`http://`, `https://` or `socks5://`) routes every
request to the Fallback URLs, and to the download links they return,
through a proxy, such as the HTTP proxy of a VPN container like gluetun.
With Docker, put the MCP container on the VPN container's network and use
its container name:

```bash
# On the VPN container: enable its HTTP proxy with credentials
# (gluetun: HTTPPROXY=on, HTTPPROXY_USER, HTTPPROXY_PASSWORD; port 8888).
# Do not publish the port on the host.
docker network connect <vpn-container-network> academic_mcp
FALLBACK_PROXY_URL=http://<user>:<password>@gluetun:8888
```

The proxy only adds a listener on the VPN container's own network; anything
sharing its network namespace (`network_mode: container:gluetun`) still
leaves only through the tunnel. Changing the VPN container's environment
means recreating it, and then recreating the containers that share its
namespace so they join the new one.

## Research ledger and report (`show_research_report`)

Every research tool call is recorded in a **research ledger**: what each query
found (tool, sources, filters, rank), whether the paper was already in Zotero
or the cache, each acquisition stage tried with a reason code (`http_403`,
`paywall_detected`, `antibot_challenge`, `identity_mismatch`, …), Zotero saves,
retraction notices, and, for every result that carried text from a paper,
**what was sent to the model**: abstract, section list, sections, a range or
the full text, characters sent against the whole cleaned text, sections sent
and omitted, and whether the server cut it.

- Results end with `ledger: L-…`; the model passes `ledger_id` on later calls.
  Calls without one get a new ledger and are still tied to the caller, so
  `show_research_report(since="2h")` collects them.
- `show_research_report(ledger_ids=[…])` returns a 3–6 line summary. Clients
  that support MCP Apps (`io.modelcontextprotocol/ui`) also render an
  interactive report (`ui://academic/ledger`): status per paper, the stage
  history, "Sent to model", Zotero state, BibLaTeX and OSCOLA copy, DOI/RIS/
  BibLaTeX export, a one-at-a-time DOI opener and "I've added these to Zotero:
  retry". `annotate_ledger` lets the model mark the papers its answer relied on.
- The server knows what it **sent**, not what the model read: a client may save
  a long result to a file or cut it. Results above known client limits are
  flagged (`anthropic/maxResultSizeChars` on a tool raises the 50,000-character
  threshold).
- Background prewarming of library papers is recorded but never makes a paper
  "failed".

Citations from the report: BibLaTeX for an item in Zotero comes from Zotero's
own BibLaTeX export (Web API), with the Better BibTeX citation key substituted
when one is pinned on the item; Better BibTeX itself runs inside Zotero desktop
and is not reachable from a remote server. Other entries are labelled
approximate. OSCOLA footnotes (first-citation form) are rendered with
citeproc-py in note mode from Zotero's CSL-JSON (or Crossref).

| Variable | Default | Purpose |
|---|---|---|
| `LEDGER_DB_PATH` | `<cache>/ledger.sqlite3` | Ledger database (next to the feedback inbox) |
| `OSCOLA_CSL_PATH` | bundled `csl/oscola.csl` (OSCOLA 4th ed., CC BY-SA 3.0) | CSL file for OSCOLA notes, e.g. your own OSCOLA 5 style |

The view is built from `src/academic_mcp/ledger_view` (`npm ci && npm run build`,
done in the Docker image) into one self-contained HTML file; it makes no network
requests of its own (deny-all CSP) and gets everything through app-only tools.

## Key Design Decisions

**Zero-RAM PDF pipeline.** Every PDF fetcher (HTTP, WebDAV, Scrapling) streams directly to `PDF_CACHE_DIR` and returns a file `Path` — never a `bytes` object. PyMuPDF reads from disk via `fitz.open(filename=...)`. A 50 MB PDF uses ~64 KB of RAM (one chunk buffer) regardless of size.

**Three-way identifier support.** `fetch_fulltext` accepts `doi`, `zotero_key`, *or* `url`. When only a URL is supplied (typical for theses, reports, and working papers without a DOI), a stable cache key `url:<sha256-16>` is synthesised so the article cache still works across sessions. When a `zotero_key` has no local attachment, the item's `url` field is automatically promoted and routed through the URL tier.

**Native async SQLite.** All database access uses `aiosqlite` for non-blocking queries on the main event loop. No `asyncio.to_thread()` overhead on every DOI lookup or keyword search.

**LRU cache eviction.** The PDF cache directory self-regulates. Before each fetch, files are scanned and the oldest are evicted if the total exceeds `PDF_CACHE_MAX_BYTES` (default 2 GB). Both `.pdf` and `.article.json` files are evictable.

**Bounded reads everywhere.** Zotero's `.zotero-ft-cache` files (which can exceed 100 MB for OCR'd textbooks) are read only up to `MAX_CONTEXT_LENGTH` characters. PDF text extraction breaks early once the context limit is reached.

**Parallel API pagination.** When building the DOI index via the Zotero Web API, all pages are fetched concurrently (semaphore-limited to 5 in-flight requests) with retry and exponential backoff on 429 responses.

**Zip bomb protection.** All zip extraction loops (WebDAV local, WebDAV HTTP) enforce a 150 MB cap on extracted file size.

**HTML-first article extraction.** When a stealth browser fetch returns a publisher landing page, the server tries three extraction strategies before falling back to the PDF pipeline. First, it reads the `citation_pdf_url` meta tag — the publisher's own canonical PDF URL, the same one Google Scholar uses — and attempts a plain HTTP GET. This succeeds for OJS journals, SSRN, and JSTOR (with proxy) without launching trafilatura. If that fails, trafilatura extracts article text directly from the HTML body; this works for Wiley, Springer, OUP, and others where the full article is rendered in the page. If trafilatura returns fewer than 1,500 words (abstract-only or paywalled page), the server falls through to `<a>`-tag PDF link scanning. A DOI cross-check guards against publisher redirects that silently return a different article.

**Relevance-ranked results.** `search_papers` results are sorted by a composite score: Zotero membership → open-access availability → cross-source agreement → citation count (log-scaled) → recency. The LLM sees the most actionable papers first.

**Article text cache and section-based access.** After the first successful extraction for any DOI, the full text and section index are written to `<sha256>.article.json` in `PDF_CACHE_DIR`. Subsequent `fetch_fulltext` calls for the same DOI are instant local reads. The `mode` parameter controls what is returned from the cache:

| mode | what it returns |
|---|---|
| `sections` | headings with TF-IDF keywords and character offsets; large gaps auto-filled with keyword-labelled chunks — **call this first** |
| `section` | text of a single section by name (fuzzy-matched) |
| `preview` | abstract + first ~200 words of every other section |
| `range` | raw character slice using `range_start` / `range_end` offsets |
| `full` (default) | entire article text (can be 50,000+ characters — avoid for targeted questions) |

**Recommended workflow:** `fetch_fulltext(doi, mode="sections")` → inspect keyword-enriched headings → `fetch_fulltext(doi, mode="section", section="...")` or `search_in_article(doi, terms=[...])` → `fetch_fulltext(doi, mode="range", ...)` for specific passages. If `mode="sections"` returns ≤ 2 sections or uninformative keywords, try `fetch_fulltext(doi, source="html")` to bypass the PDF cache and fetch a fresh copy of the publisher's article page via the stealth browser — this often yields better section structure from the publisher's `<h2>`/`<h3>` tags. The HTML result updates the cache only if it produces >1,500 words and ≥ 3 parsed sections.

**Source-appropriate section detection.** Section boundaries are derived from the native structural signal of each extraction source rather than post-hoc text pattern matching. The default PDF backend is now **pymupdf4llm**, which produces Markdown output with native table, multi-column, and bold/italic support. Section headings are detected by a custom `hdr_info` callback that reuses the same font-analysis logic described below, so pymupdf4llm benefits from all the heading-detection tuning without relying on its built-in size-only heuristic. For PDF sources, four strategies are tried in order:

- **PDF bookmark / outline tree** (`section_detection: pdf_toc`) — LaTeX documents compiled with `hyperref` (ACM `acmart`, NeurIPS, ICML, ACL, IEEE, Springer LNCS, and virtually all modern templates) automatically embed a PDF bookmark tree mapping `\section`, `\subsection`, `\subsubsection` to a structured outline. PyMuPDF exposes this via `doc.get_toc()`, giving properly spaced titles, correct hierarchy, and page numbers with no font-analysis heuristics. The server uses this when the outline has ≥ 3 entries and ≥ 60% of them can be located in the extracted text. Word-to-document-position matching uses three passes: exact, case-insensitive, and whitespace-collapsed (handles LaTeX PDFs where text extraction produces `"EvaluatingZeroRating..."` but the bookmark title is `"Evaluating Zero Rating..."`). This is also used for Word-origin PDFs with heading-style bookmarks. Confidence: highest.

- **HTML sources** (`section_detection: html_headings`) — `<h2>` / `<h3>` tags are authoritative. Unique markers (`§§SEC:id:level:title§§`) are injected into the HTML before trafilatura runs, then parsed out of the output to give exact character positions without any string matching. Confidence: high.

- **PDF font analysis** (`section_detection: pdf_font_analysis`) — PyMuPDF's `get_text("dict")` returns per-span font metadata. Spans smaller than the dominant body-text size by more than 1 pt are discarded before building the text output — this eliminates footnotes, endnotes, page numbers, and running journal-title headers in one pass. **Bbox-aware span joining** inserts spaces between spans when the horizontal bbox gap exceeds 0.15 em of the font size, fixing the run-together word problem in LaTeX PDFs where words are positioned by x-coordinate rather than literal space characters. A **heading-line pre-scan** (`_precompute_heading_lines`) runs before extraction, recording which lines on every page are composed entirely of bold or large spans with no regular-weight text — this is the key filter that prevents inline bold within paragraphs (which shares a line with regular text) from being misidentified as headings. The heading detector uses four signals on the remaining spans:
  1. **Size-based** — span ≥ 1.5 pt larger than body size. A digit guard runs first to catch page numbers displayed at larger font sizes before they reach the size-based check.
  2. **Bold at body size** — bold flag set, span < 100 chars. Includes a `bold_at_or_near_body` tolerance (±1.5 pt) to catch journals that format headings in a slightly smaller bold font than body text (e.g. 10.5 pt bold headings in an 11.5 pt body). A `[` prefix guard filters out bold citation markers like `[1]`.
  3. **Italic at body size** — >70% of the line's body-size character content is italic, line < 100 chars, ≤ 12 words, does not end with a period (catches italic headings common in humanities journals). A case-citation guard filters out italic legal citations containing `v.` / `vs.` patterns (e.g. "Leander v Sweden").
  4. **Multi-word ALL CAPS** — lines where the text contains a space and is entirely upper-case, catching section headings common in law and humanities journals.

  For **LaTeX PDFs** (detected via `producer`/`creator` metadata — pdfTeX, XeTeX, LuaTeX, MiKTeX, dvips, etc.), font *names* are used for level assignment rather than size clustering: Biolinum Bold → level 2 (ACM `\section`), Libertine Bold → level 3 (ACM `\subsection`), CMBX/LMBX design size ≥ 12 → level 2 else level 3, CMSS/LMSS bold → level 2, Times-based by size differential. For non-LaTeX PDFs, headings are clustered by `(font_size, is_bold, is_italic)` and the largest/boldest group is level 2. Font baseline from first 30 pages. Confidence: reliable.

- **Zotero ft-cache / text fallback** (`section_detection: text_heuristic`) — No structural metadata is available. Conservative multi-pass heuristics:
  1. **Well-known names** — `Conclusion`, `References`, `Appendix`, etc. on isolated lines.
  2. **Roman numeral sections** — `I Introduction`, `III Gender equality and AI` (common in law reviews).
  3. **Numbered sections** — `1. Introduction`, `4.1. TDM and copyright`.
  4. **ALL CAPS isolated lines** — ≤ 80 chars, ≤ 12 words, surrounded by blank or long-paragraph lines.
  5. **Common section names** — preceded by a blank or paragraph line.

  Filters: **population filter** discards undotted numbered groups whose max integer exceeds 30 when dotted candidates also exist; **OCR filter** (see below) additionally discards dotted groups when the max exceeds 15 and structural headings (ALL CAPS, well-known names) are also present; **individual length filter** discards numbered lines whose body exceeds 60 chars; **running-header deduplication** normalises and discards headings appearing 3+ times (2+ for ALL CAPS); **body-text deduplication** discards numbered candidates with identical body text across 3+ entries. Confidence: approximate.

- **Keyword skeleton** (`section_detection: keyword_skeleton`) — When all structural detection fails, the article is split into 20 equal chunks and TF-IDF identifies the 5 most distinctive tokens per chunk. The `sections` mode output becomes a navigational chunk map — letting the LLM request specific ranges via `mode="range"` or `search_in_article` without reading the full text.

**OCR / scanned PDF handling.** PDFs from scanning pipelines (ABBYY FineReader, Tesseract, OmniPage, Adobe Scan, etc.) are detected automatically via producer/creator metadata and font-uniformity analysis (>95% of characters at a single size). When detected, font analysis is skipped entirely (it would produce garbage on uniform-size OCR output) and the text heuristic path is used directly with the OCR-specific footnote filter. Common Unicode ligature characters (ﬁ → fi, ﬂ → fl, etc.) are normalised before detection. The `is_ocr` flag is stored in the cached article's metadata.

**Post-hoc size filtering.** After any detection method runs, sections containing fewer than 50 words are merged into their neighbours (`consolidate_tiny_sections`). This handles footnotes that survive the text heuristic filters by appearing in isolated short blocks. If more than 60% of detected sections remain under 50 words after consolidation (`_majority_tiny`), the entire detection result is discarded and the server falls back to the next method in the cascade — keyword skeleton for the final fallback. This prevents the Brownsword problem (14 footnotes detected as sections, zero real sections found) from producing misleading navigation.

**Batch sections bibliographic metadata.** `batch_sections` displays a one-line citation (`Author et al. (year) — Title. Venue`) above each paper's section listing, drawn from the cached bibliographic metadata. This avoids the need to cross-reference DOIs with search results when surveying multiple papers.

The `sections` mode output includes a `Section detection:` line that tells you which method was used and its reliability. Cached `text_heuristic` entries are automatically re-processed on access so improvements to the heuristic take effect without manual cache clearing.

**pymupdf4llm as default PDF backend.** `pymupdf4llm` is now a main dependency (not optional) and `USE_PYMUPDF4LLM` defaults to `true`. It produces Markdown output with native handling of tables, multi-column layouts, and bold/italic formatting. Section headings are detected by a custom `hdr_info` callback that feeds each span through the same heading-detection logic as the font-analysis pipeline — size-based, bold-at-or-near-body, italic, and multi-word ALL CAPS signals — so pymupdf4llm benefits from all heading-detector tuning without relying on its built-in size-only heuristic. On failure or if the package is not installed, extraction falls back transparently to the existing `extract_text_with_sections` pipeline.

**Lazy cache upgrade.** When `USE_PYMUPDF4LLM` is enabled (the default), cached articles whose `section_detection` is `pdf_font_analysis` or `pdf_toc` are automatically re-extracted with pymupdf4llm the next time they are accessed — provided the original PDF is still on disk in the cache. The upgraded result replaces the old cache entry, so improved section detection takes effect without manual cache clearing.

**Keyword-enriched sections output.** Every `mode="sections"` response includes TF-IDF keywords computed per section — words that are frequent in that section but rare across the article as a whole. Keywords appear on the line below each heading, prefixed with `→`. When section detection is sparse (only 2–3 headings found, leaving large uncovered gaps), the gaps are automatically split into ~3,500-character keyword-labelled chunks interleaved with the structural headings. Keywords for gap chunks are computed locally within each gap so they reflect the concepts actually discussed there. The detection note gains `+ keyword infill` when infill was added. All offsets (structural sections and infill chunks alike) work with `mode="range"`.

**BM25 keyword search within articles.** `search_in_article` builds a BM25 index over overlapping 300-word windows of the cached text. Exact-match snippets are returned with `±context_chars` of surrounding context, match highlighting, character offsets, and section attribution. A lexical dispersion header shows where each term concentrates across 10 equal document segments — the LLM can see at a glance whether a concept appears throughout or only in one section. When no exact matches are found, BM25-ranked windows for semantic proximity are returned instead. This is often the most efficient way to answer a specific question about a paper — more targeted than reading a full section, and it works even when section detection is poor.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (install with `curl -LsSf https://astral.sh/uv/install.sh | sh`).

```bash
cd academic-mcp
uv sync
```

That creates a `.venv`, resolves all dependencies, and installs the package. Takes a few seconds.

For optional stealth browser support:
```bash
uv sync --extra stealth
```

For optional semantic indexing support:
```bash
uv sync --extra semantic
```

Scite support uses existing core dependencies; no extra install is required.

### Background MCP Tasks

Academic advertises the Tasks extension over stdio and Streamable HTTP using MCP `2026-07-28`. A supporting client can start a slow full-text or document fetch, continue searching or following citations, and receive the result when retrieval finishes. Quick calls return inline. Clients using the legacy handshake keep their existing tool responses and status commands.

For `browser_acquisition(action="request")`, the task follows the existing desktop browser queue until it can return the acquisition status and result. If the browser needs a login or review, the task shows that in its progress. Complete the action and resume on the acquisition desktop. Once the result reports `content_ready`, use `fetch_fulltext` to read it.

Keep `PDF_CACHE_DIR/mcp_tasks.sqlite` on persistent storage. Completed results survive reconnections and restarts. On restart, Academic marks tasks whose worker stopped as failed. For Streamable HTTP, keep a single host or route task requests to the owning instance using the `Mcp-Name` header.

## Configuration

Copy `.env.example` to `.env` and configure:

```bash
cp .env.example .env
```

### Core settings

| Variable | Default | Description |
|---|---|---|
| `UNPAYWALL_EMAIL` | *(required)* | Email for Unpaywall API (no key needed) |
| `SEMANTIC_SCHOLAR_API_KEY` | *(empty)* | Optional; gives higher rate limits |
| `OPENALEX_API_KEY` | *(empty)* | Optional; premium rate limits via `Authorization: Bearer` |
| `GOST_PROXY_URL` | *(empty)* | SOCKS5/HTTP proxy for institutional access |
| `USE_STEALTH_BROWSER` | `true` | Enable Scrapling-based fetching |
| `SCRAPLING_MCP_URL` | *(empty)* | Remote Scrapling Streamable HTTP endpoint (`/mcp`) |
| `SCRAPLING_MCP_AUTH_TOKEN` | *(empty)* | Shared bearer credential for the internal Scrapling connection. Every Scrapling connection is opened by `scrapling_client.py`, which sends it; a test fails if any module opens its own. |
| `PDF_CACHE_DIR` | `~/.cache/academic-mcp/pdfs` | Where to cache downloaded PDFs |
| `PDF_CACHE_MAX_BYTES` | `2147483648` (2 GB) | Max cache size before LRU eviction kicks in |
| `MAX_CONTEXT_LENGTH` | `100000` | Max characters returned to the LLM |
| `USE_PYMUPDF4LLM` | `true` | Use pymupdf4llm for Markdown PDF extraction (tables, multi-column, bold/italic). Falls back to the legacy pipeline on failure. |

### SSE server settings (network deployment)

These are only relevant when running `--transport sse`. Ignored in stdio mode.

| Variable | Default | Description |
|---|---|---|
| `MCP_HOST` | `0.0.0.0` | Bind address for the SSE server. Set to `127.0.0.1` to restrict to localhost. |
| `MCP_PORT` | *(CLI `--port`)* | Port override. Takes priority over the `--port` argument. Docker image defaults to `8765`. |
| `MCP_API_KEY` | *(empty)* | When set, every request must carry `Authorization: Bearer <key>`. Leave empty for Tailscale-only deployments. Use `openssl rand -hex 32` to generate. |

### OA aggregator and web search fallback

| Variable | Default | Description |
|---|---|---|
| `CORE_API_KEY` | *(empty)* | CORE.ac.uk API key — free, register at [core.ac.uk/services/api](https://core.ac.uk/services/api). Rate: 5 req/10s (free tier). 300M+ records, 40M+ full-text PDFs. |
| `HEINONLINE_ENABLED` | `true` | Use HeinOnline (via `GOST_PROXY_URL`) for law searches and law-review PDFs. |
| `PROQUEST_ENABLED` | `true` | Use ProQuest (via `GOST_PROXY_URL`, signed in by the proxy's IP) for thesis search, Policy File in `search_policy`, ProQuest URLs and a full-text tier for DOIs. |
| `OVERTON_API_KEY` | *(empty)* | Personal [Overton](https://www.overton.io) API key. Enables `search_policy`, policy-uptake lines in `get_paper`/`get_citations`, and `include_policy` in `search_papers`. 1 call/second. |
| `SERPER_API_KEY` | *(empty)* | [Serper.dev](https://serper.dev) key — Google results. 2,500 free queries, then ~$1/1K. |
| `BRAVE_SEARCH_API_KEY` | *(empty)* | Brave Search API key — own index. $5/mo free credits (~1K queries). |

### Google Books (optional)

| Variable | Default | Description |
|---|---|---|
| `GOOGLE_BOOKS_API_KEY` | *(empty)* | Google Books API key (Google Cloud console → enable "Books API"). Enables `search_books` and ISBN metadata lookups. |
| `GOOGLE_BOOKS_ENABLED` | `true` if a key is set | Set `true` to use the API without a key (low anonymous quota), `false` to switch it off. |

### Dimensions (optional)

| Variable | Default | Description |
|---|---|---|
| `DIMENSIONS_API_KEY` | *(empty)* | Dimensions API key. Enables `search_publication_text`, Dimensions hits and metrics in `search_papers`, merged citations, and ISBNs for chapters. |
| `DIMENSIONS_IN_SEARCH` | `true` | Add Dimensions' title/abstract hits to `search_papers` (`source='dimensions'` works either way). |
| `DIMENSIONS_RANK_WEIGHT` | `0.15` | Largest relevance bonus for a high field citation ratio, as a fraction of the spread between the best and 10th-best reranker scores; `0` turns the prior off (retracted works still sink). |

### Fallback service (optional)

| Variable | Default | Description |
|---|---|---|
| `FALLBACK_DB_PATH` | *(empty)* | Path (inside the container) to the Fallback Mapping DB (SQLite, read-only). |
| `FALLBACK_URL_1` / `_2` / `_3` | *(empty)* | Fallback URL base URLs, tried in order when one is offline. |
| `FALLBACK_API_PATH` | `/dyn/api/fast_download.json` | API path appended to each Fallback URL. |
| `FALLBACK_API_KEY` | *(empty)* | Key sent to the Fallback URLs. |
| `FALLBACK_PROXY_URL` | *(empty)* | Proxy for every Fallback URL request and download (`http://`, `https://` or `socks5://`). |
| `FALLBACK_FORMATS` | `epub,pdf` | Formats downloaded automatically, preferred first. |
| `FALLBACK_EARLY` | `true` | Try the fallback before the browser tiers when those are very likely to fail. |
| `FALLBACK_MAX_DOWNLOADS` | `2` | Files requested per fetch at most. |
| `FALLBACK_MAX_BYTES` | `419430400` | Largest file accepted. |
| `FALLBACK_AUTO_IMPORT` | `false` | Allow Zotero auto-import of files from this source. |

### SSRN authenticated access

| Variable | Default | Description |
|---|---|---|
| `SSRN_COOKIES` | *(empty)* | JSON cookie array for authenticated SSRN access (see below). |

### Semantic search

#### Default-on parallel blending

`search_papers` and `search_and_read` run semantic Zotero search **in parallel**
with the lexical sources (Zotero lexical, Semantic Scholar, OpenAlex, Primo).
The semantic fetcher uses ChromaDB ANN over the local index, then a
cross-encoder reranker over a pool of `CROSS_RERANKER_FETCH=50` candidates.
Results merge into the unified pipeline by DOI / Zotero key, so an item that
surfaces in both lexical and semantic sources shows `Sources: zotero,
semantic_zotero` rather than appearing twice.

Knobs:

- `SEMANTIC_DEFAULT_ON=true` (default) — set to `false` to disable globally.
- Per-call: pass `semantic=false` to skip on a single call, or set
  `source="semantic_zotero"` to query *only* the index.
- `CROSS_RERANKER_FETCH` — candidate pool size before reranking.

##### Reranker provider chain

The reranker has a **primary → fallback** chain. The same setting governs
both rerankers in the codebase: the cross-source `search_papers` reranker
and the `semantic_search_zotero` cross-encoder reranker.

| Provider     | What it does                                                     | Cost / footprint | Used by |
|--------------|------------------------------------------------------------------|------------------|---------|
| `openrouter` | POST `/v1/rerank` to OpenRouter (default `cohere/rerank-v3.5`).  | ~$2/1k searches; ~150 ms latency; needs `OPENROUTER_API_KEY`. | both |
| `fastembed`  | Local ONNX bi-encoder (default `sentence-transformers/all-MiniLM-L6-v2`). Bundled in the default Docker image. | Free; ~50 ms on CPU; ~150 MB total footprint. | `search_papers` only |
| `local`      | sentence-transformers CrossEncoder (default `BAAI/bge-reranker-v2-m3`). Requires the optional `local-models` extra (`uv sync --extra local-models`); the default Docker image does not include it. | Free; ~2 GB RAM resident; ~0.5–2 s on CPU. | both |
| `none`       | No reranking — return top_k by bi-encoder score.                 | Free; instant; some quality loss. | both |

`fastembed` is intentionally skipped by the `semantic_search_zotero`
cross-encoder path: the candidates there were already ranked by the
ChromaDB bi-encoder, so re-running another bi-encoder over them would
not improve quality. If you set `RERANKER_PRIMARY=fastembed`, the Zotero
semantic path will fall through to `RERANKER_FALLBACK` for that route only
— so a sensible combination is `fastembed` primary + `openrouter` fallback,
which keeps API searches free/local while still cross-encoder-reranking
your Zotero semantic results in the cloud.

Defaults: `RERANKER_PRIMARY=openrouter`, `RERANKER_FALLBACK=none`.

Useful combinations:

```
# Default — hosted reranker for both pipelines. If OpenRouter fails (no
# key, network error), no rerank.
RERANKER_PRIMARY=openrouter
RERANKER_FALLBACK=none

# Free/offline-friendly: fastembed handles search_papers locally,
# openrouter handles the cross-encoder Zotero rerank.
RERANKER_PRIMARY=fastembed
RERANKER_FALLBACK=openrouter

# Fully offline (heavy). Uses sentence-transformers CrossEncoder — needs
# `uv sync --extra local-models` and ~2 GB RAM.
RERANKER_PRIMARY=local
RERANKER_FALLBACK=none

# No API key, no heavy deps. fastembed reranks API searches; Zotero
# semantic search returns bi-encoder order unchanged.
RERANKER_PRIMARY=fastembed
RERANKER_FALLBACK=none

# Disable reranking entirely.
RERANKER_PRIMARY=none
RERANKER_FALLBACK=none
```

**Switching to fastembed without a rebuild:** the default Docker image
already includes `fastembed`. Set `RERANKER_PRIMARY=fastembed` (or
`RERANKER_FALLBACK=fastembed`) in your container env and recreate the
container — the model downloads to `$HF_HOME` on first use (~80 MB) and
persists across recreations.

OpenRouter knobs:
- `OPENROUTER_API_KEY` — required for the `openrouter` provider.
- `OPENROUTER_RERANK_MODEL` — default `cohere/rerank-v3.5`. Used by the
  cross-encoder Zotero reranker.
- `OPENROUTER_API_RERANK_MODEL` — defaults to whatever
  `OPENROUTER_RERANK_MODEL` is set to. Override this to use a *different*
  (typically cheaper) model for the high-volume `search_papers` reranker
  while keeping the higher-quality default for Zotero semantic results.
- `OPENROUTER_BASE_URL` — default `https://openrouter.ai/api/v1`.

Over-fetch knobs (apply only to `search_papers`):
- `RERANKER_OVERFETCH` — default 4. When a reranker is configured, each
  source is asked for `limit × this` candidates so the reranker has a wider
  pool to score. Set to 1 to disable over-fetch.
- `RERANKER_OVERFETCH_CAP` — default 50. Hard cap per source so we don't
  hammer Semantic Scholar/OpenAlex on a `limit=20` call.

Local knob:
- `CROSS_RERANKER_MODEL` — default `BAAI/bge-reranker-v2-m3`.

Tip: on a memory-constrained self-hosted deployment, prefer
`RERANKER_PRIMARY=openrouter`/`RERANKER_FALLBACK=none`. The local model is
never loaded, saving ~2 GB RAM and avoiding the model download. The default
Docker image does **not** install `sentence-transformers`/`torch` at all
(saves ~4 GB image weight) — to use `local`, install the optional extra:
`uv sync --extra local-models`.

If the index is empty, the semantic fetcher returns nothing cleanly and
appends a one-time hint to the response telling you to run
`semantic_index_rebuild`. The hint resets after a rebuild.

#### Prerequisite: raise Zotero’s fulltext indexing limits

Zotero’s default PDF indexing caps at **100 pages / 500,000 characters** per
attachment. For a paper-heavy library this is fine, but books and long reports
get truncated — the embedder only sees what Zotero actually cached.

Before the first rebuild, do this once in Zotero desktop:

1. Open **Settings → Search** (older versions: **Preferences → Search**).
2. Under “PDF Indexing”, set:
   - **Maximum characters to index per file** → `2000000`
   - **Maximum pages to index per file** → `500`
3. Click **Rebuild index** in the same pane.
   On a 13k-item library expect **3–8 hours**; run it overnight.
4. Wait for the `X / Y indexed` counter in the Search pane to stabilise.

If you skip this, the semantic index is correct but incomplete: long
documents are represented only by their first ~100 pages.

---

#### Monitoring rebuild progress

The semantic index persists progress to `~/.cache/academic-mcp/chroma/status.json`
after every batch of embeddings (64 chunks by default, tunable via
`SEMANTIC_UPSERT_BATCH`).  While a rebuild is running you can watch it:

    watch -n 5 'cat ~/.cache/academic-mcp/chroma/status.json | jq ".upserted, .pending, .count"'

Crashes are cheap — a re-run with plain `semantic_index_rebuild()` (no
`force=True`) skips items whose `dateModified` hasn't changed, so the
build resumes from where it stopped.

---

### Semantic index provider

The semantic index uses pluggable embedding backends. Vectors are **always stored locally** in a Chroma database; cloud providers only compute the embedding for the text being indexed or the query string. ANN search runs on your machine regardless of provider.

| Variable | Default | Description |
|---|---|---|
| `SEMANTIC_PROVIDER` | `local` | Embedding backend: `local`, `openai`, or `gemini` |
| `SEMANTIC_MODEL` | *(provider default)* | Any model name the provider accepts (see table below). Used for **both** bulk indexing and queries — vectors must be in one space. |
| `OPENAI_API_KEY` | *(empty)* | Required when `SEMANTIC_PROVIDER=openai` |
| `OPENAI_BASE_URL` | *(empty)* | OpenAI-compatible endpoint for **interactive** calls (queries, single-item embeds). Empty = real OpenAI. Set to `http://llama_embed:8080/v1` (or similar) to use a self-hosted llama-server / vLLM / LM Studio. |
| `BULK_OPENAI_BASE_URL` | *(empty, falls back to `OPENAI_BASE_URL`)* | Optional override for the **bulk** endpoint used by `semantic_index_rebuild` / `sync()`. Lets you run a one-time backfill against a fast cloud provider while keeping queries on a local llama-server. |
| `BULK_OPENAI_API_KEY` | *(empty, falls back to `OPENAI_API_KEY`)* | API key paired with `BULK_OPENAI_BASE_URL`. Falls back to `OPENAI_API_KEY` if both endpoints share a key. |
| `BULK_OPENAI_EMBED_BATCH` / `BULK_OPENAI_EMBED_CONCURRENCY` / `BULK_OPENAI_EMBED_TIMEOUT` | *(fall back to `OPENAI_*` equivalents)* | Per-mode tuning for the bulk endpoint. Cloud providers usually want larger batches and higher concurrency than self-hosted servers. |
| `GEMINI_API_KEY` | *(empty)* | Required when `SEMANTIC_PROVIDER=gemini` |

**Recommended models** (from best trade-off to most powerful):

| Model | Provider | Dims | Quality | Privacy | Notes |
|---|---|---|---|---|---|
| `all-MiniLM-L6-v2` | `local` | 384 | Good | Fully local | **Default** — fast, ~90 MB RAM, CLS pooling |
| `BAAI/bge-small-en-v1.5` | `local` | 384 | Better | Fully local | Near-free quality bump; CLS pooling |
| `BAAI/bge-large-en-v1.5` | `local` | 1024 | Very strong | Fully local | ~1.3 GB RAM; CLS pooling; 512 ctx |
| `BAAI/bge-m3` | `local` / `openai` | 1024 | Very strong, multilingual | Fully local OR cloud | 8K ctx; 100+ languages; CLS pooling; **best all-round pick** |
| `nomic-ai/nomic-embed-text-v1.5` | `local` | 768 | Strong, 8K ctx | Fully local | Mean pooling + task prefixes |
| `Alibaba-NLP/gte-large-en-v1.5` | `openai` (cloud) | 1024 | Top English MTEB | Cloud only (llama.cpp support newer) | 8K ctx; mean pooling; needs L2 norm (handled automatically) |
| `thenlper/gte-large` | `openai` (cloud) | 1024 | Strong English | Cloud only | 512 ctx; mean pooling; available on OpenRouter |
| `text-embedding-3-small` | `openai` | 1536 | Strong | Text leaves machine | ~$0.01 abstract-only for 13k items |
| `text-embedding-3-large` | `openai` | 3072 | Best class | Text leaves machine | ~$0.07 abstract-only — overkill |
| `gemini-embedding-001` | `gemini` | variable | Comparable to OpenAI | Text leaves machine | — |

> **Pooling matters when self-hosting via llama-server.** The mode is set with `--pooling`. Wrong pooling = silently broken vectors (no error, just bad search results). Use `cls` for the bge family, `mean` for gte and nomic, `last` for Qwen3-Embedding.

You can pass any model string these providers accept — the table above is recommendations, not a fixed list.

**Cloud-embed + local-query pattern.** With `openai` or `gemini` providers, each paper's text is sent to the API once during `semantic_index_rebuild`. The returned vectors are stored in the local Chroma index. After that, queries never send your full library to the cloud — only the query string is embedded (one HTTPS call, ~150 ms) and ANN search runs locally. This gives hosted-quality results at query time with a one-off per-paper cost (cents for a 13k library).

**Provider switching.** Vectors from different models cannot be compared. If you change `SEMANTIC_PROVIDER` or `SEMANTIC_MODEL`, run `semantic_index_rebuild` to wipe and rebuild the collection with the new embedder. The server detects provider mismatches and refuses to run cross-provider queries with an actionable error.

**Practical recommendation:** Start with the default `local` / `all-MiniLM-L6-v2`. Swap to `BAAI/bge-small-en-v1.5` when the provider switch lands — it's a near-free quality bump. Consider `nomic-ai/nomic-embed-text-v1.5` if you enable fulltext mode, since its 8K context actually exploits the `.zotero-ft-cache` you have.

```bash
# Use a better local model
SEMANTIC_PROVIDER=local
SEMANTIC_MODEL=BAAI/bge-small-en-v1.5

# Use OpenAI (text leaves machine at index/query time)
SEMANTIC_PROVIDER=openai
SEMANTIC_MODEL=text-embedding-3-small
OPENAI_API_KEY=sk-...

# Use Gemini
SEMANTIC_PROVIDER=gemini
SEMANTIC_MODEL=gemini-embedding-001
GEMINI_API_KEY=...
```

After changing provider or model, rebuild the index:
```bash
# Via MCP tool call
semantic_index_rebuild(provider="openai", model="text-embedding-3-small")

# Or let it pick from env vars
semantic_index_rebuild()
```

#### Cloud bulk + local interactive (split endpoints)

The OpenAI provider supports two distinct endpoints in the same process:
**bulk** (`semantic_index_rebuild` / `sync()`) and **interactive** (`semantic_search_zotero`, single-item embeds). Both **must use the same `SEMANTIC_MODEL`** so the vectors are comparable; only the transport differs.

The intended workflow:

1. **Backfill via cloud.** Set `BULK_OPENAI_BASE_URL` / `BULK_OPENAI_API_KEY` to a fast OpenAI-compatible cloud provider (DeepInfra, Together, Fireworks, OpenAI, etc.). Trigger `semantic_index_rebuild` once. ~30 min for a 13k-item library at a few dollars total cost.
2. **Serve queries from local.** Keep `OPENAI_BASE_URL` pointing at your local llama-server (or vLLM / LM Studio) running the same model GGUF. Search latency stays low and your queries never leave the machine.
3. **No swap dance.** Leave the `BULK_*` vars set; they're only consulted by the sync path. Removing them later cleanly reverts to single-endpoint behaviour.

**Recommended pairing for a one-time bulk backfill: `BAAI/bge-m3` everywhere.** It's multilingual, 8K context, CLS pooling, 1024 dim, available on OpenRouter / DeepInfra / Together AI for cloud bulk and runs cleanly in llama.cpp for local interactive. No special normalisation, no prefix gymnastics, same dim across both endpoints.

#### Worked example — OpenRouter for bulk + local llama-server for queries

OpenRouter exposes embeddings via an OpenAI-compatible endpoint at `https://openrouter.ai/api/v1`, billed through the same account as their LLM models. Under the hood OpenRouter routes to DeepInfra for `baai/bge-m3` and `thenlper/gte-large`.

```bash
SEMANTIC_PROVIDER=openai
SEMANTIC_MODEL=baai/bge-m3                    # OpenRouter uses lowercase; matches OpenAI naming convention

# Interactive: local llama-server (queries, single-item adds)
OPENAI_BASE_URL=http://llama_embed:8080/v1
OPENAI_API_KEY=sk-noop                        # llama-server accepts any key
OPENAI_EMBED_BATCH=16
OPENAI_EMBED_CONCURRENCY=4

# Bulk: OpenRouter
BULK_OPENAI_BASE_URL=https://openrouter.ai/api/v1
BULK_OPENAI_API_KEY=<openrouter key>
BULK_OPENAI_EMBED_BATCH=96
BULK_OPENAI_EMBED_CONCURRENCY=4
```

Local llama-server for the same model:

```bash
llama-server \
  -m /models/bge-m3-f16.gguf \
  --embedding --pooling cls \
  -c 8192 -b 2048 -ub 2048 \
  -ngl 99 -np 4 \
  --host 0.0.0.0 --port 8080
```

#### Worked example — DeepInfra direct (no OpenRouter middleman)

DeepInfra hosts a wider model catalogue than OpenRouter (including `Alibaba-NLP/gte-large-en-v1.5`, the v1.5 GTE which OpenRouter currently doesn't offer). Rates are similar.

```bash
SEMANTIC_PROVIDER=openai
SEMANTIC_MODEL=BAAI/bge-large-en-v1.5

OPENAI_BASE_URL=http://llama_embed:8080/v1
OPENAI_API_KEY=sk-noop

BULK_OPENAI_BASE_URL=https://api.deepinfra.com/v1/openai
BULK_OPENAI_API_KEY=<deepinfra key>
BULK_OPENAI_EMBED_BATCH=96
BULK_OPENAI_EMBED_CONCURRENCY=4
```

When all `BULK_*` vars are unset, the bulk path silently falls back to the regular `OPENAI_*` values — existing single-endpoint deployments are unchanged.

#### Picking a model for split-endpoint use

| Model | Cloud availability | llama.cpp pooling | Multilingual | Good if you want… |
|---|---|---|---|---|
| `baai/bge-m3` | OpenRouter, DeepInfra, Together | `cls` | Yes (100+) | Best all-round; multilingual safety; mature local support |
| `BAAI/bge-large-en-v1.5` | DeepInfra, Together, Cloudflare | `cls` | English only | Cheapest cloud option; rock-solid llama.cpp |
| `Alibaba-NLP/gte-large-en-v1.5` | DeepInfra (not OpenRouter) | `mean` | English only | Highest English MTEB; 8K ctx; tested L2-normalised by this codebase |
| `thenlper/gte-large` (v1.0) | OpenRouter, DeepInfra | `mean` | English only | If you want GTE via OpenRouter; 512 ctx |

**Vector drift caveat.** Cloud providers and local llama.cpp running the same model produce vectors with cosine similarity ~0.999+ but not bit-identical (different quantizations, different inference servers). In practice this never affects top-k retrieval — cosines between unrelated documents are 0.3–0.6, two orders of magnitude larger than the drift. For models where the drift can be larger (Qwen3, GTE), this codebase applies client-side L2 normalisation automatically so cloud and local endpoints stay numerically comparable. The first time bulk and interactive resolve to different endpoints, the server logs a one-shot info message acknowledging this.

**Hard rule: same `SEMANTIC_MODEL` on both endpoints.** Mixing models (e.g., bulk via OpenAI's `text-embedding-3-small` and interactive via local `bge-large`) poisons the index — the vectors are in incompatible spaces and search results become noise. The single `SEMANTIC_MODEL` env var enforces this by construction.

### Zotero auto-import

| Variable | Default | Description |
|---|---|---|
| `AUTO_IMPORT_TO_ZOTERO` | `false` | Auto-import web-fetched PDFs into local Zotero library with full Crossref metadata. Requires Zotero desktop running. The `.article.json` text cache is always kept; only the PDF moves to Zotero. |

If auto-import is enabled, use the `zotero_import_status` tool to diagnose queue state and write-permission failures (for Zotero 7/8, local API writes require `extensions.zotero.httpServer.localAPI.allowWriteAccess=true`).

### Zotero settings

| Variable | Default | Description |
|---|---|---|
| `ZOTERO_SQLITE_PATH` | `~/Zotero/zotero.sqlite` | Path to Zotero's SQLite database (preferred backend) |
| `ZOTERO_LOCAL_STORAGE` | `~/Zotero/storage` | Path to Zotero's attachment storage directory |
| `ZOTERO_LOCAL_ENABLED` | `true` | Connect to Zotero desktop's local API |
| `ZOTERO_LOCAL_HOST` | `localhost` | Host for local API (change for SSH tunnels) |
| `ZOTERO_LOCAL_PORT` | `23119` | Port for local API |
| `ZOTERO_API_KEY` | *(empty)* | Web API key from zotero.org/settings/keys |
| `ZOTERO_USER_ID` | *(empty)* | Your Zotero user ID |
| `ZOTERO_LIBRARY_TYPE` | `user` | `user` or `group` |
| `ZOTERO_GROUP_ID` | *(empty)* | Group ID (only when library_type=group) |
| `ZOTERO_WEBDAV_URL` | *(empty)* | WebDAV server URL |
| `ZOTERO_WEBDAV_USER` | *(empty)* | WebDAV username |
| `ZOTERO_WEBDAV_PASS` | *(empty)* | WebDAV password |
| `ZOTERO_WEBDAV_LOCAL_PATH` | *(empty)* | Local mount of WebDAV dir (skips HTTP entirely) |

## Running

```bash
# stdio mode (for Claude Desktop, Cursor, etc.)
uv run python -m academic_mcp

# SSE mode (local, for testing or LAN access)
uv run python -m academic_mcp --transport sse --port 8080

# SSE mode with env var overrides (port and bind address take priority over --port)
MCP_HOST=0.0.0.0 MCP_PORT=8765 uv run python -m academic_mcp --transport sse
```

The SSE server always exposes a `/healthz` endpoint that returns `ok` and bypasses any API-key auth. This is used by the Docker HEALTHCHECK and can be used by any external probe.

### Claude Desktop config

**Local stdio mode** (MacBook, no network service):

The `--directory` flag is the key detail — it tells `uv` where to find `pyproject.toml` so it activates the right venv regardless of the working directory Claude Desktop launches from.

```json
{
  "mcpServers": {
    "academic": {
      "command": "uv",
      "args": [
        "--directory", "/Users/you/path/to/academic-mcp",
        "run", "python", "-m", "academic_mcp"
      ],
      "env": {
        "UNPAYWALL_EMAIL": "you@example.com"
      }
    }
  }
}
```

**Remote SSE mode** (network service via Tailscale):

```json
{
  "mcpServers": {
    "academic": {
      "url": "https://mcp.YOUR-TAILNET.ts.net/sse",
      "transport": "sse"
    }
  }
}
```

With public hostname + API key:

```json
{
  "mcpServers": {
    "academic": {
      "url": "https://mcp.YOUR-PUBLIC-DOMAIN.tld/sse",
      "transport": "sse",
      "headers": {
        "Authorization": "Bearer sk-your-mcp-api-key"
      }
    }
  }
}
```

See the [Running as a network service](#running-as-a-network-service) section for the full deployment guide.

### Adding dependencies

```bash
uv add some-package        # adds to [dependencies]
uv add scrapling --extra stealth  # adds to [project.optional-dependencies]
```

Commit the generated `uv.lock` to version control — it pins exact versions so anyone else can `uv sync` and get an identical environment.

## Zotero Integration

The server checks your Zotero library **before** scraping the internet. This is the fastest path and avoids unnecessary network requests, anti-bot issues, and paywall problems for papers you already have.

### Backend priority

1. **SQLite** (fastest, preferred) — Reads `zotero.sqlite` directly with `aiosqlite`. No API calls, no running Zotero instance needed. Searches all libraries (user + groups). Supports DOI lookup, keyword search across title/authors/abstract/tags/fulltext, and reads `.zotero-ft-cache` files for instant fulltext retrieval.

2. **Local API** — Connects to Zotero 7/8 desktop at `localhost:23119`. Fast, no auth needed. Also reads PDFs from `~/Zotero/storage/`.

3. **Web API** — Connects to `api.zotero.org`. Needs an API key. Supports the `/fulltext` endpoint (pre-extracted text) and `/file` download. Pagination is parallelized with a concurrency limit of 5 and retry on 429.

4. **WebDAV** — Fetches `<key>.zip` from your WebDAV server. Streams to disk, extracts PDF with zip bomb protection (150 MB cap).

### SQLite locking and shadow copy

Zotero uses `PRAGMA locking_mode=EXCLUSIVE` on its database to prevent external writers from causing corruption. This blocks other processes from reading the database at all while Zotero is open — regardless of journal mode, and with no supported way to override it.

The server handles this automatically with a shadow copy:

- **When Zotero is closed**: the server connects to the primary `zotero.sqlite` normally and refreshes a shadow copy at `~/.cache/academic-mcp/zotero-shadow.sqlite` in the background using the SQLite backup API.
- **When Zotero is open**: the primary is locked, so the server falls back silently to the shadow copy. The shadow is at most one "Zotero-closed" cycle out of date, which is fine for search.

The first time you run the server with Zotero closed, the shadow is created automatically — no configuration needed. If you get an error saying the database is locked and no shadow exists, close Zotero and run `refresh_zotero_index` once to create it.

### DOI index

The Zotero Web API has **no way to search by DOI field** — confirmed by the Zotero team. So the server builds a DOI→itemKey index by scanning your library on first use. With the SQLite backend this is instant (a single SQL query). For the API fallback, pages are fetched concurrently. The index is persisted to disk between sessions. Use `refresh_zotero_index` to rebuild it after adding papers.

### Fulltext truncation

Zotero's fulltext indexing defaults to ~100 pages / ~500K chars. The server detects truncation and warns you. Fix: Zotero → Settings → Search → PDF Indexing → increase limits, then reindex and sync.

### Setup options

**SQLite (recommended):**
```bash
ZOTERO_SQLITE_PATH=~/Zotero/zotero.sqlite
ZOTERO_LOCAL_STORAGE=~/Zotero/storage
# Optional: local WebDAV mount
ZOTERO_WEBDAV_LOCAL_PATH=/mnt/nextcloud/zotero
```

**Web API:**
```bash
ZOTERO_API_KEY=your_key_here
ZOTERO_USER_ID=12345678
```

**WebDAV:**
```bash
ZOTERO_WEBDAV_URL=https://dav.example.com/zotero/
ZOTERO_WEBDAV_USER=alice
ZOTERO_WEBDAV_PASS=secret
```

## SSRN DOI Remapping

SSRN preprints (DOIs starting with `10.2139/ssrn.`) are often published in journals under a different DOI. The server automatically resolves these before attempting any network fetch:

1. **OpenAlex** — looks up the SSRN DOI and checks whether OpenAlex's canonical DOI differs (OpenAlex groups preprints with their published versions as a single Work). Also collects all OA PDF URLs from the work's locations.
2. **Semantic Scholar** — checks `externalIds.DOI` for a non-SSRN DOI.
3. **Crossref** — checks `relation.is-preprint-of` / `is-version-of` links.
4. **Title search** — if no published DOI is found by DOI lookup, searches OpenAlex and S2 by title to find a matching published version.
5. **Primo law review search** — if the venue or title contains law review signals (`L. Rev.`, `law review`, `law journal`, etc.) and no published DOI was found in steps 1–4, searches Primo by title constrained to law journals. This catches SSRN papers destined for law reviews that have no cross-linked DOI in OpenAlex/S2/Crossref.

When a published DOI is found, the pipeline re-enters transparently with the journal DOI — institutional proxy and OA links are much more likely to work for the published version than for the SSRN preprint page. OA PDF URLs found during remap are tried immediately via direct HTTP before falling through to the rest of the pipeline.

This also applies to `batch_sections` (SSRN DOIs in the list are remapped before the parallel fetch) and `search_in_article` (SSRN cache misses try the remapped DOI).

SSRN links (`papers.ssrn.com/...abstract_id=N`, `ssrn.com/abstract=N`) passed as `url` take this
same route under their SSRN DOI instead of the generic URL tier.

A DOI found only by **title search** is followed only when its registered title positively
matches the SSRN title. An unclear comparison once remapped "The Lost World of Administrative
Law" to an unrelated article, and the publisher page then vouched for its own DOI.

**Library catalogue (Primo).** Fetching from SSRN itself almost never works, and SSRN's
"Published in" line rarely reaches OpenAlex. So when none of the steps above produced the text,
Primo is searched for the exact title, for every SSRN paper and not only law. A record is used
only if its title matches and its authors don't conflict with OpenAlex's. From the matched
records:

- free repository copies Primo lists (eScholarship, Digital Commons) are downloaded and
  identity-checked;
- a published DOI is followed only with an author match and a positive title match;
- the published citation is shown ("Published version (library catalogue): Texas Law Review 92,
  1137 (2014)") with the text, or in the message when nothing could be fetched.

Later in the pipeline, after CORE, an SSRN paper is treated as law, and looked up on HeinOnline
by title, when OpenAlex classifies it under Law, one of its other locations is a law journal,
or a matched Primo record is indexed by HeinOnline or sits in a law journal.

## CORE.ac.uk

[CORE](https://core.ac.uk) aggregates 300M+ metadata records and 40M+ full-text PDFs from institutional repositories worldwide. It is queried after direct HTTP (Unpaywall/S2/OpenAlex) fails:

1. DOI lookup: `GET /search/works?q=doi:{doi}`
2. Title search (if DOI misses): `GET /search/works?q=title:"{title}" AND _exists_:fullText`
3. Download: `GET /outputs/{core_id}/download` — returns raw PDF bytes directly (no landing page)

Requires `CORE_API_KEY`. The free tier allows 5 requests per 10 seconds. Register at [core.ac.uk/services/api](https://core.ac.uk/services/api).

```bash
# Test CORE search
uv run python -c "
import asyncio, httpx
from academic_mcp.core_api import search_core

async def test():
    async with httpx.AsyncClient() as client:
        results = await search_core(title='attention is all you need', client=client)
        for r in results:
            print(f'{(r[\"title\"] or \"\")[:60]}  download={r[\"download_url\"]}')

asyncio.run(test())
"
```

## Web Search Fallback (Serper / Brave)

When CORE fails, the server searches Google (via [Serper.dev](https://serper.dev)) and/or Brave Search for direct PDF links and publisher landing pages. Two queries are constructed:

1. `"Exact Paper Title" filetype:pdf` — finds direct PDF links
2. `"Exact Paper Title" AuthorSurname` — finds landing pages

Results are filtered to a trusted domain allowlist of 70+ academic publishers, preprint servers, institutional repository patterns (`.edu`, `.ac.uk`, `.ac.jp`, etc.), and law review domains. This prevents following links to paywalled aggregators or unrelated sites.

Configure at least one search key to enable this tier:

```bash
SERPER_API_KEY=your_key    # 2,500 free queries, no credit card required
BRAVE_SEARCH_API_KEY=your_key  # $5/mo free credits
```

```bash
# Test web search
uv run python -c "
import asyncio, httpx
from academic_mcp.web_search import search_for_pdf

async def test():
    async with httpx.AsyncClient() as client:
        results = await search_for_pdf(
            'Attention Is All You Need',
            authors=['Vaswani'],
            client=client,
        )
        for r in results:
            print(f'{r[\"source\"]}: {r[\"url\"]}')

asyncio.run(test())
"
```

## Law Review / HeinOnline Retrieval

Law review articles are detected automatically from their venue name using a layered pattern set:

- **Full names**: `law review`, `law journal`, `law forum`, `legal studies`, `legal theory`, `international law`, `constitutional law`, `criminal law`, etc.
- **Bluebook abbreviations**: `L. Rev.`, `L.J.`, ` L. ` (catches `Crim. L. Forum`), `Harv. L. Rev.`, `Yale L.J.`, `Colum. L. Rev.`, etc.
- **HeinOnline markers**: `hein.journals`

A convenience wrapper `_looks_like_law_review_by_venue(venue_string)` is also available.

### Search: law mode (`domain_hint`)

Most law reviews have no DOI, so they sink in general rankings and can't be
followed through the citation tools by DOI. Law mode adds four law-specific
sources to the usual ones. They run only for law searches, because elsewhere
they aren't relevant and HeinOnline is slow.

`domain_hint` (on `search_papers` and `search_and_read`) defaults to `"auto"`:
law mode switches on when the query is clearly legal, and the output says so
and why. The signals are deliberately narrow: a case name (`Bridges v South
Wales Police`), an Act with its year (`Equality Act 2010`), or a legal term
such as *judicial review*, *tort*, *statute*, *case law*, *law review*,
*court*, *legal*, *GDPR* or *law* itself (but not *power law*, *scaling laws*,
*Moore's law* and the like). "Regulation" and "policy" on their own do not
count. Law mode only adds candidates, so a wrong guess costs time, not
results. `domain_hint="law"` forces it for a legal topic the wording doesn't
give away; `"general"` turns it off.

| Source | What it adds | Typical time |
|---|---|---|
| **OpenAlex, Law subfield** (`openalex_law`) | A second OpenAlex query restricted to `primary_topic.subfield.id:3308`. OpenAlex holds most law reviews (741 sources named "law review"), usually without DOIs. | ~1 s |
| **HeinOnline** (`heinonline`) | The Law Journal Library, searched through the institutional proxy. Results carry the Bluebook cite (e.g. *40 Indus. L.J. 405 (2011)*). Needs `GOST_PROXY_URL`; `HEINONLINE_ENABLED=false` turns it off. | ~7–10 s |
| **Primo, law journals** (`primo_law`) | The library catalogue constrained to journal titles containing "law"/"legal" (`addtitle`, where Primo VE indexes the journal title). | ~2–5 s |
| **CORE, law-school repositories** (`core_law`) | CORE's OAI-PMH harvest of Digital Commons and other law-school repositories, usually with an open PDF. CORE now rejects repository and full-text field filters, so this filters on `publisher:"law"` or `"legal"`. Needs `CORE_API_KEY`. | <1 s |

Hits without a DOI show their OpenAlex id. `get_citations`, `get_references`
and `get_citation_tree` accept `openalex_id` alone, so DOI-less law reviews can
be followed through the citation graph. OpenAlex lacks the reference lists of
many of them, so expect thin counts.

Same-title articles are common in law: Fredman (Indus. L.J.) and Sales
(Jud. Rev.) both published "The Public Sector Equality Duty" in 2011. So
records matched only by title are merged only when their years agree (within
one) and their first authors' surnames match. Titles of three or four words
merge only on title, year and author together.

### HeinOnline

HeinOnline recognises the institution by IP address, so requests sent through
`GOST_PROXY_URL` are signed in. Plain HTTP is enough (`heinonline.py`): the
client follows the "Secure Request and Redirect" script hop that sets the
session cookies, then the `PrintRequest` → `PDFsearchable` redirect to the PDF.
In testing, a 20-result search took ~7 s and a 68-page PDF ~2 s. The earlier
headless-browser flow never completed: it didn't send the Scrapling token, and
a browser navigation that turns into a download hangs.

- **Reading:** `fetch_fulltext(url="<HeinOnline article URL>")` first reads the
  article's record from its HeinOnline page. Article pages carry no COinS, so
  it comes from the volume's table of contents (title, authors, first page)
  and the article summary header when there is one (journal, volume, issue,
  page range, Bluebook cite). The PDF is identity-checked against that title
  and author, and the record is kept with the cached text. HeinOnline PDFs
  are page scans, so CORE is searched for the same title first: a law-school
  repository usually holds the author's born-digital file, which reads
  better. It is used only if it passes the identity check; otherwise the
  HeinOnline scan is downloaded. When a DOI fetch for a law-review venue
  fails, the article is looked up on HeinOnline by title and downloaded only
  if the title matches closely.
- **Saving:** `fetch_fulltext(url=..., save_to_zotero=true)` saves a HeinOnline
  article as a Zotero `journalArticle` (journal, abbreviation, volume, issue,
  pages, date, HeinOnline URL, `Citation: <Bluebook cite>` in Extra) with the
  PDF that was read attached. Nothing is written if the text failed the
  identity check, or if the library already holds the article (matched by its
  HeinOnline URL, or by title, first author and year). Auto-import never
  applies to these, because it needs a DOI.
- **Limits:** one search page per law search and one PDF per article read,
  which is what a reader would do by hand. HeinOnline's licence forbids
  systematic downloading, so nothing crawls or batches.

### ProQuest (theses, Policy File, full text)

ProQuest's Federated Search Gateway signs the institution in by IP address, so
requests sent through `GOST_PROXY_URL` need no credentials, as long as the
proxy's exit address is registered with ProQuest (`proquest.py`). Queries go
to its MQL interface, which returns MARCXML: `NOFT(...)` searches everything
but the full text, `DOI("...")` finds a record by DOI (the quotes are
required) and `AN(<id>)` by ProQuest document id. A search takes about a
second.

- **Theses in `search_papers`:** ProQuest Dissertations & Theses Global is
  searched alongside the other sources. Keywords must all match; a long
  keyword list that matches nothing is retried with any of them. Theses are
  tagged `[THESIS]` and ranked by the reranker like everything else, but at
  most a few of the external results are theses (1 in 5, 3 in 10, 5 in 20):
  the best-ranked stay where they are and the rest move to the end, so long
  dissertation abstracts cannot crowd out published work. Theses already in
  the library are never moved. The cap is lifted when the query mentions
  theses, dissertations or a PhD, or with `source="proquest"` (theses only).
  A thesis that OpenAlex also lists is merged into OpenAlex's record.
- **Reading:** `fetch_fulltext(url="https://www.proquest.com/docview/<id>")`
  (any docview URL form; all share one cache entry) reads the record, and for
  a thesis its abstract page (university, degree, department, advisor, page
  count, thesis number), then downloads the PDF. The docview page carries a
  signed `media.proquest.com` URL, bound to the proxy's IP and the
  User-Agent, which serves the file. A session-less docview URL first answers
  with an "intermediate redirect" page; the client follows it. Documents with
  only HTML full text are read from the page; their JATS markup (`<sec>`,
  `<xref>`...) is converted to plain HTML first, or the extractor would cut
  each paragraph at its first citation.
- **By DOI:** `fetch_fulltext(doi=...)` looks the DOI up on ProQuest after the
  open-access tiers. A record with a PDF (usually the publisher's) is
  downloaded before the slow browser tiers; one with only HTML text is tried
  after them, since a publisher PDF is better. Only a record whose own DOI
  matches is used, not one that merely cites it.
- **Saving:** `fetch_fulltext(url=..., save_to_zotero=true)` saves a thesis as a
  Zotero `thesis`: title, author, advisor (as contributor), abstract,
  university, place, date, number of pages, language, thesis type from the
  degree ("PhD thesis", "M.A. thesis"...), the ProQuest URL, the database as
  archive and the thesis number as its location, and department, committee,
  ISBN and ProQuest document id in Extra. The PDF that was read is attached.
  Same guards as HeinOnline: nothing is written if the text failed the
  identity check or the library already has the work.
- **Policy File in `search_policy`:** a topic query also searches the Policy
  File Index (think tanks, research institutes, IGOs, US government) and lists
  the reports Overton did not return, each with a link to the full text on the
  publisher's site. It is skipped when Overton-only filters are set. Without an
  Overton key, `search_policy` still answers topic queries from Policy File.
  `include_policy=true` in `search_papers` adds up to three of these reports.
- **Limits:** one search when a search asks for it, one document per read,
  and requests to the website spaced a second apart. ProQuest's licence
  forbids systematic downloading, so nothing crawls or batches.
- **Health:** `source_health` probes `proquest` (a thesis search) and, with
  `full=true`, `proquest_pdf` (one thesis PDF).

### Fetch: tiered law review retrieval

When `fetch_fulltext` fails through the normal pipeline and the venue is detected as a law review, these additional tiers fire:

1. **CORE** — searches Digital Commons / bepress institutional repositories by exact quoted title.
2. **Web search** — targeted query (`"title" "venue" filetype:pdf`) biased toward law school repositories and law review sites.
3. **HeinOnline** — title search and PDF download through the institutional proxy, as above.

```bash
# Test law review detection
uv run python -c "
from academic_mcp.web_search import _looks_like_law_review, _looks_like_law_review_by_venue

tests = [
    'Harvard Law Review',
    'Harv. L. Rev.',
    'Yale L.J.',
    'Criminal Law Forum',
    'Crim. L. Forum',
    'Journal of Legal Studies',
    'European Journal of International Law',
    'Nature',
    'Journal on Regulation',
]
for v in tests:
    print(f'{v:50s} → {_looks_like_law_review_by_venue(v)}')
"
```

## SSRN Authenticated Access

SSRN blocks automated access. If you have an SSRN account, you can export your session cookies from Firefox and inject them into a Scrapling browser session for authenticated downloads.

### Extracting SSRN cookies from Firefox

The easiest method is the **Cookie Quick Manager** Firefox extension:

1. Install [Cookie Quick Manager](https://addons.mozilla.org/firefox/addon/cookie-quick-manager/) in Firefox
2. **Log into SSRN** at https://www.ssrn.com
3. Click the Cookie Quick Manager icon → search for `ssrn.com` → select all → **Export as text file**
4. The exported file is tab-separated. Paste the contents directly as `SSRN_COOKIES`:

```bash
SSRN_COOKIES='.ssrn.com	false	/	false	1779808177	SSRN_TOKEN	eyJ0eXAiOiJKV1Qi...
.ssrn.com	false	/	false	0	AWSELB	F583A35D0...
.ssrn.com	false	/	true	0	__cf_bm	IceVFM03AG...'
```

The format is tab-separated with columns: `domain`, `hostOnly`, `path`, `secure`, `expires`, `name`, `value` — exactly what Cookie Quick Manager exports. No conversion needed.

Alternatively, use the **JSON format** (from DevTools or manual entry):

```bash
SSRN_COOKIES='[
  {"name":"SSRN_TOKEN","value":"YOUR_VALUE","domain":".ssrn.com","path":"/"},
  {"name":"AWSELB","value":"YOUR_VALUE","domain":".ssrn.com","path":"/"}
]'
```

Both formats are auto-detected. The key cookies to include are `SSRN_TOKEN`, `AWSELB`, and any Cloudflare cookies (`__cf_bm`, `cf_clearance`).

**Note:** Cookies expire after a few days to a few weeks. When SSRN access stops working, repeat the export. Requires `SCRAPLING_MCP_URL` for the persistent browser session.

## Zotero Auto-Import

When `AUTO_IMPORT_TO_ZOTERO=true`, every PDF fetched from the web is automatically imported into your local Zotero library after extraction. This converts the paper from a temporary cache entry into a permanent library item — the next request for the same DOI becomes a tier-0 Zotero hit.

**What happens:**

1. The PDF is copied to `~/Zotero/storage/{KEY}/` (Zotero's native attachment format)
2. Full bibliographic metadata is fetched from Crossref (title, authors, journal, volume/issue/pages, ISSN, abstract)
3. A Zotero item is created via the local API (`localhost:23119`) with the correct item type (`journalArticle`, `conferencePaper`, `bookSection`, `preprint`, `thesis`, etc.)
4. The PDF is attached to the item
5. The cached PDF is deleted from `PDF_CACHE_DIR` to save space; the `.article.json` (extracted text + sections) is always kept
6. Items are tagged `auto-imported` for easy identification; items with incomplete Crossref metadata also get `metadata-incomplete`

**Duplicate handling:** Before importing, the server checks whether the DOI already exists in Zotero (SQLite first, then local API). If the item exists but has no PDF attachment, the PDF is attached to the existing item instead of creating a new one.

**Non-blocking:** Import is debounced and runs in a background task 5 seconds after the fetch completes — it never delays the response to the LLM.

**Requirements:** Zotero desktop must be running (local API at `localhost:23119`). The `ZOTERO_LOCAL_ENABLED=true` setting must be active (it is by default).

```bash
# Enable in .env
AUTO_IMPORT_TO_ZOTERO=true

# Test Crossref metadata fetch
uv run python -c "
import asyncio, httpx
from academic_mcp.zotero_import import _fetch_crossref_metadata

async def test():
    async with httpx.AsyncClient() as client:
        meta = await _fetch_crossref_metadata('10.1145/3701716.3715297', client)
        print(f'Type: {meta[\"crossref_type\"]}')
        print(f'Title: {meta[\"title\"]}')
        print(f'Authors: {len(meta[\"authors\"])} authors')
        print(f'Venue: {meta[\"container_title\"]}')
        print(f'Year: {meta[\"year\"]}')

asyncio.run(test())
"

# Test item type resolution
uv run python -c "
from academic_mcp.zotero_import import _resolve_zotero_item_type

tests = [
    ({'crossref_type': 'journal-article'}, None),
    ({'crossref_type': 'proceedings-article', 'event_name': 'FAccT 2025'}, None),
    ({'crossref_type': 'book-chapter'}, None),
    ({'crossref_type': 'posted-content'}, None),
    ({'crossref_type': 'dissertation'}, None),
    (None, 'preprint'),
]
for cr, oa in tests:
    result = _resolve_zotero_item_type(cr, oa)
    label = (cr or {}).get('crossref_type') or oa or '?'
    print(f'{label:25s} → {result}')
"
```

## Saving through the user's own browser (handoff)

When no source can supply an article, `browser_acquisition(action="handoff", doi=...)`
asks the user to save it themselves with Zotero Connector, in the browser where
they are already signed in through their institution. Their save syncs straight
to their Zotero desktop. Calling the handoff again with the same DOI reads the
synced PDF back through the Web API (WebDAV for personal libraries), checks its
identity, and caches it so `fetch_fulltext` can read it. States: `waiting`
(not saved yet), `syncing` (item there, file still uploading), `ready`,
`mismatch` (the saved PDF is a different work; it is not used).

The server never writes to the library here. If the item already exists without
a PDF, the steps tell the user to attach the PDF to it instead of using
Connector, which would create a duplicate. Set `LIBRARY_PROXY_URL` to an
EZproxy-style prefix (for example `https://libproxy.example.ac.uk/login?`) to
include a link through the library proxy. The article address follows `url=`
unencoded, as EZproxy expects; a percent-encoded address there is not decoded,
and EZproxy sends the reader to its database menu instead.

An assistant whose browser runs in the user's own profile (Claude in Chrome,
ChatGPT Atlas in logged-in agent mode) may open the link for them, but
Connector's save is a toolbar action that such tools may not be able to
trigger, so the user clicks it. Cloud browsers (ChatGPT agent mode) have neither
the user's sign-in nor Connector and should not be used.

## Ex Libris Primo (Institutional Catalogue)

If your institution runs Ex Libris Primo, the server can query it as an additional search source. Primo results are deduplicated against Semantic Scholar and OpenAlex results by DOI. When a paper is only available via your institution's link resolver, the resolver URL is shown directly in the result instead of the generic "may need proxy" message.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `PRIMO_DOMAIN` | *(empty)* | Primo hostname (e.g. `library.example.ac.uk`) |
| `PRIMO_VID` | *(empty)* | View ID — institution-specific (e.g. `44INST:VU2`) |
| `PRIMO_TAB` | `Everything` | Search tab |
| `PRIMO_SEARCH_SCOPE` | `MyInst_and_CI` | Search scope (local + central index) |

Find your `PRIMO_VID` by opening your library's Primo search page and inspecting the URL — it appears as the `vid=` parameter.

### Access

Primo requests are routed through `GOST_PROXY_URL` first (if configured) so that the catalogue returns institutional access metadata. A direct connection is used as fallback if the proxy is unavailable.

Primo is included automatically when `source="all"` (the default). To search only Primo:

```python
search_papers(query="...", source="primo")
```

### Law review search (`domain_hint="law"`)

Law mode (automatic for clearly legal queries, or `domain_hint="law"`) triggers a dedicated Primo search constrained to law reviews and legal journals. This runs **in addition to** the normal Primo search and targets HeinOnline, Lexis, and Gale-indexed content that is not covered by Semantic Scholar or OpenAlex.

The law review search runs two Primo queries — `addtitle,contains,law` and `addtitle,contains,legal` — deduplicates results by DOI, and merges them with the main result list. Law review results are annotated in the output:

```
Venue: Harvard Law Review  [law review — via Primo/HeinOnline]
```

Legal-sounding queries switch law mode on by themselves (see "Search: law mode" above); pass `domain_hint="law"` for legal scholarship whose wording does not give it away.

```python
search_papers(query="administrative law algorithmic decision-making", domain_hint="law")
```

### Query field prefixes

The `author:` prefix is translated to Primo's `creator,contains` format. `title:` and `subject:` are also mapped. Plain queries use `any,contains`.

## Search Quality

### How results are ranked

With a reranker configured (the default), `search_papers` sorts by the reranker's relevance score within two tiers (in Zotero first), plus the small [Dimensions prior](#dimensions-full-text-search-a-second-citation-graph-field-normalised-metrics) for field citation ratio. Retracted works go last. Without a reranker it queries Zotero, Semantic Scholar, OpenAlex, Dimensions and Primo (if configured), deduplicates by DOI, then sorts by a composite score:

1. **In Zotero** — papers you already own surface first (instant full-text retrieval).
2. **Open access available** — papers the server can actually fetch.
3. **Cross-source breadth** — a paper found by multiple databases is more likely relevant.
4. **Citation count** (log-scaled) — highly cited papers are preferred, but a single mega-cited survey doesn't bury everything else.
5. **Recency** — papers from the last 3 years get a small boost.

### Tips for better queries

The underlying APIs are keyword-based, not semantic. The tool descriptions guide the LLM toward concise keyword queries, but if results are poor:

- Use 2–6 specific keywords, not full sentences.
- Include author surnames when searching for a specific paper.
- Use `source="zotero"` to search only your library.
- For DOI-based lookup, use `search_by_doi` or `get_paper` directly.

### SQLite keyword search phases

When the SQLite backend is available, `search_zotero` runs a multi-phase search. Results from earlier phases (title, DOI, author) are ranked above later phases (fulltext body mentions):

1. Title match — all query terms must appear in the title.
2. DOI exact match — single-term queries checked against the DOI field.
3. Creator match — author first/last names.
4. Abstract match — all terms in the abstract.
5. Tag match — Zotero tags.
6. Fulltext word index — Zotero's `fulltextItemWords` table.

## Remote Scrapling Server (Optional)

By default, Scrapling launches a local Chromium instance. On headless servers or resource-constrained machines, set `SCRAPLING_MCP_URL` to offload the browser to a remote Scrapling MCP server.

**Remote mode** (`SCRAPLING_MCP_URL` set):
```bash
# On the remote machine (has Chromium installed):
# Configure SCRAPLING_MCP_AUTH_TOKEN before starting HTTP mode.
scrapling mcp --http --host 0.0.0.0 --port 8000

# In your .env:
SCRAPLING_MCP_URL=http://192.168.1.50:8000/mcp
SCRAPLING_MCP_AUTH_TOKEN=the-shared-backend-token
```
The local server acts as a Streamable HTTP MCP client. It discovers tools at runtime and prefers `browser_fetch_once`, with compatibility for older `stealthy_fetch` servers. It requests full HTML so citation metadata is retained, understands native structured responses, and forwards the institutional proxy when requested. HTML enters the article extraction pipeline; returned PDF blobs are decoded and cached. No local Scrapling or Chromium is needed. For the managed deployment, lifecycle limits, automatic recovery and connector compatibility, see [deploy/scrapling/README.md](deploy/scrapling/README.md).

**Local mode** (default — `SCRAPLING_MCP_URL` empty):
```bash
SCRAPLING_MCP_URL=
```
Scrapling launches a local Chromium instance inside `asyncio.to_thread`. The GOST proxy is passed directly to `StealthyFetcher.fetch(proxy=...)` so the local browser routes through your institution.

## GOST Proxy Setup (Optional)

For IP locked access, run [GOST](https://github.com/ginuerzh/gost) as a local proxy:

```bash
gost -L socks5://:1080 -F ssh://user@iplocked-gateway:22
```

Then set `GOST_PROXY_URL=socks5://localhost:1080` in your `.env`.

## Remote Zotero Access

**Option A: Managed rsync via launchd** (recommended — see [Running as a network service](#running-as-a-network-service)):

Use the scripts in `deploy/macbook/`. The launchd agent runs an event-driven sync: it fires whenever any file in `~/Zotero/` changes (via `WatchPaths`), debounced to at most once per 60 seconds, plus a 30-minute fallback timer. Each sync produces a consistent SQLite snapshot via `sqlite3 .backup` and transfers it atomically (rsync to `.new`, then `ssh` rename). A `.last-sync` watermark is written to the server on success and surfaced in `semantic_index_status` as `mirror_age_seconds`.

**Option B: Manual rsync (quick one-off):**
```bash
rsync -az --partial user@zotero-machine:~/Zotero/zotero.sqlite ~/Zotero/
rsync -az --partial user@zotero-machine:~/Zotero/storage/ ~/Zotero/storage/
```

**Option C: SSH tunnel to local API:**
```bash
autossh -M 0 -N -L 23119:localhost:23119 user@your-zotero-machine
```

**Option D: Web API only:**
```bash
ZOTERO_LOCAL_ENABLED=false
ZOTERO_API_KEY=your_key
ZOTERO_USER_ID=12345678
```

## Running Zotero Headless

Zotero does not officially support headless mode. Workarounds:

```bash
# xvfb (simplest)
sudo apt install xvfb
xvfb-run -a /opt/zotero/zotero &

# Docker (LinuxServer.io)
docker run -p 23119:23119 -p 3000:3000 -v ./zotero-data:/config lscr.io/linuxserver/zotero:latest
```

## Testing from the Terminal

### Retrieval reliability and client tool definitions

`FETCH_RESPONSE_WAIT_SECONDS` (default 25) limits the wait for an individual
MCP or web reader response, **not** the acquisition itself. When a publisher
takes longer, the server returns a pending response and keeps working through
all configured sources. Repeat the same tool call to collect its result; the
web reader polls automatically. Set this variable to `0` to wait until the
retrieval finishes. Batch calls use `BATCH_FETCH_WAIT_SECONDS` (default 20).
The former `ARTICLE_FETCH_TIMEOUT_SECONDS` whole-retrieval cutoff is no longer
used. Network operation and isolated parser limits still recover from stuck
connections/processes. Jobs live in the server process; a server restart loses
pending work, while completed article caches and the desktop queue persist.
Searches use `SEARCH_RESPONSE_WAIT_SECONDS` (default 25, `0` to wait fully):
the complete multi-source search continues after a pending response, and an
identical call collects its results. The web search page polls automatically.

Desktop acquisition runs one browser job per worker. A paused sign-in or
review holds that worker's page, while other workers can proceed. In the web
Status page, or with `browser_acquisition(action='defer', id='...')`, defer a
paused request to release its worker without losing the request. Resume it
later to acquire a fresh page. Deferred requests remain visible and repeated
requests reuse them. Deferring invalidates the old lease, so an old page cannot
upload content into a reassigned job.

The authoritative tool definitions are `server.TOOLS`. Export the complete
contract (including optional tools) with:

```bash
uv run python -m academic_mcp.tool_contract
uv run python -m academic_mcp.tool_contract --check
uv run python -m academic_mcp.tool_contract --against client-tools.json
```

`deploy/tool-contract.json` is checked in and verified before images can be
published. Refresh/re-register the connection in clients that cache discovery
after a schema release; changing this repository cannot invalidate a client's
already-loaded definitions. Authenticated `GET /webapp/api/tool-contract`
returns the enabled tools and a contract fingerprint for deployment checks.

The retrieval benchmark records known-item recall/rank, source timings,
document identity, section availability, passage offsets and OCR warnings:

```bash
uv run python -m academic_mcp.retrieval_benchmark --output /tmp/retrieval-offline.json
# Run inside a configured server environment for library-specific/live results.
uv run python -m academic_mcp.retrieval_benchmark --live --output /tmp/retrieval-live.json
```

Cases live in `benchmarks/retrieval_cases.json`. Live cases may take several
minutes and populate document caches; the standalone benchmark disables
automatic Zotero imports, prewarming and desktop handoffs. Some book/scan
cases require manual review; their retrieval success alone is not a quality
judgement. Compare reports from the same library/configuration and note
whether caches were cold or warm.

All tool handlers are importable Python functions, so you can exercise the server directly without running the MCP transport layer. These one-liners are useful for testing a new DOI, debugging extraction, or verifying configuration.

Substitute your own DOIs throughout.

### Test SSRN DOI remapping

```bash
uv run python -c "
import asyncio, httpx
from academic_mcp.apis import resolve_ssrn_doi

async def test():
    async with httpx.AsyncClient() as client:
        result = await resolve_ssrn_doi('10.2139/ssrn.5018893', client)
        print(f'Published DOI: {result[\"published_doi\"]}')
        print(f'OA PDF URLs: {result[\"oa_pdf_urls\"]}')
        print(f'Title: {result[\"title\"]}')

asyncio.run(test())
"
```

### Check which articles are cached

```bash
uv run python -c "
import glob
from academic_mcp.config import config
from academic_mcp.text_cache import get_cached, _cache_key
import json, os

files = glob.glob(str(config.pdf_cache_dir / '*.article.json'))
print(f'{len(files)} cached articles in {config.pdf_cache_dir}')
for f in sorted(files, key=os.path.getmtime, reverse=True)[:10]:
    data = json.loads(open(f).read())
    print(f'  {data[\"doi\"]}  ({data[\"word_count\"]} words, {len(data[\"sections\"])} sections, {data[\"section_detection\"]})')
"
```

### Fetch an article and list its sections

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_fetch_pdf
r = asyncio.run(_handle_fetch_pdf({'doi': '10.1111/1468-2230.70009', 'mode': 'sections'}))
print(r[0].text)
"
```

Expected output (HTML-extracted Wiley article with keyword infill):
```
Sections for DOI: 10.1111/1468-2230.70009
Source: html_extraction (onlinelibrary.wiley.com)
Section detection: html_headings (high confidence — publisher <h2>/<h3> tags)
============================================================
[0] Abstract  (207 words, chars 776–2,195)
    → private actors, UNGPs, regulatory divergence, post-Brexit, corporate
[1] INTRODUCTION  (614 words, chars 2,195–6,300)
    → Brexit, divergence, due diligence, preventative, common law
[2] CONTEXTUALISING BUSINESS AND HUMAN RIGHTS  (1,122 words, chars 6,300–13,974)
    → UNGPs, Pillar I, state duty, corporate responsibility, supranational
...
[7] CONCLUSION  (1,045 words, chars 47,973–54,843)
    → apathy, corporate accountability, divergence, regulation

→ fetch_fulltext(doi="10.1111/1468-2230.70009", mode="range", range_start=N, range_end=M)
→ search_in_article(doi="10.1111/1468-2230.70009", terms=["keyword"])
```

When section detection is sparse (only 2–3 headings), large gaps are automatically filled with keyword-labelled infill chunks:

```
Section detection: text_heuristic (approximate — regex on plain text) + keyword infill
============================================================
[0] I Introduction  (800 words, chars 0–5,200)
    → Brexit, regulatory, divergence, corporate, human rights
  [1/5] chars 5,200–11,500 (1,000 words): UNGPs, corporate, due diligence, Pillar I
  [2/5] chars 11,500–17,800 (980 words): EU, CSDDD, directive, preventative, regulation
  [3/5] chars 17,800–24,100 (990 words): UK, common law, parent company, supply chain
  [4/5] chars 24,100–30,400 (970 words): Northern Ireland, hybrid, Windsor, alignment
  [5/5] chars 30,400–36,700 (960 words): ESG, scepticism, transnational, legitimacy
[1] V Conclusion  (1,045 words, chars 36,700–42,843)
    → apathy, corporate accountability, divergence, regulation
```

Structural sections are flush-left with named headings and `→ keywords`. Infill chunks are indented with `[n/total]` and keywords inline. All offsets work with `mode="range"`.

### Read a specific section

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_fetch_pdf
r = asyncio.run(_handle_fetch_pdf({
    'doi': '10.1111/1468-2230.70009',
    'mode': 'section',
    'section': 'northern ireland',
}))
print(r[0].text[:800])
print(f'--- total {len(r[0].text):,} chars ---')
"
```

The `section` parameter is fuzzy-matched — `"methods"` matches `"Materials and Methods"`, `"northern ireland"` matches `"NORTHERN IRELAND"`.

### Preview an article (abstract + section stubs)

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_fetch_pdf
r = asyncio.run(_handle_fetch_pdf({'doi': '10.48550/arXiv.2311.08577', 'mode': 'preview'}))
print(r[0].text)
"
```

### Read a character range

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_fetch_pdf
r = asyncio.run(_handle_fetch_pdf({
    'doi': '10.48550/arXiv.2311.08577',
    'mode': 'range',
    'range_start': 12796,
    'range_end': 17000,
}))
print(r[0].text)
"
```

### Fetch full text (first time — hits network/Zotero)

Add `use_proxy=True` to route through `GOST_PROXY_URL` when the paper needs institutional access.

```bash
uv run python -c "
import asyncio, logging
logging.basicConfig(level=logging.INFO)
from academic_mcp.server import _handle_fetch_pdf
r = asyncio.run(_handle_fetch_pdf({
    'doi': '10.1177/00323292251396395',
    'use_proxy': True,
    'mode': 'sections',
}))
print(r[0].text)
"
```

### Search within a cached article (BM25 + dispersion)

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_search_in_article
r = asyncio.run(_handle_search_in_article({
    'doi': '10.3138/utlj-2025-0034',
    'terms': ['algorithmic bias', 'surveillance capitalism', 'due diligence'],
    'context_chars': 400,
    'max_matches_per_term': 2,
}))
print(r[0].text)
"
```

Output includes a lexical dispersion bar showing where each term concentrates across the article, followed by annotated snippets with match highlighting and section attribution.

When no exact matches are found, the tool automatically falls back to BM25-ranked windows — useful for multi-word queries where the exact phrase doesn't appear but the concepts do.

### Test keywords for cached sections

```bash
uv run python -c "
from academic_mcp.content_extractor import keywords_for_sections
from academic_mcp.text_cache import get_cached

cached = get_cached('10.1111/1468-2230.70009')
if cached and cached.sections:
    kws = keywords_for_sections(cached.text, cached.sections)
    for sec, kw in zip(cached.sections, kws):
        print(f'{sec[\"title\"][:50]:50s} → {\", \".join(kw)}')
"
```

### Test the text heuristic directly

```bash
uv run python -c "
from academic_mcp.content_extractor import detect_sections_from_text
from academic_mcp.text_cache import get_cached

cached = get_cached('10.3138/utlj-2025-0034')
sections = detect_sections_from_text(cached.text)
print(f'Detected {len(sections)} sections:')
for s in sections:
    print(f'  [{s[\"level\"]}] {s[\"title\"]}  ({s[\"word_count\"]} words)')
"
```

### Test PDF section extraction

Useful when you have a local PDF and want to verify that footnotes and running headers are filtered correctly. The output shows which detection strategy fired (`pdf_toc`, `pdf_font_analysis`, or `text_heuristic`) and whether the document was identified as OCR:

```bash
uv run python -c "
from pathlib import Path
from academic_mcp.pdf_extractor import extract_text_with_sections

result = extract_text_with_sections(Path('/path/to/paper.pdf'))
print(f'Pages: {result[\"pages\"]}  Words: {len(result[\"text\"].split())}')
print(f'Section detection: {result[\"section_detection\"]}')
print(f'Is OCR: {result[\"metadata\"].get(\"is_ocr\", False)}')
print(f'Sections ({len(result[\"sections\"])}):')
for s in result['sections']:
    print(f'  [{s[\"level\"]}] {s[\"title\"]}  (p{s.get(\"page\", \"?\")}, {s[\"word_count\"]} words)')
print()
print(result['text'][:2000])
"
```

For LaTeX PDFs with `hyperref` (ACM, NeurIPS, ICML, etc.), the output will typically show `section_detection: pdf_toc` with clean section titles. For scanned journal articles, `is_ocr: True` and `section_detection: text_heuristic`.

### Search Zotero library

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_search_zotero
r = asyncio.run(_handle_search_zotero({'query': 'corporate accountability due diligence', 'limit': 5}))
print(r[0].text)
"
```

### Look up a paper by DOI in Zotero

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_search_by_doi
r = asyncio.run(_handle_search_by_doi({'doi': '10.1111/1468-2230.70009'}))
print(r[0].text)
"
```

### List all Zotero libraries

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_list_libraries
r = asyncio.run(_handle_list_libraries({}))
print(r[0].text)
"
```

### Refresh the Zotero index and show diagnostics

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_refresh_zotero_index
r = asyncio.run(_handle_refresh_zotero_index({}))
print(r[0].text)
"
```

### Search across all sources (Zotero + S2 + OpenAlex + Primo)

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_search
r = asyncio.run(_handle_search({
    'query': 'platform economy cloud capitalism AI',
    'limit': 5,
    'source': 'all',
}))
print(r[0].text)
"
```

### Search law reviews via Primo (`domain_hint="law"`)

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_search
r = asyncio.run(_handle_search({
    'query': 'artificial intelligence regulation administrative law',
    'limit': 10,
    'domain_hint': 'law',
}))
print(r[0].text)
"
```

Results annotated with a law review source will show `[law review — via Primo/HeinOnline]` on the Venue line.

### Test the Primo law review search function directly

```bash
uv run python -c "
import asyncio
from academic_mcp.apis import primo_search_law_reviews

async def test():
    results = await primo_search_law_reviews(
        'artificial intelligence regulation',
        limit=10,
    )
    print(f'{len(results)} results')
    for r in results[:5]:
        print(f'  {(r[\"venue\"] or \"?\")[:40]:40s}  {r[\"year\"]}  DOI={r[\"doi\"]}')
        print(f'    {r[\"title\"][:70]}')

asyncio.run(test())
"
```

### Test SSRN → law review DOI resolution

```bash
uv run python -c "
import asyncio, httpx
from academic_mcp.apis import resolve_ssrn_doi

async def test():
    # Replace with an SSRN DOI for a paper that was published in a law review
    async with httpx.AsyncClient() as client:
        result = await resolve_ssrn_doi('10.2139/ssrn.5018893', client)
    print(f'Published DOI: {result[\"published_doi\"]}')
    print(f'Title:         {result[\"title\"]}')
    print(f'All DOIs:      {result[\"all_dois\"]}')
    print(f'OA PDF URLs:   {result[\"oa_pdf_urls\"]}')

asyncio.run(test())
"
```

### View available PDF URLs for a DOI

```bash
uv run python -c "
import asyncio
from academic_mcp.server import _handle_find_pdf_urls
r = asyncio.run(_handle_find_pdf_urls({'doi': '10.48550/arXiv.2311.08577'}))
print(r[0].text)
"
```

### Enable detailed logging

Prefix any command with `logging.basicConfig(level=logging.INFO)` to see which retrieval path fires:

```bash
uv run python -c "
import asyncio, logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
from academic_mcp.server import _handle_fetch_pdf
r = asyncio.run(_handle_fetch_pdf({'doi': '10.1177/00323292251396395', 'mode': 'sections'}))
print(r[0].text)
"
```

---

## Running as a network service

This section covers deploying academic-mcp as a persistent server on a Linux
box (ARM64 recommended) so that multiple devices (MacBook, phone) share one
always-on instance over Tailscale, with an optional public endpoint for Claude
mobile when not on the tailnet.

### When to use this mode

- **Multi-device access** — Claude Desktop on MacBook and Claude mobile on phone both connect to the same server without each spawning their own subprocess.
- **Zombie elimination** — Claude Desktop's stdio transport spawns a new `uv run` process on every conversation. The SSE transport connects to a URL; zero local subprocesses.
- **Always-on availability** — the Linux server stays up while the MacBook sleeps. The semantic index, PDF cache, and Zotero mirror are always warm.

### Three-container architecture

```
Linux server — Docker network: YOUR-DOCKER-NETWORK
├─ llama_embed        already running — serves embedding API
├─ scrapling_mcp      optional stealth browser sidecar
└─ academic_mcp       this service — port 8765
       │
       ├─ Tailscale ──► mcp.YOUR-TAILNET.ts.net/sse
       └─ Reverse proxy ──► mcp.YOUR-PUBLIC-DOMAIN.tld/sse  (optional)
```

`academic_mcp` reads from a bind-mounted Zotero mirror (read-only) and writes
only to its own cache volume.

### Zotero data mirroring

Zotero stays on the MacBook. Only its data is mirrored.

**Mode A — Full folder mirror** (default): a launchd agent on the MacBook syncs `~/Zotero/` to the Linux server. The sync is event-driven via `WatchPaths` (fires when any Zotero file changes), debounced to at most once per 60 seconds, with a 30-minute fallback timer. Each sync takes a consistent SQLite snapshot via `sqlite3 .backup`, rsyncs everything except the live database file in phase 1, then transfers the snapshot atomically as `zotero.sqlite.new` and renames it into place via an SSH rename command. A `.last-sync` watermark is written on success.

**Mode B — Nextcloud WebDAV**: attachments sync through Nextcloud on the server.
Only `zotero.sqlite` is rsynced. Set `SYNC_MODE=B` in the plist and
`ZOTERO_WEBDAV_LOCAL_PATH` in the container env. Modes A and B can coexist.

The MCP's existing SQLite shadow-copy mechanism (see `zotero_sqlite.py`)
handles the case where rsync runs while Zotero is open — it reads the last
clean copy transparently until the next successful sync.

**Mirror freshness:** `semantic_index_status` includes `mirror_last_sync_utc` and `mirror_age_seconds` when running against a mirrored Zotero directory. These fields are absent in local (non-mirrored) deployments.

### Authentication model

| Deployment mode | `MCP_API_KEY` | Who authenticates |
|---|---|---|
| Tailscale-only | empty | Tailscale network reachability |
| Public internet | non-empty string | `Authorization: Bearer <key>` on every request |

The auth logic lives in `src/academic_mcp/auth.py`.  When `MCP_API_KEY` is
unset, `wrap_app()` is a no-op.  When set, every HTTP request (SSE connect and
message POST) must carry a matching Bearer token.  Constant-time comparison
prevents timing side-channels.  The `/healthz` endpoint always bypasses auth
(Docker HEALTHCHECK needs it).

### Quick start

Prerequisites on the MacBook:
- Passwordless SSH key installed on the server (`ssh-copy-id`)
- Homebrew `rsync` (`brew install rsync`)

On the Linux server:
```bash
# 1. Prep directories
mkdir -p /home/YOURUSER/{zotero-mirror,academic-mcp-config,academic-mcp-cache}

# 2. Create /home/YOURUSER/academic-mcp-config/.env  (see deploy/docker-run-mcp.sh)

# 3. Build image (ARM64 only)
cd /opt/academic-mcp
docker build -f docker/Dockerfile -t academic-mcp:latest .

# 4. Run
bash deploy/docker-run-mcp.sh

# 5. Verify
docker exec academic_mcp curl -s http://127.0.0.1:8765/healthz
```

On the MacBook:
```bash
# Install rsync script and launchd agent
cp deploy/macbook/zotero-sync.sh ~/Library/Scripts/zotero-sync.sh
chmod +x ~/Library/Scripts/zotero-sync.sh
# Edit deploy/macbook/com.example.zotero-sync.plist (set YOURUSER, YOURSERVER)
cp deploy/macbook/com.example.zotero-sync.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.example.zotero-sync.plist
```

See `deploy/README.md` for the full step-by-step bootstrap sequence.

### Host requirements

For the background semantic sync to complete cleanly on a self-hosted box:

- **RAM:** plan for ~2–3 GB resident for the MCP process during sync (bi-encoder
  + chroma + embedding batches). With `RERANKER_PRIMARY=local`, add ~2 GB
  more for the cross-encoder.
- **Swap:** keep at least 8 GiB free swap. The sync allocates bursty working
  sets that briefly spike well above steady state; without swap headroom on a
  contended host the kernel will OOM-kill the Python process. If you see
  silent container restarts (exit 0, `docker inspect ... OOMKilled=false`),
  check `dmesg | grep -i oom`.
- **Swappiness:** `vm.swappiness=100` is appropriate on a memory-constrained
  host — it lets the kernel actually use swap before triggering OOM.
- **Container limits:** the example `docker-run-mcp.sh` sets `--memory 8g
  --memory-swap 16g`. If you use Docker Compose, the equivalent service-level
  keys are `mem_limit: 8g` and `memswap_limit: 16g`.
- **Disk:** the cache volume holds Chroma (~10–20 GB for a 10k-item library),
  PDFs, and downloaded HuggingFace models (~350 MB–2 GB depending on local
  reranker model). Plan ~30 GB.

### Caches and bind volumes

The container expects one cache volume mounted at `/var/cache/academic-mcp`.
Subdirectories are created on first run:

| Path | Purpose | Approx. size |
|---|---|---|
| `chroma/` | semantic index (ChromaDB) | 10–20 GB |
| `pdfs/` | downloaded PDF cache | grows over time |
| `articles/` | article JSON cache | small |
| `hf/` | HuggingFace model cache (`HF_HOME` is set here) — only populated when local reranker is used | ~2 GB if used |
| `zotero-shadow.sqlite` | shadow copy of the Zotero SQLite mirror | ~tens of MB |

Models download lazily on first use, not at image build time, and persist in
`hf/` across container recreations.

### Client configuration

**Claude Desktop** — replace the stdio entry with an SSE URL:

```json
{
  "mcpServers": {
    "academic": {
      "url": "https://mcp.YOUR-TAILNET.ts.net/sse",
      "transport": "sse"
    }
  }
}
```

**Claude mobile** — Settings → MCP Connectors → Add remote server. Paste the
Tailscale URL. Add Bearer token if using the public hostname.

### Files added by this feature

| File | Purpose |
|---|---|
| `src/academic_mcp/auth.py` | API-key middleware |
| `docker/Dockerfile` | ARM64 image definition |
| `docker/entrypoint.sh` | Container startup script |
| `docker/healthcheck.py` | Docker HEALTHCHECK probe |
| `docker/README.md` | Container operational notes |
| `deploy/docker-run-mcp.sh` | Canonical `docker run` for MCP container |
| `deploy/docker-run-scrapling.sh` | Canonical `docker run` for Scrapling sidecar |
| `deploy/cosmos-routes.md` → `deploy/reverse-proxy.md` | Reverse-proxy config (generic + Cosmos example) |
| `deploy/macbook/zotero-sync.sh` | rsync script invoked by launchd (debounce + SQLite snapshot + atomic transfer + watermark) |
| `deploy/macbook/com.example.zotero-sync.plist` | launchd agent (WatchPaths event-driven + 30-min fallback) |
| `deploy/README.md` | Full deployment walkthrough |
