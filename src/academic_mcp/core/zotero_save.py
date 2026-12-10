"""core.zotero_save — add external search results to the Zotero library.

``AUTO_IMPORT_TO_ZOTERO`` covers PDFs the server fetched for you. It does not
cover the far more common case: you ran a search, three of the external hits
look worth keeping, and you want them in your library without leaving the
conversation.

This writes metadata-only items (no PDF) through the same configured Web or
local API write path as :mod:`zotero_import`. Metadata is enriched from
Crossref or DataCite; otherwise the caller's metadata is used.

Items already in the library are reported as skipped rather than duplicated —
this is a write to the user's own library, and a silent duplicate is worse
than a no-op.
"""

from __future__ import annotations

import asyncio
import logging

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Zotero's local API is a single-process HTTP server; hammering it with
# concurrent writes is a good way to get 500s back.
_WRITE_CONCURRENCY = 2

# Guard against a runaway loop dumping hundreds of items into a library.
MAX_ITEMS = 25


class SavedItem(BaseModel):
    doi: str | None = None
    title: str | None = None
    status: str  # "saved" | "skipped" | "failed"
    zotero_key: str | None = None
    reason: str | None = None


class SaveResult(BaseModel):
    items: list[SavedItem] = Field(default_factory=list)
    saved: int = 0
    skipped: int = 0
    failed: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


async def _save_one(entry: dict) -> SavedItem:
    """Enrich, build, and create a single Zotero item."""
    from .. import zotero_import
    from ..http_client import get_client

    doi = (entry.get("doi") or "").strip() or None
    title = (entry.get("title") or "").strip() or None

    if not doi and not title:
        return SavedItem(status="failed", reason="needs a doi or a title")

    if doi:
        existing = await zotero_import._doi_exists_in_zotero(doi)
        if existing:
            return SavedItem(
                doi=doi,
                title=existing.get("title") or title,
                status="skipped",
                zotero_key=existing.get("key"),
                reason="already in library",
            )

    crossref_meta = None
    if doi:
        crossref_meta = await zotero_import._fetch_crossref_metadata(doi, get_client())

    # Fall back to the caller's metadata for anything Crossref didn't answer.
    cached_meta = {
        "title": title,
        "authors": entry.get("authors") or [],
        "year": str(entry.get("year") or ""),
        "venue": entry.get("venue") or "",
    }

    item_type = zotero_import._resolve_zotero_item_type(
        crossref_meta,
        openalex_type=entry.get("work_type"),
    )
    payload = zotero_import._build_zotero_item(
        doi=doi or "",
        item_type=item_type,
        crossref_meta=crossref_meta,
        cached_meta=cached_meta,
        crossref_incomplete=crossref_meta is None and bool(doi),
    )
    if not doi:
        payload.pop("DOI", None)
    if not payload.get("title"):
        return SavedItem(doi=doi, status="failed", reason="no title could be resolved")

    key, error, _status = await zotero_import._create_zotero_item(payload)
    if not key:
        return SavedItem(
            doi=doi,
            title=payload.get("title"),
            status="failed",
            reason=zotero_import._friendly_import_error(error or "unknown error"),
        )

    return SavedItem(
        doi=doi,
        title=payload.get("title"),
        status="saved",
        zotero_key=key,
    )


