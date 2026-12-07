"""Business logic for fetch_fulltext (PDF / HTML article retrieval).

Contains:
- Per-DOI async locking primitives
- Formatting helpers (_apply_mode_filter, etc.)
- fetch_article(args) — the full retrieval pipeline
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import re
from pathlib import Path

import httpx

from .types import ArticleId, FetchedArticle, FetchMode, PreviewChunk, Section

from .. import (
    apis,
    content_extractor,
    core_api,
    fallback_service,
    identity,
    pdf_extractor,
    pdf_work,
    pdf_fetcher,
    text_cache,
    web_search,
    zotero,
    zotero_import,
    zotero_sqlite,
)
from ..config import config

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Per-DOI async lock for concurrent fetch protection
# ---------------------------------------------------------------------------

# Per-DOI locks to prevent concurrent fetches for the same paper.
# The lock ensures that if two calls request the same uncached DOI
# simultaneously, the second waits for the first to finish fetching
# and then reads from cache.
_doi_locks: dict[str, asyncio.Lock] = {}
_doi_locks_lock = asyncio.Lock()  # protects the dict itself


async def _get_doi_lock(doi: str) -> asyncio.Lock:
    """Get or create an async lock for a specific DOI."""
    async with _doi_locks_lock:
        if doi not in _doi_locks:
            _doi_locks[doi] = asyncio.Lock()
        return _doi_locks[doi]


# ---------------------------------------------------------------------------
# Identity gate
# ---------------------------------------------------------------------------
#
# Each fetch carries the bibliographic record it is trying to satisfy.  Every
# tier hands its text to the gate before caching: text that is a different
# work is rejected (and the next tier tried), never returned or cached under
# the requested identifier, and never written to Zotero.

class _FetchContext:
    def __init__(self) -> None:
        self.expected: dict = {}
        self.rejections: list[dict] = []
        # Zotero attachments created by this server's auto-import are subject
        # to the same rejection rule as web sources.
        self.zotero_untrusted = False
        # Fallback-service files already tried in this request (MD5s), and
        # the service's last refusal, for the failure message.
        self.fallback_tried: set[str] = set()
        self.fallback_error = ""


_ctx: contextvars.ContextVar[_FetchContext | None] = contextvars.ContextVar(
    "academic_fetch_ctx", default=None
)


def _current_ctx() -> _FetchContext:
    ctx = _ctx.get()
    if ctx is None:
        ctx = _FetchContext()
        _ctx.set(ctx)
    return ctx


def _set_expected(meta: dict | None) -> None:
    """Record the requested work's title/authors (first non-empty wins per field)."""
    if not meta:
        return
    ctx = _current_ctx()
    for key in ("title", "authors", "year", "venue", "doi"):
        value = meta.get(key)
        if value and not ctx.expected.get(key):
            ctx.expected[key] = value
    # Keep every title the record is known by (library vs published title).
    titles = ctx.expected.setdefault("titles", [])
    for title in [meta.get("title"), *(meta.get("titles") or [])]:
        if title and title not in titles:
            titles.append(title)


def _zotero_expected(zot_result: dict) -> dict:
    meta = zot_result.get("metadata") or {}
    creators = meta.get("creators") or []
    return {
        "title": meta.get("title") or "",
        "authors": [c.get("lastName") or c.get("name") or c.get("firstName") or ""
                    for c in creators if isinstance(c, dict)],
        "year": str(meta.get("date") or "")[:4],
        "venue": meta.get("publicationTitle") or "",
    }


def _is_zotero_source(source: str) -> bool:
    return (source or "").lower().startswith(("zotero_", "sqlite_"))


# "fallback": the Mapping DB matches identifiers, not editions or scans.
_SEARCH_DERIVED_SOURCES = (
    "web_search", "core.ac.uk", "core_source_url", "heinonline", "primo_free", "fallback",
)


_HTML_SOURCES = ("html_extraction", "desktop_browser_html", "ssrn_cookies_html")


def _is_html_source(source: str) -> bool:
    return (source or "").lower().startswith(_HTML_SOURCES)


def _soften_for_library(check, source: str, untrusted: bool):
    """The user's own attachment is never rejected; flag it gently instead.

    Item titles in a personal library are often informal ('DFA proposal'),
    and encyclopedia or proceedings PDFs hold many works, so a missing title
    is a prompt to check, not proof of a wrong file.
    """
    if check.rejected and _is_zotero_source(source) and not untrusted:
        return identity.IdentityCheck(
            identity.UNCERTAIN,
            f"{check.reason}; check the attachment if this is not the work",
            check.expected_title, check.found_title,
        )
    return check


def _gate(
    text: str, source: str, *, pdf_title: str = "", pages: int | None = None,
    page_title: str = "", page_doi: str = "", requested_doi: str = "",
):
    """Check identity and quality. Returns (check, warnings, rejected)."""
    ctx = _current_ctx()
    if (
        page_doi and requested_doi and _is_real_doi(requested_doi)
        and zotero._normalize_doi(page_doi) == zotero._normalize_doi(requested_doi)
    ):
        check = identity.IdentityCheck(
            identity.PASS, "publisher page declares this DOI",
            str(ctx.expected.get("title") or ""), page_title[:200],
        )
    else:
        check = identity.check_identity_any(
            text, ctx.expected.get("titles") or [ctx.expected.get("title") or ""],
            ctx.expected.get("authors"),
            pdf_title=pdf_title, page_title=page_title, html=_is_html_source(source),
            expected_doi=requested_doi or str(ctx.expected.get("doi") or ""), page_doi=page_doi,
        )
    warnings = identity.assess_content(text, pages=pages)
    rejected = check.rejected and (not _is_zotero_source(source) or ctx.zotero_untrusted)
    if not rejected:
        check = _soften_for_library(check, source, ctx.zotero_untrusted)
    # Search-derived hits (title queries against search engines, CORE,
    # HeinOnline) and attachments auto-imported from such downloads are only
    # candidates: they must positively match.
    if (
        not rejected
        and check.status != identity.PASS
        and (
            (source or "").lower().startswith(_SEARCH_DERIVED_SOURCES)
            or (_is_zotero_source(source) and ctx.zotero_untrusted)
        )
        and ctx.expected.get("title")
    ):
        rejected = True
        check = identity.IdentityCheck(
            identity.MISMATCH, f"search result not confirmed as the requested work ({check.reason})",
            check.expected_title, check.found_title,
        )
    if check.rejected:
        logger.warning(
            "Identity %s from %s: expected %r, found %r (%s)%s",
            check.status, source, check.expected_title[:80], check.found_title[:80],
            check.reason, " — rejected" if rejected else " — kept (user's Zotero copy)",
        )
    if rejected:
        ctx.rejections.append({
            "source": source,
            "found_title": check.found_title,
            "reason": check.reason,
        })
    return check, warnings, rejected


def _provenance_metadata(base: dict | None, check, warnings: list[str]) -> dict:
    """Citation metadata for a cache entry: the requested record, not the PDF's own fields."""
    ctx = _current_ctx()
    meta = dict(base or {})
    if not check.rejected:
        for key, value in ctx.expected.items():
            if value and key != "titles":
                meta[key] = value
    meta["identity_version"] = 2
    meta["identity"] = check.to_dict()
    meta["content_warnings"] = list(warnings)
    return meta


def _is_real_doi(doi: str | None) -> bool:
    return bool(doi) and not doi.startswith(("zotero:", "url:")) and doi.startswith("10.")


async def _expected_for(doi: str | None, zotero_key: str | None = None) -> dict:
    """Bibliographic record for an identifier: Zotero first, then Crossref, then S2."""
    try:
        item = None
        if zotero_key and zotero_sqlite.sqlite_config.available:
            item = await zotero_sqlite.search_by_key(zotero_key)
        elif _is_real_doi(doi) and zotero_sqlite.sqlite_config.available:
            item = await zotero_sqlite.search_by_doi(doi)
        if item and item.title:
            return {
                "title": item.title,
                "authors": [c.lastName or c.firstName for c in item.creators],
                "year": (item.date or "")[:4],
            }
    except Exception as exc:
        logger.debug("Zotero metadata lookup failed for %s: %s", doi or zotero_key, exc)
    if not _is_real_doi(doi):
        return {}
    try:
        work = await apis.crossref_work(doi)
        if work and work.get("title"):
            title = work["title"][0] if isinstance(work["title"], list) else work["title"]
            subtitle = (work.get("subtitle") or [""])[0] if isinstance(work.get("subtitle"), list) else ""
            if subtitle and subtitle.lower() not in title.lower():
                title = f"{title}: {subtitle}"
            return {
                "title": title,
                "authors": [a.get("family") or a.get("name") or "" for a in work.get("author") or []],
            }
    except Exception as exc:
        logger.debug("Crossref metadata lookup failed for %s: %s", doi, exc)
    try:
        paper = await apis.s2_paper(f"DOI:{doi}")
        if paper and paper.get("title"):
            return {
                "title": paper["title"],
                "authors": [a.get("name", "") for a in paper.get("authors") or []],
            }
    except Exception as exc:
        logger.debug("S2 metadata lookup failed for %s: %s", doi, exc)
    return {}


def _needs_revalidation(cached: "text_cache.CachedArticle") -> bool:
    """Entries without a verdict, or with one a newer rule may overturn."""
    meta = cached.metadata if isinstance(cached.metadata, dict) else {}
    verdict = meta.get("identity")
    if meta.get("identity_version", 0) < 2:
        return True
    if not isinstance(verdict, dict):
        return True
    status = verdict.get("status")
    source = (cached.source or "").lower()
    if source.startswith(_SEARCH_DERIVED_SOURCES) and status != identity.PASS:
        return True
    if _is_zotero_source(source) and not meta.get("auto_import_checked_v2") and status != identity.PASS:
        # Library copies are rechecked once in case the attachment is one
        # this server auto-imported (then it is treated as a web download).
        return True
    return False


async def _is_auto_imported(doi: str | None, zotero_key: str | None) -> bool:
    """Whether the library item behind *doi*/*zotero_key* was created by auto-import."""
    try:
        item = None
        if zotero_key:
            item = (await zotero_sqlite.search_by_keys([zotero_key])).get(zotero_key)
        elif _is_real_doi(doi):
            item = await zotero_sqlite.search_by_doi(doi)
            if item is None:
                from .. import zotero_catalog
                keys = zotero_catalog.find_keys(dois=[doi])
                if keys:
                    item = (await zotero_sqlite.search_by_keys(keys[:1])).get(keys[0])
        return bool(item and "auto-imported" in (item.tags or []))
    except Exception as exc:
        logger.debug("Auto-import tag lookup failed for %s: %s", doi or zotero_key, exc)
        return False


async def _same_work(title: str | None, doi: str, strict: bool = False) -> bool:
    """Whether *doi* is registered under (a variant of) *title*.

    By default an unclear comparison counts as the same work (the DOI came
    from the work's own record). With *strict* — for a DOI found by title
    search — only a positive title match does: "The Lost World of
    Administrative Law" was once remapped to "Citation networks in
    administrative law books ...", and the publisher page then vouched for
    its own DOI.
    """
    if not title:
        return not strict
    titles = await _published_titles(doi)
    if not titles:
        return not strict
    verdicts = [identity._compare_titles(title, t) for t in titles]
    if any(v and v[0] == identity.PASS for v in verdicts):
        return True
    if strict:
        logger.warning("Not following %s: registered as %r, not clearly %r", doi, titles[0][:80], title[:80])
        return False
    if any(v and v[0] == identity.MISMATCH for v in verdicts):
        logger.warning("Not following %s: registered as %r, not %r", doi, titles[0][:80], title[:80])
        return False
    return True


def _surname(name: str) -> str:
    """Folded surname from "Last, First" or "First Last"."""
    name = (name or "").strip()
    last = name.split(",")[0] if "," in name else (name.split() or [""])[-1]
    return identity._fold(last).strip()


async def _ssrn_primo_matches(title: str, ssrn_doi: str) -> list[dict]:
    """Primo records for an SSRN paper: same title, and no conflicting authors.

    Fetching from SSRN itself almost never works, but the library catalogue
    often holds the published version (journal, volume, first page, DOI,
    the databases indexing it) and sometimes a free repository copy. Each
    record gets ``author_match``: True when a surname agrees with OpenAlex's
    authors for the SSRN DOI (records whose authors all differ are dropped).
    """
    try:
        records = await apis.primo_title_records(title)
    except Exception as exc:
        logger.debug("Primo title lookup failed for %s: %s", ssrn_doi, exc)
        return []
    if not records:
        return []
    surnames: set[str] = set()
    try:
        work = await apis.openalex_work(ssrn_doi)
        surnames = {_surname((a.get("author") or {}).get("display_name") or "")
                    for a in (work or {}).get("authorships") or []} - {""}
    except Exception as exc:
        logger.debug("OpenAlex authors for %s unavailable: %s", ssrn_doi, exc)
    matches = []
    for rec in records:
        verdict = identity._compare_titles(title, rec.get("title") or "")
        if not verdict or verdict[0] != identity.PASS:
            continue
        theirs = {_surname(a) for a in rec.get("authors") or []} - {""}
        if surnames and theirs and not (surnames & theirs):
            continue
        matches.append({**rec, "author_match": bool(surnames & theirs)})
    return matches


_SMALL_WORDS = {"of", "and", "the", "for", "on", "in", "at", "to", "a", "an", "de", "du", "la", "le", "des", "und"}


def _journal_case(name: str) -> str:
    """Catalogue journal names ("TEXAS LAW REVIEW", "The Yale law journal") in title case."""
    shouting = name.isupper()
    out = []
    for i, w in enumerate(name.split()):
        low = w.lower()
        if i and low in _SMALL_WORDS:
            out.append(low)
        elif w.islower() or shouting:
            out.append(low[:1].upper() + low[1:])
        else:
            out.append(w)  # mixed case or an acronym ("UCLA", "I.CON")
    return " ".join(out)


def _published_in(matches: list[dict]) -> str:
    """'Texas Law Review 92, 1137 (2014)' from the best-described Primo match."""
    for rec in sorted(matches, key=lambda r: (not r.get("author_match"), not r.get("volume"))):
        journal = (rec.get("journal") or "").strip()
        if not journal or "ssrn" in journal.lower():
            continue
        journal = _journal_case(journal)
        cite = journal
        if rec.get("volume"):
            cite += f" {rec['volume']}"
            if rec.get("spage"):
                cite += f", {rec['spage']}"
        if rec.get("year"):
            cite += f" ({rec['year']})"
        if rec.get("doi"):
            cite += f", doi:{rec['doi']}"
        return cite
    return ""


