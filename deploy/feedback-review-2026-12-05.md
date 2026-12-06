# Live feedback review — 5 December 2026

Reviewed the running `academic_mcp` container on the server, its persistent
feedback inbox, recent service warnings, acquisition queue, and selected cached
texts. Changes are in this checkout; the running service and feedback statuses
were not changed.

## Findings and changes

- `fb_65c5ca690182`: saving no-DOI items now recognizes Zotero-native
  `conferencePaper` and `journalArticle` types as well as OpenAlex and Crossref
  types. Their venues use the appropriate fields. Generic documents retain a
  supplied venue in `extra` instead of sending unsupported fields. Metadata
  enrichment falls back to DataCite when Crossref fails. Saving also accepts a
  configured Web API backend without requiring the desktop API.
- `fb_7b76b1e90b28`: cover-sheet warnings now trigger OCR even for short scans
  that exceeded the sparse-text threshold. Sparse Zotero text routes back
  through the PDF pipeline; cached PDF page requests extract the requested
  pages and can OCR them. Older sparse caches get one attempt under the new
  OCR rule. Page subsets do not overwrite full-document caches. OCR errors
  remain visible and do not permanently mark the cache as checked.
- `fb_44a563241c27`: an explicit conflicting DOI in publisher page metadata or
  an opening DOI line/publisher footer overrides a title match, including PDF
  title metadata. Reference sections are excluded from this heuristic. Older
  verified caches revalidate with the new rule. User-owned attachments remain
  available with an uncertainty warning that includes the conflicting DOI;
  wrong web downloads and auto-imported copies are rejected. Background Zotero
  PDF extraction applies the DOI check too.
- The same report's queue issue was traced to job
  `d9f90f8619905907274bb8ea`, paused with `needs_login` on `imac` since early
  November. Its heartbeat is current, but the paused job intentionally blocks
  subsequent acquisitions and was hidden beyond the latest 30 jobs. Status
  now includes `blocked_by`, state counts, and recovery instructions regardless
  of pagination. Expired claimed jobs get a fresh lease even when the same
  worker reconnects. The actual login pause was preserved.
- `fb_795437191bcb`: cache-hit imports now run after PDF-path backfill; cached
  metadata-only content can enqueue its citation in preview/sections modes.
  Responses expose a queued-import hint. The code already attempted imports
  for cached entries that had a PDF path; that behavior is retained.

## Verification

The full test suite passed: **476 passed, 3 skipped**. `git diff --check`
also passed. Tests ran with automatic Zotero imports disabled.

Regression cases cover the reported book-review collision, old cache
revalidation, native Zotero types/venue fields, DataCite fallback, Web API-only
saving, short JSTOR scan detection, OCR of page ranges, cache-hit imports, and
an acquisition blocker older than the visible jobs page.

Read-only checks using cached text copied from the server reject both
`10.2307/837500` and `10.2307/2606571`: their retrieved document declares
`10.1017/S0008197300006632`. The live metadata lookup for
`10.48550/arXiv.1702.06820` resolves through DataCite to *EOMM: An Engagement
Optimized Matchmaking Framework* (2017), mapped to a preprint.

DataCite API mapping follows its [single DOI response documentation](https://support.datacite.org/docs/how-do-i-query-the-rest-api-and-whats-in-the-response).

## Remaining work and limits

The `imac` worker needs institutional sign-in, or an explicit cancellation of
its paused job, to release the live queue. These local changes require a normal
release/deployment before users benefit; feedback items remain open until then.

Publisher/arXiv DOI-version linking and an explicit `attach_pdf` save option
are not implemented. Cached text without an available PDF can only enqueue
metadata; that does not imply a PDF attachment succeeded. OCR still requires
Tesseract language data and respects page/time limits. DOI conflict detection
uses explicit opening identity evidence; it is not a general journal-running-
head classifier and cannot prove every shared-title review's identity.