async def save_items(items: list[dict], *, task=None) -> SaveResult:
    """Save *items* to the Zotero library.

    Each entry may carry ``doi``, ``title``, ``authors``, ``year``, ``venue``,
    and ``work_type``. A DOI alone is enough — everything else is pulled from
    Crossref.
    """
    from .. import zotero

    if not items:
        return SaveResult(error="No items supplied.")
    if len(items) > MAX_ITEMS:
        return SaveResult(
            error=f"Too many items ({len(items)}); {MAX_ITEMS} is the per-call limit."
        )

    if not zotero.zot_config.local_enabled and not zotero.zot_config.web_api_available:
        return SaveResult(
            error=(
                "Writing to Zotero needs a configured Web API key with write access "
                "or an enabled, writable local API."
            )
        )

    sem = asyncio.Semaphore(_WRITE_CONCURRENCY)
    finished = 0

    async def _guarded(entry: dict) -> SavedItem:
        nonlocal finished
        async with sem:
            if task and task.cancelled():
                return SavedItem(doi=entry.get("doi"), title=entry.get("title"), status="skipped", reason="Cancelled")
            try:
                return await _save_one(entry)
            except Exception as e:
                logger.warning("Zotero save failed for %s: %s", entry.get("doi"), e)
                return SavedItem(
                    doi=entry.get("doi"),
                    title=entry.get("title"),
                    status="failed",
                    reason=str(e),
                )
            finally:
                finished += 1
                if task:
                    await task.report(f"Processed {finished}/{len(items)} Zotero items")

    saved_items = await asyncio.gather(*(_guarded(e) for e in items))

    if any(i.status == "saved" for i in saved_items):
        # The DOI index and both indexes now disagree with the library.
        zotero.invalidate_doi_index()

    return SaveResult(
        items=list(saved_items),
        saved=sum(1 for i in saved_items if i.status == "saved"),
        skipped=sum(1 for i in saved_items if i.status == "skipped"),
        failed=sum(1 for i in saved_items if i.status == "failed"),
    )


# ---------------------------------------------------------------------------
# HeinOnline articles read through fetch_fulltext
# ---------------------------------------------------------------------------