def _ssrn_law_reason(oa_paper: dict | None, matches: list[dict]) -> str:
    """Why an SSRN paper looks like legal scholarship, or "".

    SSRN's "Published in" line rarely reaches OpenAlex, so three records are
    read: OpenAlex's topic (Law subfield 3308), the journal names of its other
    locations, and the matched Primo records (the databases holding them, e.g.
    "HeinOnline Law Journal Library", and their journal).
    """
    topic = ((oa_paper or {}).get("primary_topic") or {}).get("subfield") or {}
    if str(topic.get("id") or "").rstrip("/").endswith("/" + apis.OPENALEX_LAW_SUBFIELD):
        return "OpenAlex classifies it under Law"
    for loc in (oa_paper or {}).get("locations") or []:
        name = ((loc or {}).get("source") or {}).get("display_name") or ""
        if name and web_search._looks_like_law_review({"venue": name}):
            return f"also published in {name}"
    for rec in matches:
        if any("heinonline" in s.lower() for s in rec.get("sources") or []):
            return f"Primo lists it in HeinOnline ({rec.get('journal') or 'law journal'})"
        if rec.get("journal") and web_search._looks_like_law_review({"venue": rec["journal"]}):
            return f"Primo has it in {rec['journal']}"
    return ""

async def _published_titles(doi: str) -> list[str]:
    try:
        work = await apis.crossref_work(doi)
    except Exception:
        return []
    titles = list((work or {}).get("title") or [])
    subtitle = ((work or {}).get("subtitle") or [""])[0]
    if titles and subtitle:
        titles.append(f"{titles[0]}: {subtitle}")
    return [t for t in titles if t]


_TRUNCATION_MARKER = "[... TRUNCATED — full text exceeds context limit ...]"


_OCR_CANDIDATE_WARNINGS = ("no_text_layer", "cover_sheet_only", "very_short", "garbled_text")


def _needs_ocr_retry(cached: "text_cache.CachedArticle") -> bool:
    """A PDF entry extracted before OCR existed whose text is missing or scrambled."""
    meta = cached.metadata or {}
    if (meta.get("ocr_checked") and meta.get("ocr_version", 0) >= 2) or not cached.pdf_path or not Path(cached.pdf_path).exists():
        return False
    if not str(cached.pdf_path).lower().endswith(".pdf"):
        return False
    from .. import pdf_extractor
    if not pdf_extractor.ocr_available():
        return False
    warnings = meta.get("content_warnings")
    if warnings is None:
        warnings = identity.assess_content(cached.text or "", pages=meta.get("pages"))
    return any(str(w).startswith(_OCR_CANDIDATE_WARNINGS) for w in warnings)


def _looks_truncated(cached: "text_cache.CachedArticle") -> bool:
    """Extractions cut at the old 100k response limit, before EXTRACT_MAX_CHARS.

    Font-analysis extractions appended a marker; Markdown extractions were
    cut silently at exactly the limit.
    """
    if not cached.pdf_path or not Path(cached.pdf_path).exists():
        return False
    if (cached.metadata or {}).get("full_extraction"):
        return False
    text = cached.text or ""
    return _TRUNCATION_MARKER in text[-200:] or len(text) == config.max_context_length


async def _revalidate_cached(
    cached: "text_cache.CachedArticle", doi: str, zotero_key: str | None,
) -> "text_cache.CachedArticle | None":
    """Verify a cache entry written before identity checks existed.

    Returns the (annotated) entry, or None when it holds a different work, in
    which case it is deleted so the normal pipeline fetches the right one.
    Zotero-sourced entries are annotated but kept: the attachment is the
    user's own file and the response shows the warning.
    """
    meta = cached.metadata if isinstance(cached.metadata, dict) else {}
    attachment = meta.get("attachment_key") or meta.get("zotero_attachment_key")
    if attachment and _is_zotero_source(cached.source):
        from .. import zotero_catalog
        if attachment in await asyncio.to_thread(zotero_catalog.trashed_keys, [attachment]):
            # The user removed this file from the library (often because it
            # was the wrong paper); its text must not outlive it.
            logger.info("Purging cached %s: attachment %s was trashed in Zotero", doi, attachment)
            text_cache.delete_cached(doi)
            return None
    if not _needs_revalidation(cached):
        return cached
    expected = await _expected_for(doi, zotero_key)
    if not expected.get("title"):
        return cached
    kwargs = {"pdf_title": str(meta.get("pdf_title") or ""), "html": _is_html_source(cached.source),
              "expected_doi": doi if _is_real_doi(doi) else ""}
    check = identity.check_identity(cached.text, expected["title"], expected.get("authors"), **kwargs)
    if check.status != identity.PASS and _is_real_doi(doi):
        # The library may hold a preprint title for a published DOI.
        published = await _published_titles(doi)
        if published:
            check = identity.check_identity_any(
                cached.text, [expected["title"], *published], expected.get("authors"), **kwargs)
    auto_imported = False
    if check.status != identity.PASS and _is_zotero_source(cached.source):
        # The cache records which library item supplied the text; a DOI
        # lookup could land on a duplicate item instead.
        auto_imported = await _is_auto_imported(doi, meta.get("zotero_key") or zotero_key)
        if auto_imported and not check.rejected:
            check = identity.IdentityCheck(
                identity.MISMATCH,
                f"auto-imported attachment not confirmed as the requested work ({check.reason})",
                check.expected_title, check.found_title,
            )
    check = _soften_for_library(check, cached.source, auto_imported)
    if (
        check.status != identity.PASS
        and not check.rejected
        and (cached.source or "").lower().startswith(_SEARCH_DERIVED_SOURCES)
    ):
        # Same standard as a live fetch: a search hit must positively match.
        check = identity.IdentityCheck(
            identity.MISMATCH, f"search result not confirmed as the requested work ({check.reason})",
            check.expected_title, check.found_title,
        )
    if check.rejected and (auto_imported or not _is_zotero_source(cached.source)):
        logger.warning(
            "Purging cached %s for %s: expected %r, found %r (%s)",
            cached.source, doi, check.expected_title[:80], check.found_title[:80], check.reason,
        )
        text_cache.delete_cached(doi)
        if cached.pdf_path:
            _discard_rejected_pdf(Path(cached.pdf_path))
        _current_ctx().rejections.append({
            "source": f"{cached.source} (cached)",
            "found_title": check.found_title,
            "reason": check.reason,
        })
        return None
    meta = dict(meta)
    if not check.rejected:
        for key, value in expected.items():
            if value and key in ("title", "authors", "year"):
                meta[key] = value
    meta["identity_version"] = 2
    meta["identity"] = check.to_dict()
    meta["content_warnings"] = identity.assess_content(cached.text, pages=meta.get("pages"))
    if _is_zotero_source(cached.source):
        meta["auto_import_checked_v2"] = True
    return text_cache.put_cached(
        cached.doi, cached.text, cached.source,
        sections=cached.sections,
        section_detection=cached.section_detection,
        word_count=cached.word_count,
        metadata=meta,
        pdf_path=cached.pdf_path,
        html_path=cached.html_path,
    )


def _discard_rejected_pdf(pdf_source) -> None:
    """Remove a downloaded wrong document so URL-keyed PDF caching cannot revive it."""
    if not isinstance(pdf_source, Path):
        return
    try:
        if pdf_source.resolve().parent == config.pdf_cache_dir.resolve():
            pdf_source.unlink(missing_ok=True)
    except OSError:
        pass


def _accept_text(
    doi: str,
    raw_text: str,
    source: str,
    *,
    sections: list,
    section_detection: str,
    word_count: int | None = None,
    metadata: dict | None = None,
    pdf_path: str | None = None,
    page_title: str = "",
    page_doi: str = "",
    gate_doi: str | None = None,
    extra_warnings: list[str] | None = None,
) -> "text_cache.CachedArticle | None":
    """Gate extracted (non-PDF) text and cache it, or return None when rejected.

    *gate_doi* overrides the DOI the text is checked against (the cache key
    may be a synthetic ``zotero:``/``url:``/``isbn:`` key, or a whole book
    stored for one of its chapters).
    """
    check, warnings, rejected = _gate(
        raw_text, source, page_title=page_title, page_doi=page_doi,
        requested_doi=gate_doi if gate_doi is not None else (doi if _is_real_doi(doi) else ""),
    )
    if rejected:
        return None
    warnings = list(warnings) + list(extra_warnings or [])
    return text_cache.put_cached(
        doi, raw_text, source,
        sections=sections,
        section_detection=section_detection,
        word_count=word_count or len(raw_text.split()),
        metadata=_provenance_metadata(metadata, check, warnings),
        pdf_path=pdf_path,
    )


# ---------------------------------------------------------------------------
# Landing-page extraction helper
# ---------------------------------------------------------------------------

async def _extract_from_landing_page(
    url: str,
    use_proxy: bool,
    expected_doi: str | None = None,
) -> dict | None:
    """Fetch a landing-page URL via stealth browser and extract content.

    Shared by both the DOI landing-page tier (pass *expected_doi* for the
    publisher-redirect mismatch guard) and the URL-driven tier (no expected_doi).

    Returns a dict with keys ``text``, ``source``, ``pdf_path``,
    ``sections``, ``section_detection``, ``word_count`` on success,
    or ``None`` on failure.  Exactly one of *text* or *pdf_path* is non-None.
    """
    if not config.use_stealth_browser:
        return None

    scrapling_path, html, final_url = await pdf_fetcher.fetch_with_scrapling(url, use_proxy=use_proxy)
    effective_url = final_url or url

    if scrapling_path:
        return {
            "text": None, "source": "scrapling_direct_pdf",
            "pdf_path": scrapling_path,
            "sections": None, "section_detection": None, "word_count": None,
        }

    if not html:
        return None

    meta = content_extractor.extract_citation_meta(html, effective_url)

    # DOI mismatch guard: some publisher resolvers redirect to a different
    # article on lookup failure.  Only applied when caller supplies expected_doi.
    if expected_doi:
        citation_doi = meta.get("citation_doi", "")
        if citation_doi and zotero._normalize_doi(citation_doi) != zotero._normalize_doi(expected_doi):
            logger.warning(
                "DOI mismatch: requested %s, page reports %s — discarding HTML",
                expected_doi, citation_doi,
            )
            return None

    citation_pdf = meta.get("citation_pdf_url", "")
    if citation_pdf:
        logger.info("Found citation_pdf_url: %s", citation_pdf)
        # The publisher's PDF is preferred to the page text even when the
        # page carries the full article: it has page numbers for pinpoint
        # citation and can be attached in Zotero. Publishers behind bot
        # walls need the browser; the page text remains the fallback.
        path, how = await pdf_fetcher.fetch_pdf_url(citation_pdf, use_proxy=use_proxy)
        if path:
            return {
                "text": None, "source": f"citation_pdf_url ({how})",
                "pdf_path": path,
                "sections": None, "section_detection": None, "word_count": None,
            }

    # Repository item pages (DSpace handles, EPrints) link their files
    # rather than embedding the text; follow those links.
    for candidate in pdf_fetcher.repository_pdf_urls(html, effective_url, citation_pdf)[:4]:
        if candidate == citation_pdf:
            continue
        path = await pdf_fetcher.fetch_direct(candidate)
        if path:
            logger.info("Repository file for %s: %s", effective_url, candidate)
            return {
                "text": None, "source": "repository_bitstream",
                "pdf_path": path,
                "sections": None, "section_detection": None, "word_count": None,
            }

    # Trafilatura HTML extraction.
    extraction = await content_extractor.extract_article_with_sections(html, effective_url)
    if extraction:
        raw_text = extraction["text"]
        sections = extraction["sections"] or content_extractor.detect_sections_from_text(raw_text)
        section_det = extraction["section_detection"] if extraction["sections"] else "text_heuristic"
        return {
            "text": raw_text,
            "source": f"html_extraction ({extraction['source']})",
            "pdf_path": None,
            "sections": sections,
            "section_detection": section_det,
            "word_count": extraction["word_count"],
            "page_title": meta.get("citation_title", ""),
            "page_doi": meta.get("citation_doi", ""),
        }

    # Last-resort PDF link scan from HTML.
    pdf_link = pdf_fetcher._extract_pdf_link_from_html(html, effective_url)
    if pdf_link and pdf_link != citation_pdf:
        logger.info("Trying PDF link found in HTML: %s", pdf_link)
        path = await pdf_fetcher.fetch_direct(pdf_link)
        if not path and use_proxy:
            path = await pdf_fetcher.fetch_proxied(pdf_link)
        if path:
            return {
                "text": None, "source": "html_pdf_link",
                "pdf_path": path,
                "sections": None, "section_detection": None, "word_count": None,
            }

    # Publishers behind bot walls (T&F, OUP, Wiley, Springer) refuse plain
    # HTTP even through the proxy; a proxied browser session gets the PDF.
    if pdf_link and pdf_link != citation_pdf:
        path = await pdf_fetcher.fetch_pdf_in_browser(pdf_link, use_proxy=use_proxy)
        if path:
            return {
                "text": None,
                "source": "html_pdf_link (browser)",
                "pdf_path": path,
                "sections": None, "section_detection": None, "word_count": None,
            }

    return None


# ---------------------------------------------------------------------------
# Section / mode helpers
# ---------------------------------------------------------------------------

def _fuzzy_match_section(query: str, sections: list[dict]) -> dict | None:
    """Return the best section match for *query* against section titles.

    Tries exact match, then substring (query in title), then reverse
    substring (title in query), to handle queries like "methods" matching
    "Materials and Methods".
    """
    q = query.lower().strip()
    for sec in sections:
        if sec["title"].lower().strip() == q:
            return sec
    for sec in sections:
        if q in sec["title"].lower():
            return sec
    for sec in sections:
        if sec["title"].lower() in q:
            return sec
    return None


async def _backfill_zotero_pdf_path(
    doi: str | None, zotero_key: str | None,
) -> str | None:
    """Try to find the local Zotero PDF path for an article without one cached.

    Tries both lookup paths in order: by zotero_key (most reliable), then
    by doi (fallback when only the DOI is known or short-DOI resolution
    drifted from the SQLite-stored DOI).  Returns the first path that
    points to an existing file.  Best-effort — never raises.
    """
    candidates: list[tuple[str, str]] = []
    if zotero_key:
        candidates.append(("by_key", zotero_key))
    if doi and not doi.startswith(("zotero:", "url:")):
        candidates.append(("by_doi", doi))
    for kind, value in candidates:
        try:
            if kind == "by_key":
                zr = await zotero.get_paper_from_zotero_by_key(value)
            else:
                zr = await zotero.get_paper_from_zotero(value)
            if not zr:
                continue
            pdf = zr.get("pdf_path")
            if pdf and Path(str(pdf)).exists():
                return str(pdf)
        except Exception as exc:
            logger.debug("PDF backfill via %s=%r failed: %s", kind, value, exc)
    return None


def _cached_article_result(
    cached: "text_cache.CachedArticle",
    text: str,
    *,
    error: str | None = None,
    truncated: bool = False,
    pdf_path: str | None = None,
    html_path: str | None = None,
) -> FetchedArticle:
    # Cached fields may be missing on test mocks; coerce to str|None defensively.
    _c_pdf = getattr(cached, "pdf_path", None)
    _c_html = getattr(cached, "html_path", None)
    _meta = cached.metadata if isinstance(getattr(cached, "metadata", None), dict) else {}
    _identity = _meta.get("identity") if isinstance(_meta.get("identity"), dict) else None
    _warnings = [w for w in (_meta.get("content_warnings") or []) if isinstance(w, str)]
    return FetchedArticle(
        identity=_identity,
        content_warnings=_warnings,
        doi=str(cached.doi or ""),
        text=text,
        source=str(cached.source or ""),
        sections=list(cached.sections or []),
        section_detection=str(cached.section_detection or "unknown"),
        word_count=int(cached.word_count or 0),
        metadata=dict(cached.metadata or {}),
        error=error,
        truncated=truncated,
        pdf_path=pdf_path or (_c_pdf if isinstance(_c_pdf, str) else None),
        html_path=html_path or (_c_html if isinstance(_c_html, str) else None),
        cache_key=text_cache._cache_key(str(cached.doi or "")),
    )