async def save_heinonline_article(cached) -> str:
    """Save a HeinOnline article that was read, with its PDF attached.

    The item is a journalArticle built from HeinOnline's own record (title,
    authors, journal, volume, issue, pages, Bluebook cite in Extra). The PDF
    attached is the one that was read: CORE's born-digital copy when one was
    found, otherwise HeinOnline's scan. Nothing is written unless the text
    passed the identity check, and nothing is added when the library already
    holds the article (matched by its HeinOnline URL or by title, author and
    year).
    """
    from datetime import UTC, datetime
    from pathlib import Path

    from .. import zotero, zotero_import, zotero_sqlite
    from ..heinonline import HeinHit

    meta = (cached.metadata or {}) if cached is not None else {}
    record = meta.get("heinonline")
    if not isinstance(record, dict) or not record.get("title"):
        return ("Zotero: not saved — save_to_zotero works for HeinOnline articles read by URL; "
                "use zotero_save_items for other works.")
    verdict = meta.get("identity") or {}
    if verdict.get("status") != "pass":
        return ("Zotero: not saved — the text was not confirmed to be this article "
                f"(identity {verdict.get('status') or 'unchecked'}).")
    if not (zotero.zot_config.web_api_available or zotero.zot_config.local_enabled):
        return "Zotero: not saved — no writable Zotero API is configured."

    hit = HeinHit(**{k: v for k, v in record.items() if k in HeinHit.__dataclass_fields__})
    try:
        if hit.page_url:
            existing, _ = await zotero_sqlite.resolve_reference(hit.page_url)
            if existing is not None:
                return f"Zotero: already in the library as item {existing.key} ('{existing.title}'); nothing added."
        surname = (hit.surnames() or [""])[0]
        matches = await zotero_sqlite.find_by_title(" ".join(x for x in (hit.title, surname, hit.year) if x))
        if matches:
            item = matches[0][0]
            return f"Zotero: already in the library as item {item.key} ('{item.title}'); nothing added."
    except Exception as exc:
        logger.debug("Library lookup before saving %s failed: %s", hit.title, exc)

    item = hit.zotero_item()
    item["accessDate"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    item["tags"] = [{"tag": "fetched-document"}]
    key, error, _ = await zotero_import._create_zotero_item(item)
    if not key:
        return f"Zotero: not saved — {zotero_import._friendly_import_error(error or 'unknown error')}"
    zotero.invalidate_doi_index()

    pdf = Path(cached.pdf_path) if cached.pdf_path else None
    if pdf is None or not pdf.exists():
        return f"Zotero: saved as journal article {key}; no PDF was on hand to attach."
    source = "CORE's copy" if (cached.source or "").startswith("core") else "HeinOnline's scan"
    if await zotero_import._attach_pdf_to_item(key, pdf, zotero_import._generate_pdf_filename({**item, "date": hit.year})):
        return f"Zotero: saved as journal article {key} with the PDF attached ({source})."
    return (f"Zotero: saved as journal article {key}, but attaching the PDF failed "
            f"({zotero_import._last_attachment_error or 'unknown error'}).")


# ---------------------------------------------------------------------------
# ProQuest documents (theses above all) read through fetch_fulltext
# ---------------------------------------------------------------------------

async def save_proquest_document(cached) -> str:
    """Save a ProQuest document that was read, with its PDF attached.

    A thesis becomes a Zotero thesis with ProQuest's own record: university,
    degree (as the thesis type), place, date, page count, language, advisor
    (as contributor), thesis number, and department, committee and ISBN in
    Extra. Other documents become a report or journal article. Same guards as
    HeinOnline: nothing is written unless the text passed the identity check,
    and nothing is added when the library already holds the work.
    """
    from datetime import UTC, datetime
    from pathlib import Path

    from .. import proquest, zotero, zotero_import, zotero_sqlite

    meta = (cached.metadata or {}) if cached is not None else {}
    stored = meta.get("proquest")
    if not isinstance(stored, dict) or not (stored.get("record") or {}).get("title"):
        return ("Zotero: not saved — save_to_zotero works for ProQuest documents read by URL; "
                "use zotero_save_items for other works.")
    verdict = meta.get("identity") or {}
    if verdict.get("status") != "pass":
        return ("Zotero: not saved — the text was not confirmed to be this document "
                f"(identity {verdict.get('status') or 'unchecked'}).")
    if not (zotero.zot_config.web_api_available or zotero.zot_config.local_enabled):
        return "Zotero: not saved — no writable Zotero API is configured."

    fields = proquest.ProQuestRecord.__dataclass_fields__
    record = proquest.ProQuestRecord(**{k: v for k, v in stored["record"].items() if k in fields})
    details = stored.get("details") or {}
    if record.is_thesis and not details:
        try:
            details = await proquest.fetch_details(record.doc_id)
        except Exception as exc:
            logger.info("ProQuest details for %s failed: %s", record.doc_id, exc)
    try:
        existing, _ = await zotero_sqlite.resolve_reference(record.page_url)
        if existing is not None:
            return f"Zotero: already in the library as item {existing.key} ('{existing.title}'); nothing added."
        surname = (record.authors[0].split(",")[0].strip() if record.authors else "")
        matches = await zotero_sqlite.find_by_title(" ".join(x for x in (record.title, surname, record.year) if x))
        if matches:
            item = matches[0][0]
            return f"Zotero: already in the library as item {item.key} ('{item.title}'); nothing added."
    except Exception as exc:
        logger.debug("Library lookup before saving %s failed: %s", record.title, exc)

    item = proquest.zotero_item(record, details)
    item["accessDate"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    item["tags"] = [{"tag": "fetched-document"}]
    kind = {"thesis": "thesis", "report": "report"}.get(item["itemType"], "journal article")
    key, error, _ = await zotero_import._create_zotero_item(item)
    if not key:
        return f"Zotero: not saved — {zotero_import._friendly_import_error(error or 'unknown error')}"
    zotero.invalidate_doi_index()

    pdf = Path(cached.pdf_path) if cached.pdf_path else None
    if pdf is None or not pdf.exists():
        return f"Zotero: saved as {kind} {key}; no PDF was on hand to attach."
    authors_only = [c for c in item.get("creators", []) if c.get("creatorType") == "author"]
    name = zotero_import._generate_pdf_filename({**item, "creators": authors_only, "date": record.year})
    if await zotero_import._attach_pdf_to_item(key, pdf, name):
        return f"Zotero: saved as {kind} {key} with the PDF attached."
    return (f"Zotero: saved as {kind} {key}, but attaching the PDF failed "
            f"({zotero_import._last_attachment_error or 'unknown error'}).")