def _apply_mode_filter(
    cached: "text_cache.CachedArticle",
    mode: str,
    section_name: str | None,
    range_start: int | None,
    range_end: int | None,
) -> FetchedArticle:
    """Apply mode filter: populate structured fields, set fa.text to raw slice."""
    doi = cached.doi
    # HTML full text is a successful retrieval too. Save its citation even
    # when the publisher exposes no downloadable PDF; a later PDF fetch can
    # attach to this same record.
    if cached.source.startswith("html_extraction"):
        zotero_import.enqueue_zotero_import(doi, None, cached)

    if mode == "sections":
        structured_sections: list[Section] = []

        if not cached.sections:
            # Generate keyword skeleton as a last-resort navigation fallback
            skeleton = content_extractor.generate_keyword_skeleton(cached.text)
            if skeleton:
                cached = text_cache.put_cached(
                    cached.doi, cached.text, cached.source,
                    sections=skeleton,
                    section_detection="keyword_skeleton",
                    word_count=cached.word_count,
                    metadata=cached.metadata,
                    pdf_path=cached.pdf_path,
                    html_path=cached.html_path,
                )
                total = len(skeleton)
                for chunk in skeleton:
                    wc = chunk.get("word_count", 0)
                    start = chunk.get("start", 0)
                    end = chunk.get("end", 0)
                    n = chunk.get("chunk", 0)
                    structured_sections.append(Section(
                        title=f"[{n}/{total}]",
                        char_start=start,
                        char_end=end,
                        level=2,
                        keywords=chunk.get("keywords", []),
                        word_count=wc,
                        is_infill=True,
                    ))

        else:
            # Per-section TF-IDF keywords (structural sections only — infill gets
            # its own local keywords computed inside infill_keyword_chunks).
            sec_keywords = content_extractor.keywords_for_sections(
                cached.text, cached.sections
            )

            # Gap infill: insert keyword chunks into large uncovered spans.
            display_sections = content_extractor.infill_keyword_chunks(
                cached.text, cached.sections
            )

            # Build an index from section start offset → keyword list so we can
            # look up keywords quickly while iterating display_sections.
            kw_by_start: dict[int, list[str]] = {
                sec.get("start", 0): kw
                for sec, kw in zip(cached.sections, sec_keywords)
            }

            structural_idx = 0  # counter for non-infill sections only
            for entry in display_sections:
                wc = entry.get("word_count", 0)
                start = entry.get("start", 0)
                end = entry.get("end", 0)

                if entry.get("_infill"):
                    structured_sections.append(Section(
                        title=entry["title"],
                        char_start=start,
                        char_end=end,
                        level=3,
                        keywords=entry.get("keywords", []),
                        word_count=wc,
                        is_infill=True,
                    ))
                else:
                    kw_list = kw_by_start.get(start, [])
                    structured_sections.append(Section(
                        title=entry["title"],
                        char_start=start,
                        char_end=end,
                        level=entry.get("level", 2),
                        keywords=kw_list,
                        word_count=wc,
                        is_infill=False,
                    ))
                    structural_idx += 1

        fa = _cached_article_result(cached, "")
        fa.mode = FetchMode.sections
        fa.available_sections = structured_sections
        fa.text = ""
        return fa

    if mode == "section":
        if not section_name:
            _msg = "mode='section' requires the 'section' parameter with a heading name."
            fa = _cached_article_result(cached, _msg, error=_msg)
            fa.mode = FetchMode.section
            return fa
        if not cached.sections:
            _msg = (
                f"No sections detected for DOI: {doi}. "
                "Use mode='full' to read the entire text."
            )
            fa = _cached_article_result(cached, _msg, error=_msg)
            fa.mode = FetchMode.section
            return fa
        match = _fuzzy_match_section(section_name, cached.sections)
        if not match:
            available = "\n".join(
                f"  [{i}] {s['title']}" for i, s in enumerate(cached.sections[:20])
            )
            _msg = (
                f"Section '{section_name}' not found in DOI: {doi}\n\n"
                f"Available sections:\n{available}"
            )
            fa = _cached_article_result(cached, _msg, error=_msg)
            fa.mode = FetchMode.section
            fa.available_sections = [
                Section(
                    title=s["title"],
                    char_start=s.get("start", 0),
                    char_end=s.get("end", 0),
                    level=s.get("level", 2),
                    word_count=s.get("word_count", 0),
                )
                for s in cached.sections[:20]
            ]
            return fa
        end = match.get("end") or len(cached.text)
        section_text = cached.text[match["start"]:end]
        if len(section_text) > config.max_context_length:
            section_text = section_text[:config.max_context_length]
        fa = _cached_article_result(cached, section_text)
        fa.mode = FetchMode.section
        fa.matched_section = Section(
            title=match["title"],
            char_start=match["start"],
            char_end=end,
            level=match.get("level", 2),
            word_count=match.get("word_count", 0),
        )
        return fa

    if mode == "preview":
        preview_chunks: list[PreviewChunk] = []
        if not cached.sections:
            preview_chunks.append(PreviewChunk(
                section_title=None,
                text=cached.text[:2000],
                word_count_total=len(cached.text.split()),
                word_count_shown=len(cached.text[:2000].split()),
            ))
        else:
            abstract_sec = next(
                (s for s in cached.sections if "abstract" in s["title"].lower()), None
            )
            if abstract_sec:
                end = abstract_sec.get("end") or len(cached.text)
                abs_text = cached.text[abstract_sec["start"]:end]
                preview_chunks.append(PreviewChunk(
                    section_title=abstract_sec["title"],
                    text=abs_text,
                    word_count_total=len(abs_text.split()),
                    word_count_shown=len(abs_text.split()),
                ))
            else:
                first_start = cached.sections[0]["start"] if cached.sections else len(cached.text)
                if first_start > 0:
                    preamble = cached.text[:first_start]
                    preview_chunks.append(PreviewChunk(
                        section_title=None,
                        text=preamble,
                        word_count_total=len(preamble.split()),
                        word_count_shown=len(preamble.split()),
                    ))
            for sec in cached.sections:
                if sec == abstract_sec:
                    continue
                end = sec.get("end") or len(cached.text)
                section_text = cached.text[sec["start"]:end]
                words = section_text.split()
                preview_chunks.append(PreviewChunk(
                    section_title=sec["title"],
                    text=" ".join(words[:200]),
                    word_count_total=len(words),
                    word_count_shown=min(200, len(words)),
                ))
        fa = _cached_article_result(cached, "")
        fa.mode = FetchMode.preview
        fa.preview_chunks = preview_chunks
        fa.text = ""
        return fa

    if mode == "range":
        total = len(cached.text)
        start = max(0, range_start or 0)
        end = range_end or min(start + config.max_context_length, total)
        end = min(end, start + config.max_context_length)
        if start >= total or end <= start:
            _msg = (
                f"range_out_of_bounds: the cached text for {doi} has {total:,} characters "
                f"(source: {cached.source}); requested [{start:,}:{end:,}]. "
                "Offsets from a different source or an earlier extraction do not apply; "
                "use mode='sections' or search_in_article to get current offsets."
            )
            fa = _cached_article_result(cached, _msg, error=_msg)
            fa.mode = FetchMode.range
            return fa
        snippet = cached.text[start:end]
        fa = _cached_article_result(cached, snippet)
        fa.truncated = end < total
        fa.mode = FetchMode.range
        fa.range_chars = (start, end)
        fa.text = snippet
        return fa

    # mode == "full" (default)
    body_text = cached.text
    truncated = False
    header_len = len(
        f"Full text (cached) for DOI: {doi}\n"
        f"Source: {cached.source}\n"
        + "=" * 60 + "\n\n"
    )
    if header_len + len(body_text) > config.max_context_length:
        body_text = body_text[:config.max_context_length - header_len]
        truncated = True
    fa = _cached_article_result(cached, body_text, truncated=truncated)
    fa.mode = FetchMode.full
    fa.text = body_text
    return fa


# ---------------------------------------------------------------------------
# PDF extraction helpers
# ---------------------------------------------------------------------------

async def _cache_pdf_and_return(
    pdf_source: "Path | bytes",
    doi: str,
    source: str,
    pages_str: str | None,
    mode: str,
    section_name: str | None,
    range_start: int | None,
    range_end: int | None,
    gate_doi: str | None = None,
    extra_metadata: dict | None = None,
    extra_warnings: list[str] | None = None,
) -> FetchedArticle | None:
    """Extract PDF text, write to article cache, apply mode filter, and return.

    When *pages_str* is set we return a partial extraction and skip caching
    (partial text is not useful for section-based access).

    Returns None when the PDF is a different work from the one requested
    (see :func:`_gate`); callers then try their next source.
    """
    def _append_import_hint(fa: FetchedArticle) -> FetchedArticle:
        hint = zotero_import.get_auto_import_hint(doi)
        if not hint:
            return fa
        fa.auto_import_status = hint
        return fa

    if pages_str:
        parts = pages_str.split("-")
        start_page = int(parts[0])
        end_page = int(parts[1]) if len(parts) > 1 else start_page
        extracted = await pdf_work.extract(pdf_source, config.use_pymupdf4llm, pages_str)
        extracted_text = extracted["text"]
        warnings = identity.assess_content(extracted_text, pages=end_page - start_page + 1)
        if extracted.get("ocr"):
            warnings.append("ocr_text: this page range was recognised by OCR and may contain recognition errors")
        elif extracted.get("ocr_error"):
            warnings.append(f"ocr_failed: {extracted['ocr_error']}")
        return FetchedArticle(
            doi=doi,
            text=extracted_text,
            source=f"pages {pages_str} ({source})",
            mode=FetchMode.full,
            content_warnings=warnings,
        )

    result = await pdf_work.extract(pdf_source, config.use_pymupdf4llm)
    raw_text = result["text"]

    # Build metadata from PDF extraction result
    pdf_meta: dict = {}
    _pdf_info = result.get("metadata") or {}
    if _pdf_info:
        pdf_meta["title"] = _pdf_info.get("title", "")
        pdf_meta["pdf_title"] = _pdf_info.get("title", "")
        if _pdf_info.get("author"):
            pdf_meta["authors"] = _pdf_info["author"].split(",") if isinstance(_pdf_info["author"], str) else _pdf_info["author"]
    _pages = result.get("pages") or _pdf_info.get("pages")
    if _pages:
        pdf_meta["pages"] = _pages
    pdf_meta["full_extraction"] = True
    # Extracted by an OCR-capable pipeline: a sparse result is final.
    pdf_meta["ocr_checked"] = not result.get("ocr_error")
    pdf_meta["ocr_version"] = 2
    if result.get("ocr"):
        pdf_meta["ocr"] = True

    check, warnings, rejected = _gate(
        raw_text, source, pdf_title=str(_pdf_info.get("title") or ""),
        pages=_pages if isinstance(_pages, int) else None,
        requested_doi=gate_doi if gate_doi is not None else (doi if _is_real_doi(doi) else ""),
    )
    warnings = list(warnings) + list(extra_warnings or [])
    if result.get("ocr"):
        warnings = list(warnings) + [
            f"ocr_text: the PDF had no usable text layer; this text was recognised by OCR from "
            f"{result.get('ocr_pages')} of {result.get('pages')} pages and may contain recognition errors"
        ]
    elif result.get("ocr_error"):
        warnings = list(warnings) + [f"ocr_failed: {result['ocr_error']}"]
    if rejected:
        if not _is_zotero_source(source):
            _discard_rejected_pdf(pdf_source)
        return None

    cached_article = text_cache.put_cached(
        doi, raw_text, source,
        sections=result["sections"],
        section_detection=result.get("section_detection", "pdf_font_analysis"),
        word_count=len(raw_text.split()),
        metadata={**_provenance_metadata(pdf_meta, check, warnings), **(extra_metadata or {})},
        pdf_path=str(pdf_source) if isinstance(pdf_source, Path) else None,
    )

    # Build and persist the charmap for PDF highlight positioning.
    # Only built for file-backed PDFs; bytes sources (tests, ad-hoc) are skipped.
    # Always rebuilt in sync with .article.json to keep them consistent.
    if isinstance(pdf_source, Path) and not config.use_pymupdf4llm:
        ck = text_cache._cache_key(doi)
        cm_path = text_cache.charmap_path(ck)
        try:
            charmap_bytes = result.get("_charmap")
            if charmap_bytes is None:
                raise ValueError("charmap unavailable")
            cm_path.write_bytes(charmap_bytes)
        except Exception as exc:
            logger.debug("Charmap build failed for %s: %s", doi, exc)

    # Queue for background Zotero import (non-blocking; only when we have a file)
    if isinstance(pdf_source, Path):
        zotero_import.enqueue_zotero_import(doi, pdf_source, cached_article)
        hint = zotero_import.get_auto_import_hint(doi)
        if hint:
            logger.warning("Auto-import warning for %s: %s", doi, hint)

    _pdf_path = str(pdf_source) if isinstance(pdf_source, Path) else None
    fa = _apply_mode_filter(cached_article, mode, section_name, range_start, range_end)
    fa.pdf_path = fa.pdf_path or _pdf_path
    fa.cache_key = fa.cache_key or text_cache._cache_key(doi)
    return _append_import_hint(fa)


# ---------------------------------------------------------------------------
# HeinOnline article URLs
# ---------------------------------------------------------------------------

async def _core_copy(
    title: str, doi: str, mode: str, section_name, range_start, range_end,
) -> FetchedArticle | None:
    """A born-digital copy of *title* on CORE, if one passes the identity gate."""
    if not config.core_api_key or not title:
        return None
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        hits = await core_api.search_core(title=title, client=client)
        tried: set[str] = set()
        for hit in hits[:3]:
            # Duplicate CORE records often share one file.
            if not hit.get("core_id") or hit.get("download_url") in tried or len(tried) >= 2:
                continue
            tried.add(hit.get("download_url"))
            path = await core_api.download_from_core(hit["core_id"], hit.get("download_url"), client)
            if path:
                result = await _cache_pdf_and_return(
                    path, doi, "core.ac.uk", None, mode, section_name, range_start, range_end,
                )
                if result is not None:
                    return result
    return None


async def _hein_url_tier(
    url: str, doi: str, pages_str, mode: str, section_name, range_start, range_end,
) -> "tuple[FetchedArticle | None, Path | None]":
    """Read a HeinOnline article: its metadata first, then the best PDF.

    The article page gives title, authors, journal and cite. Those become the
    expected record, so the PDF is identity-checked against them, and they
    are kept in the cache entry for citing and saving to Zotero. HeinOnline
    PDFs are page scans; when CORE holds the same article (usually the
    author's own born-digital file from a law-school repository) that copy is
    used instead. Returns (result, heinonline_pdf_path): the path is set only
    when the HeinOnline PDF was downloaded and is still to be cached.
    """
    from .. import heinonline as _hein

    meta = None
    try:
        meta = await _hein.fetch_article_metadata(url)
    except Exception as exc:
        logger.warning("URL tier: HeinOnline metadata failed for %s: %s", url, exc)
    if meta is not None:
        _set_expected({"title": meta.title, "authors": meta.surnames(),
                       "year": meta.year, "venue": meta.journal})
        _current_ctx().expected["heinonline"] = meta.as_dict()
        if not pages_str:
            try:
                result = await _core_copy(meta.title, doi, mode, section_name, range_start, range_end)
                if result is not None:
                    logger.info("HeinOnline %s: using CORE's copy instead of the scan", url)
                    return result, None
            except Exception as exc:
                logger.info("URL tier: CORE lookup for HeinOnline article failed: %s", exc)
    try:
        if meta is not None and meta.div:
            path = await _hein.fetch_pdf(meta.handle, meta.div, meta.page_id or meta.start_page)
        else:
            path = await _hein.fetch_pdf_for_url(url)
    except Exception as exc:
        logger.warning("URL tier: HeinOnline fetch failed for %s: %s", url, exc)
        path = None
    return None, path


# ---------------------------------------------------------------------------
# ProQuest (theses, aggregated journals; IP-authenticated through the proxy)
# ---------------------------------------------------------------------------

async def _proquest_html(
    record, doi: str, mode: str, section_name, range_start, range_end, metadata: dict,
) -> FetchedArticle | None:
    """A ProQuest document's HTML full text, gated and cached; None if absent or rejected."""
    from .. import proquest as _pq

    fragment = await _pq.fetch_fulltext_html(record.doc_id)
    if not fragment:
        return None
    extraction = await content_extractor.extract_article_with_sections(
        f"<html><body><article>{fragment}</article></body></html>", record.page_url,
    )
    if not extraction:
        return None
    raw = extraction["text"]
    sections = extraction["sections"] or content_extractor.detect_sections_from_text(raw)
    cached = _accept_text(
        doi, raw, "proquest_html",
        sections=sections,
        section_detection=extraction["section_detection"] if extraction["sections"] else "text_heuristic",
        word_count=extraction["word_count"],
        metadata=metadata,
        page_title=record.title,
        page_doi=record.doi,
    )
    if cached is None:
        return None
    return _apply_mode_filter(cached, mode, section_name, range_start, range_end)


async def _proquest_url_tier(
    url: str, doi: str, pages_str, mode: str, section_name, range_start, range_end,
) -> "tuple[FetchedArticle | None, Path | None]":
    """Read a ProQuest document: its record first, then the PDF (or HTML full text).

    The record (and, for a thesis, its university, degree and pages from the
    abstract page) becomes the expected work, so the file is identity-checked
    against it, and is kept in the cache entry for saving to Zotero. Returns
    (result, pdf_path): the path is set only when a PDF was downloaded and is
    still to be cached.
    """
    from .. import proquest as _pq

    doc_id = _pq.doc_id_from_url(url)
    record = None
    try:
        record = await _pq.lookup_id(doc_id)
    except Exception as exc:
        logger.warning("URL tier: ProQuest record lookup failed for %s: %s", doc_id, exc)
    if record is not None:
        details: dict = {}
        if record.is_thesis:
            try:
                details = await _pq.fetch_details(doc_id)
            except Exception as exc:
                logger.info("URL tier: ProQuest details failed for %s: %s", doc_id, exc)
        _set_expected({"title": record.title, "authors": [a.split(",")[0].strip() for a in record.authors],
                       "year": record.year, "venue": details.get("University/institution") or record.venue})
        _current_ctx().expected["proquest"] = {"record": record.as_dict(), "details": details}
    try:
        if record is None or record.has_pdf:
            path = await _pq.fetch_pdf(doc_id)
            if path:
                return None, path
        if record is not None and record.has_html and not pages_str:
            meta = {"title": record.title, "url": record.page_url}
            return await _proquest_html(record, doi, mode, section_name, range_start, range_end, meta), None
    except Exception as exc:
        logger.warning("URL tier: ProQuest fetch failed for %s: %s", doc_id, exc)
    return None, None


async def _proquest_doi_record(doi: str):
    """ProQuest's record for a DOI when it carries full text, else None (never raises)."""
    from .. import proquest as _pq

    if not _pq.available() or not _is_real_doi(doi):
        return None
    try:
        record = await _pq.lookup_doi(doi)
    except Exception as exc:
        logger.info("ProQuest DOI lookup failed for %s: %s", doi, exc)
        return None
    return record if record is not None and record.has_fulltext else None


# ---------------------------------------------------------------------------
# Short DOI resolution
# ---------------------------------------------------------------------------

def _is_short_doi(doi: str) -> bool:
    """Return True for short DOIs like '10/gm3p2t' (no period after '10')."""
    s = doi.strip().lower()
    return s.startswith("10/") and "." not in s.split("/")[0]


async def _resolve_short_doi(doi: str) -> str:
    """Resolve a short DOI to its canonical form via doi.org content negotiation.

    Returns the canonical DOI string, or the original if resolution fails.
    """
    url = f"https://doi.org/{doi}"
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=8) as client:
            r = await client.get(url, headers={"Accept": "application/vnd.citationstyles.csl+json"})
        if r.status_code == 200:
            data = r.json()
            canonical = data.get("DOI", "")
            if canonical:
                logger.info("Resolved short DOI %s → %s", doi, canonical)
                return canonical.lower().strip()
    except Exception as exc:
        logger.debug("Short DOI resolution failed for %s: %s", doi, exc)
    return doi


_SSRN_URL = re.compile(
    r"^https?://(?:[\w-]+\.)*ssrn\.com/.*?(?:abstract(?:_?id)?=|/abstract=)(\d{4,9})\b",
    re.IGNORECASE,
)


def _ssrn_doi_for_url(url: str) -> str | None:
    """The SSRN DOI for an SSRN paper link (abstract page or PDF delivery)."""
    m = _SSRN_URL.match(url or "")
    return f"10.2139/ssrn.{m.group(1)}" if m else None


# ---------------------------------------------------------------------------
# Main fetch pipeline
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Fallback service (last resort, by DOI or ISBN)
# ---------------------------------------------------------------------------

_BOOKISH = ("book", "monograph", "edited-book", "reference-book", "book-set", "book-series")
_VOLUME_PARTS = ("book-chapter", "book-section", "book-part", "reference-entry",
                 "proceedings-article", "proceedings")


def _is_bookish(work_type: str | None) -> bool:
    return (work_type or "").lower() in _BOOKISH


async def _fallback_candidates(doi: str, cite_meta: dict) -> list[dict]:
    """Mapping-DB entries for *doi*; for a chapter or proceedings paper with
    none of its own, the volume's (by ISBN). Never raises."""
    if not fallback_service.db_available():
        return []
    try:
        asyncio.get_running_loop().create_task(fallback_service.warm())
        found = await fallback_service.lookup(doi, "doi")
        if found.files:
            return [{"key": doi, "lookup": found, "volume": None}]
        work = await apis.crossref_work(doi) or {}
        ctype = (work.get("type") or "").lower()
        isbns = [i for i in dict.fromkeys(
            fallback_service.normalize_isbn(x) for x in (work.get("ISBN") or [])) if i]
        out = []
        for isbn in isbns:
            found = await fallback_service.lookup(isbn, "isbn")
            if not found.files:
                continue
            if ctype in _BOOKISH:
                # The DOI is the book itself.
                out.append({"key": doi, "lookup": found, "volume": None})
            elif ctype in _VOLUME_PARTS:
                record = await apis.crossref_isbn_record(isbn) or {}
                out.append({"key": f"isbn:{isbn}", "lookup": found, "volume": {
                    "isbn": isbn,
                    "title": record.get("title") or (work.get("container-title") or [""])[0],
                    "authors": record.get("authors") or [],
                    "doi": record.get("doi") or "",
                    "part_doi": doi,
                    "part_title": cite_meta.get("title") or (work.get("title") or [""])[0],
                }})
        return out
    except Exception as exc:
        logger.warning("Fallback lookup for %s failed: %s", doi, exc)
        return []


def _fallback_expected_to_fail(doi: str, candidate_urls: list, use_proxy: bool,
                               work_type: str | None) -> bool:
    """No open copy is known, and the remaining tiers rarely deliver one:
    a whole book (publishers sell those per chapter), or any closed work
    when no institutional proxy is configured."""
    if not config.fallback_early or candidate_urls or doi.startswith("10.2139/"):
        return False
    return _is_bookish(work_type) or not (use_proxy and config.gost_proxy_url)


def _fallback_stop(reason: str) -> bool:
    """A refusal that will repeat for every file (key, membership, allowance)."""
    low = reason.lower()
    return any(w in low for w in ("key", "member", "limit", "quota", "allowance", "exceeded",
                                  "no fallback url"))


async def _read_fallback_file(
    path: Path, kind: str, key: str, info: dict, gate_doi: str | None,
    pages_str, mode, section_name, range_start, range_end, volume: dict | None,
) -> FetchedArticle | None:
    meta = {
        "fallback_md5": info["md5"],
        "fallback_format": kind,
        "fallback_listed_title": info.get("title") or "",
        "fallback_listed_year": info.get("year") or "",
    }
    warnings = []
    if volume:
        meta.update({"whole_volume": True, "part_doi": volume["part_doi"],
                     "part_title": volume.get("part_title") or "", "isbn": volume["isbn"]})
        warnings.append(
            f"whole_volume: this is the complete volume (ISBN {volume['isbn']}) containing "
            f"'{(volume.get('part_title') or volume['part_doi'])[:120]}'; locate it with "
            f"mode='sections' or search_in_article(doi='{key}', ...)"
        )
    if kind == "epub":
        warnings.append("no_page_numbers: EPUB text has no printed page numbers; cite by chapter or section")
    source = f"fallback ({kind})"
    if kind == "pdf":
        # Always gate the whole file first: a page-range read skips the gate.
        result = await _cache_pdf_and_return(
            path, key, source, None, mode, section_name, range_start, range_end,
            gate_doi=gate_doi, extra_metadata=meta, extra_warnings=warnings,
        )
        if result is not None and pages_str:
            result = await _cache_pdf_and_return(
                path, key, source, pages_str, mode, section_name, range_start, range_end,
            )
        return result
    from . import documents
    try:
        converted = await documents.convert(documents.Download(kind="epub", path=path, via="fallback"))
    except Exception as exc:
        logger.warning("Could not convert fallback EPUB %s: %s", info["md5"], exc)
        return None
    cached = _accept_text(
        key, converted.text, source, sections=converted.sections,
        section_detection=converted.section_detection, metadata=meta,
        gate_doi=gate_doi, extra_warnings=warnings,
    )
    if cached is None:
        _discard_rejected_pdf(path)
        return None
    cached.metadata["epub_path"] = str(path)
    return _apply_mode_filter(cached, mode, section_name, range_start, range_end)


async def _fallback_tier(
    candidates: list[dict], doi: str, pages_str, mode, section_name, range_start, range_end,
    *, only_md5: str | None = None,
) -> FetchedArticle | None:
    """Download and read the best listed copy; None when none passes."""
    if not candidates or not fallback_service.api_configured():
        return None
    ctx = _current_ctx()
    downloads = 0
    for cand in candidates:
        volume = cand["volume"]
        key = cand["key"]
        if volume:
            cached = text_cache.get_cached(key)
            if cached is not None:
                return _apply_mode_filter(cached, mode, section_name, range_start, range_end)
        # A whole volume is checked against the volume's own record.
        outer_expected = ctx.expected
        if volume:
            ctx.expected = {}
            _set_expected({"title": volume["title"], "authors": volume["authors"]})
        expected_title = str(ctx.expected.get("title") or "")
        gate_doi = volume["doi"] if volume else cand.get("gate_doi")
        try:
            files = cand["lookup"].files
            ranked = ([f for f in files if f["md5"] == only_md5] if only_md5
                      else fallback_service.rank(files, expected_title))
            for info in ranked:
                if info["md5"] in ctx.fallback_tried:
                    continue
                if downloads >= config.fallback_max_downloads:
                    return None
                ctx.fallback_tried.add(info["md5"])
                downloads += 1
                path, kind, detail = await fallback_service.download(info["md5"])
                pdf_fetcher._note_attempt(
                    f"fallback file {info['md5'][:8]}… ({info['format'] or '?'})", "fallback service",
                    detail if not path else f"got {detail}")
                if not path:
                    ctx.fallback_error = detail
                    if _fallback_stop(detail):
                        return None
                    continue
                result = await _read_fallback_file(
                    path, kind, key, info, gate_doi, pages_str, mode, section_name,
                    range_start, range_end, volume,
                )
                if result is not None:
                    logger.info("Fallback service supplied %s (%s, %s)", key, kind, info["md5"])
                    return result
        finally:
            if volume:
                ctx.expected = outer_expected
    return None


def _fallback_failure_hint(candidates: list[dict]) -> str:
    ctx = _current_ctx()
    if ctx.fallback_error:
        return f"\nFallback service: {ctx.fallback_error}\n"
    if candidates and not fallback_service.api_configured():
        n = sum(c["lookup"].candidate_count for c in candidates)
        return f"\nFallback Mapping DB lists {n} file(s) for this work, but no Fallback URL/key is configured.\n"
    return ""


async def _google_books_record(isbn: str) -> dict | None:
    from .. import google_books
    if not google_books.available():
        return None
    try:
        return await google_books.by_isbn(isbn)
    except Exception as exc:
        logger.info("Google Books ISBN lookup failed for %s: %s", isbn, exc)
        return None


async def _google_books_public_domain(
    record: dict, key: str, mode, section_name, range_start, range_end, pages_str,
) -> FetchedArticle | None:
    """Google's own file of a public-domain volume (PDF first: page images
    with a text layer; its EPUBs are often OCR text without structure)."""
    url = (record.get("downloads") or {}).get("pdf")
    if not url:
        return None
    path = await pdf_fetcher.fetch_direct(url)
    if not path:
        return None
    result = await _cache_pdf_and_return(
        path, key, "google_books_public_domain", None, mode, section_name, range_start, range_end,
        extra_metadata={"google_books_id": record.get("id") or ""},
    )
    if result is not None and pages_str:
        result = await _cache_pdf_and_return(
            path, key, "google_books_public_domain", pages_str, mode, section_name, range_start, range_end)
    return result


async def _fetch_by_isbn(
    isbn: str, mode, section_name, range_start, range_end, pages_str, use_proxy, only_md5=None,
) -> FetchedArticle:
    """Library copy first, then the fallback service, for a book by ISBN."""
    from .types import ArticleId as _ArticleId
    key = f"isbn:{isbn}"
    item = await zotero_sqlite.search_by_isbn(isbn)
    library_note = ""
    if item is not None and not only_md5:
        result = await _fetch_article(
            _ArticleId(zotero_key=item.key), mode=mode, section=section_name,
            range_start=range_start, range_end=range_end, use_proxy=use_proxy, pages=pages_str,
        )
        if not result.error:
            result.metadata = {**(result.metadata or {}), "isbn": isbn, "resolved_via": "isbn"}
            return result
        library_note = f"Zotero item {item.key} has this ISBN but could not be read: {result.error}\n"
    if item is not None:
        _set_expected({"title": item.title,
                       "authors": [c.lastName or c.firstName for c in item.creators]})
    try:
        record = await apis.crossref_isbn_record(isbn)
    except Exception as exc:
        logger.debug("Crossref ISBN lookup failed for %s: %s", isbn, exc)
        record = None
    if record:
        _set_expected({"title": record["title"], "authors": record["authors"]})
    if record and record.get("doi") and not only_md5:
        # A book with a DOI goes through the whole DOI pipeline first: open
        # copies (OAPEN, DOAB, repositories and publishers, as listed by
        # OpenAlex and Unpaywall) come before the fallback service, which
        # that pipeline also tries last.
        result = await _fetch_article(
            _ArticleId(doi=record["doi"]), mode=mode, section=section_name,
            range_start=range_start, range_end=range_end, use_proxy=use_proxy, pages=pages_str,
        )
        if not result.error:
            result.metadata = {**(result.metadata or {}), "isbn": isbn, "resolved_via": "isbn → doi"}
            return result
        library_note += f"Book DOI {record['doi']}: {result.error.splitlines()[0] if result.error else ''}\n"
        result.metadata = {**(result.metadata or {}), "isbn": isbn}
        result.error = (f"Could not retrieve the book with ISBN {isbn} ('{record['title'][:120]}', "
                        f"DOI {record['doi']}).\n" + (result.error or ""))
        return result
    gb_record = None
    if not record or not record.get("title"):
        gb_record = await _google_books_record(isbn)
        if gb_record:
            _set_expected({"title": gb_record["title"], "authors": gb_record["authors"]})
    if gb_record and gb_record.get("downloads") and not only_md5:
        result = await _google_books_public_domain(
            gb_record, key, mode, section_name, range_start, range_end, pages_str)
        if result is not None:
            result.metadata = {**(result.metadata or {}), "isbn": isbn}
            return result
    found = await fallback_service.lookup(isbn, "isbn")
    if found.files and not _current_ctx().expected.get("title"):
        # Nothing else knows this ISBN: check the file against its listing.
        top = (fallback_service.rank(found.files) or found.files)[0]
        _set_expected({"title": top["title"], "authors": [top["author"]] if top["author"] else []})
    candidates = [{"key": key, "lookup": found, "volume": None}] if found.files else []
    gate = (record or {}).get("doi") or ""
    if candidates:
        candidates[0]["gate_doi"] = gate
    result = await _fallback_tier(candidates, key, pages_str, mode, section_name,
                                  range_start, range_end, only_md5=only_md5)
    if result is not None:
        result.metadata = {**(result.metadata or {}), "isbn": isbn}
        return result
    title = _current_ctx().expected.get("title") or ""
    reasons = [library_note] if library_note else []
    if not fallback_service.db_available():
        reasons.append("No Fallback Mapping DB is configured, and no other source retrieves books by ISBN.\n")
    elif not found.files:
        reasons.append("The Fallback Mapping DB lists no file for this ISBN.\n")
    reasons.append(_fallback_failure_hint(candidates))
    msg = (f"Could not retrieve the book with ISBN {isbn}" + (f" ('{title[:120]}')" if title else "")
           + ".\n" + "".join(r for r in reasons if r)
           + "→ If it has a DOI, try fetch_fulltext(doi=...); get_book_chapters(isbn=...) lists chapter DOIs.\n")
    return FetchedArticle(doi=key, text="", source="", error=msg)


async def _fetch_article(
    identifier: "ArticleId",
    mode: str = "sections",
    section: str | None = None,
    range_start: int | None = None,
    range_end: int | None = None,
    use_proxy: bool = False,
    pages: str | None = None,
    source: str = "auto",
    _original_ssrn_doi: str | None = None,
    fallback_file: str | None = None,
) -> FetchedArticle:
    """Full article retrieval pipeline.

    Tries (in order): article cache, Zotero, URL tier, SSRN remapping,
    external APIs (S2/OA/Unpaywall), direct HTTP, CORE.ac.uk, web search,
    DOI landing page, proxied fetch, stealth browser, HeinOnline, SSRN cookies,
    then the fallback service (earlier when the other tiers are very likely to
    fail). An ISBN (``isbn``, carried as an ``isbn:<13 digits>`` key) is read
    from the library copy, else from the fallback service.
    """
    from .types import ArticleId as _ArticleId  # local import avoids circular at module level
    use_proxy = use_proxy or (config.institutional_proxy_auto and bool(config.gost_proxy_url))
    zotero_key = (identifier.zotero_key or "").strip() or None
    doi = identifier.doi
    url = (identifier.url or "").strip() or None
    if doi and doi.lower().startswith("isbn:"):
        _isbn = fallback_service.normalize_isbn(doi[5:])
        if not _isbn:
            _msg = f"invalid_isbn: {doi[5:]!r} is not a valid ISBN (checksum failed)."
            return FetchedArticle(doi="", text=_msg, error=_msg)
        doi = f"isbn:{_isbn}"
    if not doi and not zotero_key and not url:
        _msg = "fetch_fulltext requires at least one of 'doi', 'isbn', 'zotero_key', or 'url'."
        return FetchedArticle(doi="", text=_msg, error=_msg)
    # Library-first resolution: item keys, zotero:// links, Better BibTeX
    # citekeys, and URLs of items already in Zotero all open the library copy.
    if zotero_key:
        _ref = zotero_sqlite.normalize_reference_key(zotero_key)
        if zotero_sqlite.is_item_key(_ref):
            zotero_key = _ref
            if not doi:
                # The item's DOI lets the web tiers (Unpaywall, publisher,
                # repositories) find the work when the library has no usable
                # file, and keeps the cache keyed by DOI.
                try:
                    _keyed = await zotero_sqlite.search_by_key(zotero_key)
                    if _keyed is None:
                        _keyed = (await zotero_sqlite.search_by_keys([zotero_key])).get(zotero_key)
                    if _keyed is not None and _is_real_doi(zotero._normalize_doi(_keyed.DOI or "")):
                        doi = zotero._normalize_doi(_keyed.DOI)
                except Exception as exc:
                    logger.debug("DOI lookup for Zotero item %s failed: %s", zotero_key, exc)
        else:
            _item, _via = await zotero_sqlite.resolve_reference(_ref)
            if _item is None:
                _msg = (
                    f"unknown_reference: '{zotero_key}' is not a Zotero item key (8 characters, "
                    "e.g. 'ABCD2345') and does not match any citation key or item URL in the synced "
                    "libraries. Use search_zotero to find the item; its key is shown with each result."
                )
                return FetchedArticle(doi="", text=_msg, error=_msg)
            logger.info("Resolved %r via %s to Zotero item %s", zotero_key, _via, _item.key)
            zotero_key = _item.key
            if not doi and _item.DOI:
                doi = _item.DOI
    elif url and not doi:
        try:
            _item, _via = await zotero_sqlite.resolve_reference(url)
        except Exception as exc:
            logger.debug("Zotero URL lookup failed for %s: %s", url, exc)
            _item = None
        if _item is not None:
            logger.info("URL %s matches Zotero item %s; using the library copy first", url, _item.key)
            zotero_key = _item.key
            doi = _item.DOI or None
    if not doi and url and _ssrn_doi_for_url(url):
        # An SSRN link takes the SSRN DOI route: published-version remap, open
        # copies, then CORE (law-school repositories often hold the same paper
        # as a born-digital file), none of which the generic URL tier tries.
        doi = _ssrn_doi_for_url(url)
        logger.info("SSRN URL %s → %s", url, doi)
        url = None
    if zotero_key and not doi:
        # Synthesize a stable cache key so the article cache works uniformly.
        doi = f"zotero:{zotero_key}"
    if not doi and url:
        from .. import proquest as _pq_url
        if _pq_url.is_proquest_url(url):
            # Search, abstract, PDF and session-token forms of one document
            # share one cache entry.
            url = _pq_url.canonical_url(_pq_url.doc_id_from_url(url))
    if not doi and url:
        # URL-only: synthesize a stable cache key from the URL hash.
        _url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        doi = f"url:{_url_hash}"

    # Resolve short DOIs (e.g. '10/gm3p2t') to their canonical form before
    # any lookup — Zotero, S2, OpenAlex etc. all store the canonical DOI only.
    if doi and _is_short_doi(doi):
        doi = await _resolve_short_doi(doi)
    pages_str = pages
    section_name = section
    force_html = source == "html"

    # Initialize variables for failure message
    html = None
    extraction = None

    # ── Cache read: fastest path — skip all network/PDF work ────────
    # Bypassed when source='html' so the caller can force a fresh scrape, and
    # when a specific fallback file was asked for.
    if fallback_file and not doi.startswith("isbn:"):
        if not _is_real_doi(doi):
            _msg = "fallback_file needs a DOI or an ISBN."
            return FetchedArticle(doi=doi, text=_msg, error=_msg)
        _set_expected(await _expected_for(doi))
        _cands = await _fallback_candidates(doi, dict(_current_ctx().expected))
        _res = await _fallback_tier(_cands, doi, pages_str, mode, section_name,
                                    range_start, range_end, only_md5=fallback_file.strip().lower())
        if _res is not None:
            return _res
        _msg = (f"Fallback file {fallback_file} could not be read for {doi}: "
                + (_current_ctx().fallback_error or "it is not listed for this DOI, or it failed the identity check")
                + ". fallback_lookup lists the files.")
        return FetchedArticle(doi=doi, text="", error=_msg, rejected_sources=list(_current_ctx().rejections))
    cached_article = text_cache.get_cached(doi) if not (force_html or fallback_file) else None
    if cached_article:
        cached_article = await _revalidate_cached(cached_article, doi, zotero_key)
    if cached_article and not pages and (_looks_truncated(cached_article) or _needs_ocr_retry(cached_article)):
        # Written when extraction was capped at the response limit, or before
        # scanned PDFs were OCR'd; the PDF is still on disk, so extract again.
        _old_pdf = cached_article.pdf_path
        if _old_pdf and Path(_old_pdf).exists():
            _old_meta = dict(cached_article.metadata or {})
            _set_expected({k: _old_meta.get(k) for k in ("title", "authors")})
            try:
                _full = await _cache_pdf_and_return(
                    Path(_old_pdf), doi, cached_article.source,
                    None, mode, section, range_start, range_end,
                )
                if _full is not None:
                    _c = text_cache.get_cached(doi)
                    _keep = {k: v for k, v in _old_meta.items()
                             if k in ("zotero_key", "attachment_key", "library", "zotero_attachment_key",
                                      "zotero_attachment_md5", "auto_import_checked_v2", "url")
                             and v and k not in (_c.metadata if _c else {})}
                    if _c is not None and _keep:
                        _c.metadata.update(_keep)
                        text_cache.put_cached(
                            _c.doi, _c.text, _c.source, sections=_c.sections,
                            section_detection=_c.section_detection, word_count=_c.word_count,
                            metadata=_c.metadata, pdf_path=_c.pdf_path, html_path=_c.html_path,
                        )
                        _full.metadata = {**(_full.metadata or {}), **_keep}
                    logger.info("Re-extracted cache entry for %s", doi)
                    return _full
            except Exception as exc:
                logger.warning("Re-extraction of %s failed: %s", doi, exc)
    if cached_article:
        logger.debug("Article cache hit for %s", doi)
        # Backfill pdf_path for cache entries written before path persistence
        # was added.  Cheap: SQLite lookup + filesystem stat.
        if not cached_article.pdf_path:
            _backfilled = await _backfill_zotero_pdf_path(
                cached_article.doi, zotero_key,
            )
            if _backfilled:
                text_cache.update_paths(
                    text_cache._cache_key(cached_article.doi),
                    pdf_path=_backfilled,
                )
                cached_article.pdf_path = _backfilled
        if pages and cached_article.pdf_path and Path(cached_article.pdf_path).exists():
            return await _cache_pdf_and_return(
                Path(cached_article.pdf_path), doi, cached_article.source,
                pages, mode, section_name, range_start, range_end,
            )
        zotero_import.enqueue_zotero_import(
            doi, Path(cached_article.pdf_path) if cached_article.pdf_path else None, cached_article,
        )
        # Re-run text heuristic when sections are empty OR when the cached
        # article used the text_heuristic path (may have been populated by an
        # older version of the heuristic that lacked footnote/running-header
        # filtering).  HTML and PDF font-analysis entries are high-confidence
        # and not re-processed.
        _should_redetect = (
            mode in ("sections", "section", "preview", "range")
            and cached_article.section_detection in ("text_heuristic", "unknown", "")
        )
        if _should_redetect:
            new_sections = content_extractor.detect_sections_from_text(
                cached_article.text,
                is_ocr=cached_article.metadata.get("is_ocr", False),
            )
            if new_sections != cached_article.sections:
                logger.debug(
                    "Re-ran section detection for %s: %d → %d sections",
                    doi, len(cached_article.sections), len(new_sections),
                )
                cached_article = text_cache.put_cached(
                    cached_article.doi,
                    cached_article.text,
                    cached_article.source,
                    sections=new_sections,
                    section_detection="text_heuristic",
                    word_count=cached_article.word_count,
                    metadata=cached_article.metadata,
                    pdf_path=cached_article.pdf_path,
                    html_path=cached_article.html_path,
                )

        # Lazy upgrade: re-extract with pymupdf4llm when the cached entry used
        # the old font-analysis pipeline and the original PDF is still on disk.
        _should_reextract = (
            config.use_pymupdf4llm
            and cached_article.section_detection in ("pdf_font_analysis", "pdf_toc")
        )
        if _should_reextract and mode in ("sections", "section", "preview", "range"):
            doi_hash = hashlib.md5(doi.encode()).hexdigest()
            pdf_path = config.pdf_cache_dir / f"{doi_hash}.pdf"
            if pdf_path.exists():
                try:
                    new_result = await pdf_work.extract(pdf_path, True)
                    cached_article = text_cache.put_cached(
                        cached_article.doi,
                        new_result["text"],
                        cached_article.source,
                        sections=new_result["sections"],
                        section_detection=new_result.get("section_detection", "pymupdf4llm_markdown"),
                        word_count=len(new_result["text"].split()),
                        metadata=cached_article.metadata,
                        pdf_path=cached_article.pdf_path,
                        html_path=cached_article.html_path,
                    )
                    logger.info(
                        "Re-extracted %s with pymupdf4llm: %d → %d sections",
                        doi, len(cached_article.sections or []), len(new_result["sections"]),
                    )
                except Exception as exc:
                    logger.warning("pymupdf4llm re-extraction failed for %s: %s", doi, exc)

        result = _apply_mode_filter(
            cached_article, mode, section_name, range_start, range_end
        )
        result.auto_import_status = zotero_import.get_auto_import_hint(doi)
        return result

    if doi.startswith("isbn:"):
        _lock = await _get_doi_lock(doi)
        try:
            async with _lock:
                _c = text_cache.get_cached(doi) if not fallback_file else None
                if _c is not None:
                    return _apply_mode_filter(_c, mode, section_name, range_start, range_end)
                return await _fetch_by_isbn(
                    doi[5:], mode, section_name, range_start, range_end, pages_str, use_proxy,
                    only_md5=fallback_file,
                )
        finally:
            async with _doi_locks_lock:
                if doi in _doi_locks and not _doi_locks[doi].locked():
                    del _doi_locks[doi]

    # Reject force_html early if the stealth browser is not available
    if force_html and not config.use_stealth_browser:
        _msg = (
            "source='html' requires the stealth browser (USE_STEALTH_BROWSER=true). "
            "The stealth browser is not currently enabled in config."
        )
        return FetchedArticle(doi=doi, text=_msg, error=_msg)

    # Acquire per-DOI lock before fetching to prevent duplicate work
    lock = await _get_doi_lock(doi)
    result: FetchedArticle | None = None
    try:
        async with lock:
            # Double-check cache after acquiring lock — another concurrent call
            # may have fetched and cached this DOI while we were waiting.
            # Skip this for force_html — the caller explicitly wants a fresh scrape.
            cached_article = text_cache.get_cached(doi) if not force_html else None
            if cached_article:
                logger.debug("Article cache hit after lock for %s", doi)
                result = _apply_mode_filter(
                    cached_article, mode, section_name, range_start, range_end
                )
            else:
                # ── Step 0: Check Zotero FIRST ──────────────────────────────────
                # source='html' explicitly asks for the publisher page, so the
                # library copy is not consulted (it may be what is being replaced).
                zot_result = None
                if zotero_key:
                    zot_result = await zotero.get_paper_from_zotero_by_key(zotero_key)
                elif not force_html:
                    zot_result = await zotero.get_paper_from_zotero(doi)
                    # Preprints are often saved without a DOI; match the SSRN
                    # abstract id or arXiv id in the item's URL instead.
                    if (
                        not (zot_result or {}).get("found")
                        and doi.lower().startswith(("10.2139/ssrn.", "10.48550/arxiv."))
                    ):
                        try:
                            _alt = await zotero_sqlite.search_by_url(doi)
                            if _alt is not None:
                                logger.info("%s matches Zotero item %s by URL", doi, _alt.key)
                                zot_result = await zotero.get_paper_from_zotero_by_key(_alt.key)
                        except Exception as exc:
                            logger.debug("Zotero preprint URL match failed for %s: %s", doi, exc)
                if zot_result and zot_result.get("found"):
                    _ctx_now = _current_ctx()
                    _set_expected(_zotero_expected(zot_result))
                    # An attachment this server auto-imported is a web download
                    # like any other; the user's own attachments are trusted.
                    _ctx_now.zotero_untrusted = "auto-imported" in (zot_result.get("tags") or [])
                    if _ctx_now.zotero_untrusted and _is_real_doi(doi):
                        _set_expected({"titles": await _published_titles(doi)})
                    _zot_pdf = zot_result.get("pdf_path")
                    _zot_pdf_str = str(_zot_pdf) if _zot_pdf else None
                    _zot_meta = {
                        "zotero_key": zot_result.get("item_key") or zotero_key or "",
                        "attachment_key": zot_result.get("attachment_key") or "",
                        "library": zot_result.get("libraryName") or "",
                    }
                    _zot_meta.update({k: v for k, v in _zotero_expected(zot_result).items() if v})
                    # Zotero's own index stops after a configured number of
                    # pages; the attachment itself is complete.
                    _use_pdf = bool(
                        _zot_pdf_str and Path(_zot_pdf_str).exists()
                        and (pages_str or not zot_result.get("text") or zot_result.get("truncated")
                             or any(w.startswith(_OCR_CANDIDATE_WARNINGS) for w in
                                    identity.assess_content(zot_result.get("text") or "")))
                    )
                    if zot_result.get("text") and not _use_pdf:
                        raw_text = zot_result["text"]
                        cached_article = _accept_text(
                            doi, raw_text, zot_result["source"],
                            sections=content_extractor.detect_sections_from_text(raw_text),
                            section_detection="text_heuristic",
                            metadata=_zot_meta,
                            pdf_path=_zot_pdf_str,
                        )
                        if cached_article is not None:
                            result = _apply_mode_filter(
                                cached_article, mode, section_name, range_start, range_end
                            )
                            if _zot_pdf_str:
                                result.pdf_path = result.pdf_path or _zot_pdf_str

                    # Got PDF path from Zotero — extract text from disk
                    elif _zot_pdf_str:
                        result = await _cache_pdf_and_return(
                            zot_result["pdf_path"], doi, zot_result["source"],
                            pages_str, mode, section_name, range_start, range_end,
                        )
                        if result is not None and not pages_str:
                            _c = text_cache.get_cached(doi)
                            if _c is not None:
                                _c.metadata.update({k: v for k, v in _zot_meta.items() if v})
                                text_cache.put_cached(
                                    _c.doi, _c.text, _c.source, sections=_c.sections,
                                    section_detection=_c.section_detection,
                                    word_count=_c.word_count, metadata=_c.metadata,
                                    pdf_path=_c.pdf_path, html_path=_c.html_path,
                                )
                                result.metadata = dict(_c.metadata)
                    # Later web tiers are judged as web sources again.
                    _ctx_now.zotero_untrusted = False

                # For Zotero-only (no real DOI), the rest of the pipeline has
                # nothing to work with unless the Zotero item has a `url` field.
                # Check for that first; if found, promote it so the URL tier
                # (below) can handle it.
                if result is None and zotero_key and doi.startswith("zotero:"):
                    if url is None:
                        # Try to read the `url` field from the Zotero item.
                        try:
                            _zot_item = await zotero_sqlite.search_by_key(zotero_key)
                            if _zot_item and (_zot_item.url or "").strip():
                                url = _zot_item.url.strip()
                                _url_hash2 = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
                                doi = f"url:{_url_hash2}"
                                logger.info(
                                    "zotero_key %s has no usable attachment but has url=%s; "
                                    "delegating to URL tier.",
                                    zotero_key, url,
                                )
                        except Exception as _e:
                            logger.debug("Failed to look up Zotero url for %s: %s", zotero_key, _e)

                    if result is None and url is None:
                        zot_source = (zot_result or {}).get("source") or ""
                        meta = (zot_result or {}).get("metadata") or {}
                        title = meta.get("title") or "(untitled)"
                        _rej = _current_ctx().rejections
                        if not zot_result or not zot_result.get("found"):
                            _msg = (
                                f"unknown_reference: Zotero item {zotero_key} was not found in any "
                                "synced library. Check the key with search_zotero."
                            )
                        elif _rej:
                            _msg = (
                                f"identity_mismatch: the attachment of Zotero item {zotero_key} "
                                f"('{title}') contains a different work ('{_rej[-1].get('found_title') or 'unknown'}'). "
                                "It was added by this server's auto-import and was not used. "
                                "Replace the attachment in Zotero, then retry."
                            )
                        elif zot_source.endswith("metadata_only") or not zot_source:
                            _msg = (
                                f"item_found_no_attachment: Zotero item {zotero_key} ('{title}') "
                                "has no PDF attachment, and has no DOI or URL to fetch it from. "
                                "Attach the PDF in Zotero, then retry."
                            )
                        else:
                            _msg = (
                                f"attachment_unreadable: Zotero item {zotero_key} ('{title}') has an "
                                f"attachment (source: {zot_source}) but no text could be extracted from it."
                            )
                        return FetchedArticle(doi=doi, text=_msg, error=_msg)

                if result is None:
                    # ── Tier 0.5: URL-driven fetch ──────────────────────────────────
                    # Fires when a URL is available (passed in directly, or promoted
                    # from the Zotero item's url field above).  Runs before the
                    # DOI-based tiers; those tiers are no-ops for synthetic url:* keys.
                    if url:
                        logger.info("Trying URL tier for %s", url)
                        from urllib.parse import urlparse as _urlparse
                        _parsed = _urlparse(url)
                        _url_path_lower = (_parsed.path or "").lower()
                        _url_pdf_path: "Path | None" = None
                        _url_pdf_source = "url_direct_pdf"

                        # HeinOnline article pages: signed in by IP through the
                        # institutional proxy; the PDF sits behind two redirect
                        # pages that heinonline.py follows.
                        from .. import heinonline as _hein
                        _hein_handled = _hein.is_hein_url(url) and _hein.available()
                        if _hein_handled:
                            result, _url_pdf_path = await _hein_url_tier(
                                url, doi, pages_str, mode, section_name, range_start, range_end,
                            )
                            if _url_pdf_path:
                                _url_pdf_source = "heinonline"
                        from .. import proquest as _pq
                        if not _hein_handled and _pq.is_proquest_url(url) and _pq.available():
                            # ProQuest docview pages: signed in by IP through the
                            # proxy; the PDF is behind a signed media URL.
                            _hein_handled = True
                            result, _url_pdf_path = await _proquest_url_tier(
                                url, doi, pages_str, mode, section_name, range_start, range_end,
                            )
                            if _url_pdf_path:
                                _url_pdf_source = "proquest"

                        # Fast path: URL ends in .pdf — try direct download first.
                        if not _hein_handled and not _url_pdf_path and _url_path_lower.endswith(".pdf"):
                            try:
                                _url_pdf_path = await pdf_fetcher.fetch_direct(url)
                            except Exception as _ue:
                                logger.info("URL tier: direct PDF fetch failed for %s: %s", url, _ue)

                        # Content-Type probe: some URLs serve PDFs without .pdf extension.
                        if not _hein_handled and not _url_pdf_path and not _url_path_lower.endswith(".pdf"):
                            try:
                                async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as _hc:
                                    _head = await _hc.head(url)
                                    _ctype = (_head.headers.get("content-type") or "").lower()
                                    if "application/pdf" in _ctype:
                                        _url_pdf_path = await pdf_fetcher.fetch_direct(url)
                            except Exception as _ue2:
                                logger.debug("URL tier: HEAD probe failed for %s: %s", url, _ue2)

                        if not _hein_handled and not _url_pdf_path and use_proxy:
                            _url_pdf_path = await pdf_fetcher.fetch_proxied(url)

                        if result is None and _url_pdf_path:
                            result = await _cache_pdf_and_return(
                                _url_pdf_path, doi, _url_pdf_source,
                                pages_str, mode, section_name, range_start, range_end,
                            )

                        # Landing-page path: stealth browser + trafilatura pipeline.
                        if result is None and not _hein_handled and config.use_stealth_browser:
                            try:
                                _lp = await _extract_from_landing_page(url, use_proxy)
                                if _lp:
                                    if _lp["pdf_path"]:
                                        result = await _cache_pdf_and_return(
                                            _lp["pdf_path"], doi, _lp["source"],
                                            pages_str, mode, section_name, range_start, range_end,
                                        )
                                    elif _lp["text"]:
                                        _raw = _lp["text"]
                                        _cached_lp = _accept_text(
                                            doi, _raw, _lp["source"],
                                            sections=_lp["sections"],
                                            section_detection=_lp["section_detection"],
                                            word_count=_lp["word_count"],
                                            metadata={"url": url},
                                            page_title=_lp.get("page_title", ""),
                                            page_doi=_lp.get("page_doi", ""),
                                        )
                                        if _cached_lp is not None:
                                            result = _apply_mode_filter(
                                                _cached_lp, mode, section_name, range_start, range_end
                                            )
                            except Exception as _ue3:
                                logger.info("URL tier: landing-page extraction failed for %s: %s", url, _ue3)

                        # If URL tier succeeded and doi is synthetic, return now.
                        # If URL tier failed and doi is synthetic (url:*), bail out early
                        # — there are no DOI-based tiers that can help.
                        if doi.startswith("url:") and result is None:
                            _msg = (
                                f"Could not retrieve content from URL: {url}\n\n"
                                "Tried: direct PDF download"
                                + (", stealth browser + HTML extraction" if config.use_stealth_browser else "")
                                + ".\n"
                                "Check that the URL is publicly accessible, or save the "
                                "document to Zotero and retry with zotero_key."
                            )
                            return FetchedArticle(doi=doi, text=_msg, error=_msg)

                    # ── Step 0b: SSRN DOI remapping ─────────────────────────────────
                    # For SSRN preprints, try to find the published version's DOI and
                    # any OA PDF URLs before doing any network fetching.  We skip this
                    # when re-entering the pipeline via a remap (to avoid recursion).
                    _ssrn_remap: dict | None = None
                    _primo_matches: list[dict] = []
                    _published_note = ""
                    if doi.startswith("10.2139/ssrn.") and not _original_ssrn_doi:
                        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as _c:
                            _ssrn_remap = await apis.resolve_ssrn_doi(doi, _c)
                        _set_expected({"title": (_ssrn_remap or {}).get("title")})

                        # Try OA PDF URLs discovered by remap
                        for _oa_url in (_ssrn_remap or {}).get("oa_pdf_urls", []):
                            _oa_path = await pdf_fetcher.fetch_direct(_oa_url)
                            if _oa_path:
                                result = await _cache_pdf_and_return(
                                    _oa_path, doi, "ssrn_remap_oa",
                                    pages_str, mode, section_name, range_start, range_end,
                                )
                                if result:
                                    break

                        # If a published DOI was found, re-enter pipeline with it
                        if result is None and (_ssrn_remap or {}).get("published_doi") and await _same_work(
                            (_ssrn_remap or {}).get("title"), _ssrn_remap["published_doi"]
                        ):
                            _pub_doi = _ssrn_remap["published_doi"]
                            logger.info("SSRN %s → published %s", doi, _pub_doi)
                            result = await fetch_article(
                                _ArticleId(doi=_pub_doi),
                                mode=mode, section=section_name,
                                range_start=range_start, range_end=range_end,
                                use_proxy=use_proxy, pages=pages_str, source=source,
                                _original_ssrn_doi=doi,
                            )

                        # If still nothing, try title-based search for a published version
                        if result is None and (_ssrn_remap or {}).get("title"):
                            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as _c:
                                _title_remap = await apis.search_by_title_for_published_version(
                                    _ssrn_remap["title"], doi, _c
                                )
                            if (
                                _title_remap and _title_remap.get("published_doi")
                                and await _same_work(_ssrn_remap["title"], _title_remap["published_doi"], strict=True)
                            ):
                                logger.info(
                                    "SSRN title search %r → %s",
                                    _ssrn_remap["title"][:60], _title_remap["published_doi"],
                                )
                                result = await fetch_article(
                                    _ArticleId(doi=_title_remap["published_doi"]),
                                    mode=mode, section=section_name,
                                    range_start=range_start, range_end=range_end,
                                    use_proxy=use_proxy, pages=pages_str, source=source,
                                    _original_ssrn_doi=doi,
                                )

                        # The library catalogue often holds the published
                        # version, or a free repository copy, of an SSRN paper.
                        if result is None and (_ssrn_remap or {}).get("title"):
                            _primo_matches = await _ssrn_primo_matches(_ssrn_remap["title"], doi)
                            _published_note = _published_in(_primo_matches)
                            if _published_note:
                                logger.info("SSRN %s published as %s (Primo)", doi, _published_note)
                                _current_ctx().expected.setdefault("published_in", _published_note)
                            _free_tried: set[str] = set()
                            for _rec in _primo_matches:
                                for _free in _rec.get("free_urls") or []:
                                    if result is not None or _free in _free_tried or len(_free_tried) >= 2:
                                        continue
                                    _free_tried.add(_free)
                                    _free_path = await pdf_fetcher.fetch_direct(_free)
                                    if _free_path:
                                        result = await _cache_pdf_and_return(
                                            _free_path, doi, "primo_free",
                                            pages_str, mode, section_name, range_start, range_end,
                                        )
                            for _rec in _primo_matches:
                                _pdoi = (_rec.get("doi") or "").lower().strip()
                                if (
                                    result is None and _pdoi and _rec.get("author_match")
                                    and not _pdoi.startswith("10.2139/")
                                    and await _same_work(_ssrn_remap["title"], _pdoi, strict=True)
                                ):
                                    logger.info("SSRN %s → %s (Primo, title and author match)", doi, _pdoi)
                                    result = await fetch_article(
                                        _ArticleId(doi=_pdoi),
                                        mode=mode, section=section_name,
                                        range_start=range_start, range_end=range_end,
                                        use_proxy=use_proxy, pages=pages_str, source=source,
                                        _original_ssrn_doi=doi,
                                    )

                    # ── Step 1: Gather candidate PDF URLs from external APIs ────────
                    s2_paper = None
                    oa_paper = None
                    unpaywall_data = None

                    metadata = await asyncio.gather(
                        apis.s2_paper(f"DOI:{doi}"), apis.openalex_work(doi),
                        apis.unpaywall_lookup(doi), return_exceptions=True,
                    )
                    s2_paper, oa_paper, unpaywall_data = [m if isinstance(m, dict) else None for m in metadata]

                    # Build citation metadata from whatever API data we have
                    cite_meta: dict = {}
                    if s2_paper:
                        cite_meta["title"] = s2_paper.get("title", "")
                        cite_meta["year"] = s2_paper.get("year", "")
                        cite_meta["venue"] = s2_paper.get("venue", "")
                        authors = s2_paper.get("authors", [])
                        if authors:
                            cite_meta["authors"] = [a.get("name", "") for a in authors if a.get("name")]
                    if oa_paper and not cite_meta.get("title"):
                        cite_meta["title"] = oa_paper.get("title", "")
                        cite_meta["year"] = str(oa_paper.get("publication_year", ""))
                        # OpenAlex has authorship structure
                        authorships = oa_paper.get("authorships", [])
                        if authorships:
                            cite_meta["authors"] = [
                                a.get("author", {}).get("display_name", "")
                                for a in authorships if a.get("author", {}).get("display_name")
                            ]

                    candidate_urls = apis.collect_pdf_urls(s2_paper, oa_paper, unpaywall_data)

                    # The record every later tier must match.
                    _set_expected(cite_meta)
                    if not _current_ctx().expected.get("title") and _is_real_doi(doi):
                        _set_expected(await _expected_for(doi))
                    if not cite_meta.get("title") and _current_ctx().expected.get("title"):
                        cite_meta.update({k: v for k, v in _current_ctx().expected.items() if v})

                    # ── Fallback service: look up now, download last ────────
                    # The Mapping DB read (and a check of which Fallback URL is
                    # up) runs alongside the slower tiers; a file is downloaded
                    # only when they fail, or straight away when they are very
                    # likely to (a whole book, or a closed work with no proxy).
                    _fb_task = None
                    if fallback_service.db_available() and _is_real_doi(doi) and not force_html:
                        _fb_task = asyncio.create_task(_fallback_candidates(doi, dict(cite_meta)))
                        _work_type = (oa_paper or {}).get("type") or (
                            ((s2_paper or {}).get("publicationTypes") or [None])[0])
                        if result is None and _fallback_expected_to_fail(
                            doi, candidate_urls, use_proxy, _work_type,
                        ):
                            logger.info("No open copy of %s and later tiers unlikely; trying fallback first", doi)
                            result = await _fallback_tier(
                                await _fb_task, doi, pages_str, mode, section_name, range_start, range_end,
                            )

                    # ── Step 2: Direct HTTP on candidate URLs (fast; handles arXiv/OA) ──
                    config.evict_cache_lru()
                    for candidate in candidate_urls:
                        url = candidate["url"]
                        source = candidate["source"]
                        pdf_cached = pdf_fetcher._cache_path(url)
                        if pdf_cached.exists() and pdf_fetcher._is_pdf_file(pdf_cached):
                            logger.info("Cache hit for %s", url)
                            result = await _cache_pdf_and_return(
                                pdf_cached, doi, f"{source} (cached)",
                                pages_str, mode, section_name, range_start, range_end,
                            )
                            if result:
                                break
                        path = await pdf_fetcher.fetch_direct(url)
                        if path:
                            result = await _cache_pdf_and_return(
                                path, doi, f"{source} (direct)",
                                pages_str, mode, section_name, range_start, range_end,
                            )
                            if result:
                                break

                    # ── Step 2b: CORE.ac.uk ─────────────────────────────────────────
                    if result is None and config.core_api_key:
                        _core_title = cite_meta.get("title") or (_ssrn_remap or {}).get("title")
                        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as _cc:
                            # DOI lookup first, then title if no direct hit
                            _core_hits = await core_api.search_core(doi=doi, client=_cc)
                            if not _core_hits and _core_title:
                                _core_hits = await core_api.search_core(title=_core_title, client=_cc)
                            for _ch in _core_hits:
                                if _ch.get("core_id"):
                                    _core_path = await core_api.download_from_core(
                                        _ch["core_id"], _ch.get("download_url"), _cc
                                    )
                                    if _core_path:
                                        result = await _cache_pdf_and_return(
                                            _core_path, doi, "core.ac.uk",
                                            pages_str, mode, section_name, range_start, range_end,
                                        )
                                        if result:
                                            break
                                # Also try sourceFulltextUrls directly
                                if result is None:
                                    for _src_url in _ch.get("source_fulltext_urls") or []:
                                        _src_path = await pdf_fetcher.fetch_direct(_src_url)
                                        if _src_path:
                                            result = await _cache_pdf_and_return(
                                                _src_path, doi, "core_source_url",
                                                pages_str, mode, section_name, range_start, range_end,
                                            )
                                            if result:
                                                break
                                if result:
                                    break

                    # ── Step 2c: Web search fallback (Serper / Brave) ────────────────
                    if result is None and (config.serper_api_key or config.brave_search_api_key):
                        _ws_title = cite_meta.get("title") or (_ssrn_remap or {}).get("title")
                        if _ws_title:
                            _ws_authors = cite_meta.get("authors") or []
                            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as _wc:
                                _ws_hits = await web_search.search_for_pdf(
                                    _ws_title, _ws_authors, _wc
                                )
                            for _wh in _ws_hits:
                                _ws_url = _wh["url"]
                                # Only attempt direct PDF URLs; landing pages are
                                # handled by the stealth browser tier (step 3).
                                _ws_url_lower = _ws_url.lower()
                                if (
                                    not _ws_url_lower.endswith(".pdf")
                                    and "viewcontent.cgi" not in _ws_url_lower
                                ):
                                    continue
                                _ws_path = await pdf_fetcher.fetch_direct(_ws_url)
                                if not _ws_path and use_proxy:
                                    _ws_path = await pdf_fetcher.fetch_proxied(_ws_url)
                                if _ws_path:
                                    # Validate: is this actually the paper we wanted?
                                    if not pdf_fetcher._pdf_matches_expected_paper(
                                        _ws_path, _ws_title, _ws_authors
                                    ):
                                        logger.info(
                                            "Web search result rejected by validation: %s",
                                            _ws_url,
                                        )
                                        try:
                                            _ws_path.unlink(missing_ok=True)
                                        except OSError:
                                            pass
                                        continue
                                    result = await _cache_pdf_and_return(
                                        _ws_path, doi, f"web_search ({_wh['source']})",
                                        pages_str, mode, section_name, range_start, range_end,
                                    )
                                    if result:
                                        break

                    # ── Step 2d: ProQuest (aggregated journals, by DOI) ──────────────
                    # Plain HTTP through the institutional proxy, a few seconds,
                    # and usually the publisher's PDF; tried before the slow
                    # browser tiers. A record with only HTML full text waits
                    # until after them, since a publisher PDF is better.
                    _pq_record = None
                    if result is None and not force_html:
                        _pq_record = await _proquest_doi_record(doi)
                        if _pq_record is not None and _pq_record.has_pdf:
                            from .. import proquest as _pq
                            try:
                                _pq_path = await _pq.fetch_pdf(_pq_record.doc_id)
                            except Exception as _pqe:
                                logger.info("ProQuest PDF failed for %s: %s", doi, _pqe)
                                _pq_path = None
                            if _pq_path:
                                result = await _cache_pdf_and_return(
                                    _pq_path, doi, "proquest",
                                    pages_str, mode, section_name, range_start, range_end,
                                )

                    # ── Step 3: Scrapling fetch of DOI landing page ──────────────────
                    #
                    # For normal fetches: delegates to _extract_from_landing_page which
                    # handles citation_pdf_url, trafilatura, and PDF link scanning.
                    # For force_html: keeps inline for the specialised cache-refresh logic.
                    if result is None and not force_html and not doi.startswith("url:"):
                        doi_url = (
                            f"https://doi.org/{doi}" if not doi.startswith("http") else doi
                        )
                        lp = await _extract_from_landing_page(doi_url, use_proxy, expected_doi=doi)
                        if lp:
                            if lp["pdf_path"]:
                                result = await _cache_pdf_and_return(
                                    lp["pdf_path"], doi, lp["source"],
                                    pages_str, mode, section_name, range_start, range_end,
                                )
                            elif lp["text"]:
                                raw_text = lp["text"]
                                cached_article = _accept_text(
                                    doi, raw_text, lp["source"],
                                    sections=lp["sections"],
                                    section_detection=lp["section_detection"],
                                    word_count=lp["word_count"],
                                    metadata=cite_meta,
                                    page_title=lp.get("page_title", ""),
                                    page_doi=lp.get("page_doi", ""),
                                )
                                if cached_article is not None:
                                    result = _apply_mode_filter(
                                        cached_article, mode, section_name, range_start, range_end
                                    )

                    if force_html:
                        doi_url = (
                            f"https://doi.org/{doi}" if not doi.startswith("http") else doi
                        )
                        scrapling_path, html, final_url = await pdf_fetcher.fetch_with_scrapling(
                            doi_url, use_proxy=use_proxy
                        )
                        # force_html: skip direct PDF, use HTML extraction only.
                        if html:
                            effective_url = final_url or doi_url
                            meta = content_extractor.extract_citation_meta(html, effective_url)
                            citation_doi = meta.get("citation_doi", "")
                            if citation_doi and zotero._normalize_doi(citation_doi) != zotero._normalize_doi(doi):
                                logger.warning(
                                    "DOI mismatch: requested %s, page reports %s — discarding HTML",
                                    doi, citation_doi,
                                )
                                html = None
                            if html:
                                extraction = await content_extractor.extract_article_with_sections(
                                    html, effective_url
                                )
                                if extraction:
                                    raw_text = extraction["text"]
                                    sections = extraction["sections"] or content_extractor.detect_sections_from_text(raw_text)
                                    section_det = extraction["section_detection"] if extraction["sections"] else "text_heuristic"
                                    html_source = f"html_extraction ({extraction['source']})"
                                    html_words = extraction["word_count"]
                                    html_sections = len(sections)
                                    html_is_good = html_words > 1500 and html_sections >= 3
                                    _prior = text_cache.get_cached(doi)
                                    if html_is_good or _prior is None:
                                        cached_article = _accept_text(
                                            doi, raw_text, html_source,
                                            sections=sections,
                                            section_detection=section_det,
                                            word_count=html_words,
                                            metadata=cite_meta,
                                            page_title=meta.get("citation_title", ""),
                                            page_doi=citation_doi,
                                        )
                                    else:
                                        # HTML exists but isn't good enough to replace cache
                                        cached_article = _prior
                                    if cached_article is not None:
                                        result = _apply_mode_filter(
                                            cached_article, mode, section_name, range_start, range_end
                                        )

                    # ── Step 4: Proxied fetch on candidates (institutional access) ───
                    if result is None and use_proxy and config.gost_proxy_url:
                        for candidate in candidate_urls:
                            path = await pdf_fetcher.fetch_proxied(candidate["url"])
                            if path:
                                result = await _cache_pdf_and_return(
                                    path, doi, f"{candidate['source']} (proxied)",
                                    pages_str, mode, section_name, range_start, range_end,
                                )
                                if result:
                                    break
                        if result is None and not doi.startswith("url:"):
                            doi_url = (
                                f"https://doi.org/{doi}" if not doi.startswith("http") else doi
                            )
                            path = await pdf_fetcher.fetch_proxied(doi_url)
                            if path:
                                result = await _cache_pdf_and_return(
                                    path, doi, "doi_redirect (proxied)",
                                    pages_str, mode, section_name, range_start, range_end,
                                )

                    # ── Step 5: Browser on candidate URLs (last resort) ─────────────
                    # A one-shot browser fetch of a PDF returns only the viewer
                    # page, so the bytes are fetched inside a browser session.
                    if result is None and config.use_stealth_browser:
                        for candidate in candidate_urls[:3]:
                            scrap_path = await pdf_fetcher.fetch_pdf_in_browser(
                                candidate["url"], use_proxy=use_proxy
                            )
                            if scrap_path:
                                result = await _cache_pdf_and_return(
                                    scrap_path, doi, f"{candidate['source']} (scrapling)",
                                    pages_str, mode, section_name, range_start, range_end,
                                )
                                if result:
                                    break

                    # ── Step 5b: ProQuest HTML full text ─────────────────────────────
                    if (result is None and _pq_record is not None and _pq_record.has_html
                            and not pages_str):
                        try:
                            result = await _proquest_html(
                                _pq_record, doi, mode, section_name, range_start, range_end,
                                dict(cite_meta),
                            )
                        except Exception as _pqe:
                            logger.info("ProQuest HTML failed for %s: %s", doi, _pqe)

                    # ── Step 6: HeinOnline (law review + institutional proxy) ────────
                    # SSRN papers carry no journal ("SSRN Electronic Journal"),
                    # so law papers there are recognised from other records.
                    _hein_title = cite_meta.get("title") or (_ssrn_remap or {}).get("title")
                    _is_law = web_search._looks_like_law_review(cite_meta)
                    if result is None and not _is_law and _hein_title and doi.startswith("10.2139/ssrn."):
                        _law_reason = _ssrn_law_reason(oa_paper, _primo_matches)
                        _is_law = bool(_law_reason)
                        if _is_law:
                            logger.info("SSRN %s looks like law (%s); trying HeinOnline", doi, _law_reason)
                    if result is None and _is_law:
                        if _hein_title:
                            _hein_path = await web_search.fetch_from_heinonline(_hein_title)
                            if _hein_path:
                                result = await _cache_pdf_and_return(
                                    _hein_path, doi, "heinonline",
                                    pages_str, mode, section_name, range_start, range_end,
                                )

                    # ── Step 8: SSRN cookie injection ────────────────────────────────
                    if result is None and doi.startswith("10.2139/ssrn.") and config.ssrn_cookies:
                        _ssrn_id = doi.rsplit(".", 1)[-1]
                        _ssrn_page_url = f"https://papers.ssrn.com/sol3/papers.cfm?abstract_id={_ssrn_id}"
                        logger.info("Trying SSRN cookie injection for %s", doi)
                        _ssrn_html = await web_search.fetch_ssrn_with_cookies(_ssrn_page_url)
                        if _ssrn_html:
                            # Extract direct PDF link from the SSRN page
                            _ssrn_pdf_link = pdf_fetcher._extract_pdf_link_from_html(
                                _ssrn_html, _ssrn_page_url
                            )
                            if _ssrn_pdf_link:
                                _ssrn_path = await pdf_fetcher.fetch_direct(_ssrn_pdf_link)
                                if not _ssrn_path and use_proxy:
                                    _ssrn_path = await pdf_fetcher.fetch_proxied(_ssrn_pdf_link)
                                if _ssrn_path:
                                    result = await _cache_pdf_and_return(
                                        _ssrn_path, doi, "ssrn_cookies",
                                        pages_str, mode, section_name, range_start, range_end,
                                    )
                            # Also try HTML extraction if the page has full text
                            if result is None:
                                _ssrn_extraction = await content_extractor.extract_article_with_sections(
                                    _ssrn_html, _ssrn_page_url
                                )
                                if _ssrn_extraction and _ssrn_extraction.get("word_count", 0) > 1500:
                                    _raw = _ssrn_extraction["text"]
                                    _secs = _ssrn_extraction["sections"] or content_extractor.detect_sections_from_text(_raw)
                                    _cached_art = _accept_text(
                                        doi, _raw, "ssrn_cookies_html",
                                        sections=_secs,
                                        section_detection=_ssrn_extraction.get("section_detection", "text_heuristic"),
                                        word_count=_ssrn_extraction["word_count"],
                                        metadata=cite_meta,
                                    )
                                    if _cached_art is not None:
                                        result = _apply_mode_filter(
                                            _cached_art, mode, section_name, range_start, range_end
                                        )

                    # ── Step 9: Fallback service (last resort) ───────────────────────
                    _fb_candidates: list[dict] = []
                    if _fb_task is not None:
                        _fb_candidates = await _fb_task
                        if result is None:
                            result = await _fallback_tier(
                                _fb_candidates, doi, pages_str, mode, section_name, range_start, range_end,
                            )

                    # ── Failure ──────────────────────────────────────────────────────
                    if result is None:
                        _original_doi = _original_ssrn_doi or doi
                        _is_ssrn = _original_doi.startswith("10.2139/ssrn.")

                        if _is_ssrn:
                            _ssrn_id = _original_doi.rsplit(".", 1)[-1]
                            _ssrn_url = f"https://papers.ssrn.com/sol3/papers.cfm?abstract_id={_ssrn_id}"
                            _pub_note = ""
                            if _published_note:
                                _pub_note = (
                                    f"\n\nPublished version (library catalogue): {_published_note}. "
                                    "The library or HeinOnline may hold it; search for it by title.\n"
                                )
                            if (_ssrn_remap or {}).get("published_doi"):
                                _pub_note += (
                                    "\n\nNote: this paper may also be published as "
                                    f"https://doi.org/{_ssrn_remap['published_doi']} — "
                                    "try fetch_fulltext on that DOI if available.\n"
                                )
                            _ssrn_lines = [
                                f"Could not retrieve {_original_doi} automatically "
                                "(SSRN blocks bots).\n\n",
                                "**Surface this clickable link to the user so they can grab it themselves:**\n\n",
                                f"  → {_ssrn_url}\n\n",
                                "Recommended: open the link, then use the **Zotero browser connector** "
                                "to save the PDF + metadata to their library. Once it's in Zotero, "
                                "this MCP will find it automatically on future searches (search_papers "
                                "checks Zotero first) — no DOI juggling needed next time.\n\n",
                                "Alternatives: download the PDF and attach it directly to this "
                                "conversation, or drop it into Zotero manually.\n",
                                _pub_note,
                                "\nOnce the paper is available, re-run this request.",
                            ]
                            _ssrn_text = "".join(_ssrn_lines)
                            result = FetchedArticle(
                                doi=doi, text=_ssrn_text, source="", error=_ssrn_text,
                            )
                        else:
                            sources_tried = [c["source"] for c in candidate_urls]
                            doi_url = f"https://doi.org/{doi}"
                            _hints: list[str] = []

                            if not use_proxy and config.gost_proxy_url:
                                _hints.append(
                                    "\n→ Try with institutional proxy: "
                                    f"fetch_fulltext(doi=\"{doi}\", use_proxy=true)\n"
                                )
                            elif not config.gost_proxy_url:
                                _hints.append(
                                    "\n→ No institutional proxy configured. If you have institutional access, "
                                    "configure GOST_PROXY_URL in .env.\n"
                                )

                            _hints.append(f"→ Check available URLs: find_pdf_urls(doi=\"{doi}\")\n")
                            _hints.append(f"→ Verify metadata: get_paper(identifier=\"{doi}\")\n")
                            _hints.append(
                                f"\n**Ask the user to:**\n"
                                f"1. Open {doi_url} in their browser and download the PDF\n"
                                f"2. Save it to Zotero, or attach the PDF to this conversation\n"
                                f"\nOnce available, re-run this request."
                            )

                            if html and not extraction:
                                _hints.append(
                                    "\n\nNote: The publisher page was reached but the full article text was not "
                                    "available — likely behind a paywall. Only the abstract could be accessed.\n"
                                )

                            _rejected = _current_ctx().rejections
                            if _rejected:
                                _lines = "".join(
                                    f"  - {r['source']}: found '{(r.get('found_title') or 'unknown document')[:120]}' "
                                    f"({r['reason']})\n"
                                    for r in _rejected
                                )
                                _hints.insert(0, (
                                    "\nidentity_mismatch: these sources returned a different work and were "
                                    "rejected rather than returned under this DOI:\n" + _lines
                                ))
                            _fb_hint = _fallback_failure_hint(_fb_candidates)
                            if _fb_hint:
                                _hints.insert(0, _fb_hint)
                            _sources_str = ", ".join(sources_tried) or "none found"
                            result = FetchedArticle(
                                doi=doi,
                                text="",
                                source="",
                                error=f"Could not retrieve full text for DOI: {doi}\nSources tried: {_sources_str}",
                                failure_hints=_hints,
                                attempted_sources=sources_tried,
                            )
    finally:
        # Cleanup: remove the lock if nobody else is waiting on it
        async with _doi_locks_lock:
            if doi in _doi_locks and not _doi_locks[doi].locked():
                del _doi_locks[doi]

    return result


async def verified_cached(doi: str) -> "text_cache.CachedArticle | None":
    """Cached article for *doi* after identity re-verification (None if absent or purged)."""
    cached = text_cache.get_cached(doi)
    if cached is None:
        return None
    token = _ctx.set(_FetchContext())
    try:
        return await _revalidate_cached(cached, doi, None)
    finally:
        _ctx.reset(token)


async def _volume_isbns(doi: str) -> tuple[list[str], dict]:
    """ISBNs of the book a chapter / proceedings paper is in, and part details.

    Crossref first (type, ISBNs, pages); Dimensions when Crossref has no ISBN.
    Empty for anything that is not part of a volume. Never raises.
    """
    part: dict = {}
    isbns: list[str] = []
    try:
        work = await apis.crossref_work(doi) or {}
    except Exception:
        work = {}
    ctype = (work.get("type") or "").lower()
    if work:
        part = {"title": (work.get("title") or [""])[0],
                "pages": work.get("page") or "",
                "book_title": (work.get("container-title") or [""])[0]}
        if ctype not in _VOLUME_PARTS or ctype == "proceedings":
            return [], part
        isbns = list(work.get("ISBN") or [])
    if not isbns:
        from .. import dimensions
        if dimensions.available():
            try:
                pub = await asyncio.wait_for(dimensions.lookup_doi(doi), 8)
            except Exception:
                pub = None
            if pub is not None and pub.type in ("chapter", "proceeding") and (not ctype or ctype in _VOLUME_PARTS):
                isbns = list(pub.isbns)
                part.setdefault("title", pub.title)
                part["book_title"] = part.get("book_title") or pub.book_title
    return [i for i in dict.fromkeys(fallback_service.normalize_isbn(x) for x in isbns) if i], part


async def _whole_volume_fallback(
    doi: str, failed: FetchedArticle, mode, section, range_start, range_end, use_proxy, pages,
) -> FetchedArticle | None:
    """A chapter that could not be read: try the whole book by ISBN.

    The book goes through the ISBN route (library copy, the book's DOI through
    the whole pipeline, Google Books, the fallback service), checked against
    the BOOK's own record and cached under ``isbn:``, never under the chapter
    DOI. Returns the book with a note saying where the chapter is, or None
    (and adds what was tried to *failed*'s hints).
    """
    isbns, part = await _volume_isbns(doi)
    if not isbns:
        return None
    ctx = _current_ctx()
    outer_expected = ctx.expected
    notes = []
    try:
        for isbn in isbns[:3]:
            ctx.expected = {}
            cached = text_cache.get_cached(f"isbn:{isbn}")
            if cached is not None:
                result = _apply_mode_filter(cached, mode, section, range_start, range_end)
            else:
                result = await _fetch_by_isbn(isbn, mode, section, range_start, range_end, pages, use_proxy)
            if not result.error:
                where = part.get("title") or doi
                if part.get("pages"):
                    where += f"', printed pages {part['pages']}"
                else:
                    where += "'"
                result.metadata = {**(result.metadata or {}), "whole_volume": True, "part_doi": doi,
                                   "part_title": part.get("title") or "", "part_pages": part.get("pages") or "",
                                   "isbn": isbn, "resolved_via": "chapter DOI → volume ISBN"}
                result.content_warnings = list(result.content_warnings) + [
                    f"whole_volume: the chapter {doi} could not be read on its own, so this is the "
                    f"whole book (ISBN {isbn}) containing '{where}. Find it with mode='sections' or "
                    f"search_in_article(doi='isbn:{isbn}', terms=[...]); cite the chapter, not the book."
                ]
                return result
            notes.append(f"ISBN {isbn}: {(result.error or '').strip().splitlines()[0][:160]}")
    except Exception as exc:
        logger.warning("Whole-volume fallback for %s failed: %s", doi, exc)
        notes.append(f"error: {exc}")
    finally:
        ctx.expected = outer_expected
    failed.failure_hints = list(failed.failure_hints) + [
        "\nAlso tried the whole book this chapter is in: " + "; ".join(notes) + "\n"
    ]
    return None


async def fetch_article(
    identifier: ArticleId, mode="sections", section=None, range_start=None,
    range_end=None, use_proxy=False, pages=None, source="auto", _original_ssrn_doi=None,
    fallback_file=None,
) -> FetchedArticle:
    """Normal retrieval, with a durable desktop fallback for unavailable text."""
    resolved_via = ""
    duplicates: list = []
    if identifier.isbn and not (identifier.doi or identifier.zotero_key or identifier.url):
        _isbn = fallback_service.normalize_isbn(identifier.isbn)
        if not _isbn:
            text = f"invalid_isbn: {identifier.isbn!r} is not a valid ISBN-10 or ISBN-13 (checksum failed)."
            return FetchedArticle(doi="", text=text, error=text)
        identifier = ArticleId(doi=f"isbn:{_isbn}")
    if identifier.ref and not (identifier.doi or identifier.zotero_key or identifier.url):
        from . import refs
        resolved = await refs.resolve(identifier.ref)
        if resolved.error:
            text = resolved.error
            if resolved.candidates:
                text += "\nCandidates:\n" + refs.format_candidates(resolved.candidates)
            return FetchedArticle(doi="", text=text, error=text)
        identifier = ArticleId(doi=resolved.doi, zotero_key=resolved.zotero_key, url=resolved.url)
        resolved_via = resolved.via
        duplicates = resolved.candidates
    ctx = _FetchContext()
    token = _ctx.set(ctx)
    attempts: list = []
    attempts_token = pdf_fetcher.attempt_log.set(attempts)
    try:
        result = await _fetch_article(identifier, mode, section, range_start, range_end,
                                      use_proxy, pages, source, _original_ssrn_doi,
                                      fallback_file=fallback_file)
        # A chapter nobody serves on its own may still be readable as part of
        # its book: try the volume by ISBN before giving up.
        if (result.error and not result.source and not fallback_file and source != "html"
                and _is_real_doi(result.doi or identifier.doi or "")):
            volume = await _whole_volume_fallback(
                result.doi or identifier.doi, result, mode, section, range_start, range_end,
                use_proxy, pages,
            )
            if volume is not None:
                result = volume
    finally:
        pdf_fetcher.attempt_log.reset(attempts_token)
        _ctx.reset(token)
    if result.error and attempts and not result.source:
        lines = "".join(f"  - {a['url'][:140]} [{a['via']}]: {a['result']}\n" for a in attempts[-12:])
        result.failure_hints = list(result.failure_hints) + [
            "\nWhat each source returned:\n" + lines
        ]
    if ctx.rejections:
        result.rejected_sources = list(ctx.rejections)
    if resolved_via and not result.error:
        result.metadata = {**(result.metadata or {}), "resolved_via": resolved_via}
        if duplicates:
            from . import refs
            result.metadata["duplicates"] = duplicates
    if (result.error and not result.source and (identifier.doi or identifier.url)
            and not result.doi.startswith("isbn:") and not fallback_file):
        from .. import browser_acquisition
        if browser_acquisition.enabled():
            try:
                job = await browser_acquisition.request_acquisition(
                    doi=result.doi if not result.doi.startswith(("url:", "zotero:")) else None,
                    url=identifier.url)
                result.browser_acquisition = job
                result.failure_hints = [
                    h for h in result.failure_hints
                    if h.startswith(("\nidentity_mismatch", "\nWhat each source returned"))
                ] + [
                    f"\nDesktop acquisition {job['id']} is {job['state']}. "
                    "Use browser_acquisition(action='status', id='" + job['id'] +
                    "') for progress. Complete any login on the iMac, then resume. "
                    "Once content_ready is true, repeat fetch_fulltext.\n"
                ]
            except Exception as exc:
                logger.warning("Could not queue desktop browser acquisition: %s", exc)
    if result.error and not result.source and _is_real_doi(result.doi):
        result.failure_hints = list(result.failure_hints) + [
            f"\nIf the user is at their computer, browser_acquisition(action='handoff', doi='{result.doi}') "
            "gives them a link to save it with Zotero Connector in their own browser; once synced it "
            "is readable here.\n"
        ]
    return result
