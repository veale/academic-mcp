"""Auto-import web-fetched PDFs and HTML citations into Zotero.

Design principles:
- The .article.json text cache is always kept — pymupdf4llm extraction with
  section boundaries is far better than Zotero's .zotero-ft-cache.
- PDFs are uploaded through the configured Zotero API; cached originals stay.
- Only papers fetched from the web are eligible; Zotero-sourced papers are
  already in the library.
- Import is non-blocking — it never delays a response to the LLM.
- Feature is opt-in via AUTO_IMPORT_TO_ZOTERO=true.
"""

import asyncio
import hashlib
import json
import logging
import random
import re
import shutil
import sqlite3
import string
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import httpx

from . import zotero, zotero_sqlite, zotero_webdav
from .config import config
from .text_cache import CachedArticle
from .zotero import _local_api_get, zot_config

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat()


# ---------------------------------------------------------------------------
# Runtime diagnostics (last N import attempts)
# ---------------------------------------------------------------------------

_MAX_IMPORT_ATTEMPTS = 50
_import_attempts: deque[dict] = deque(maxlen=_MAX_IMPORT_ATTEMPTS)
_latest_attempt_by_doi: dict[str, dict] = {}
_latest_error_by_doi: dict[str, str] = {}
_last_attachment_error = ""


def _record_attempt(
    doi: str,
    stage: str,
    status: str,
    error: str = "",
    details: dict | None = None,
) -> None:
    entry = {
        "timestamp": _iso_utc(),
        "doi": doi,
        "stage": stage,
        "status": status,
        "error": error,
        "details": details or {},
    }
    _import_attempts.append(entry)
    _latest_attempt_by_doi[doi] = entry
    if status == "error" and error:
        _latest_error_by_doi[doi] = error


def _friendly_import_error(raw: str) -> str:
    lower = (raw or "").lower()
    if "web api" in lower and ("401" in lower or "403" in lower or "write" in lower):
        return "Zotero Web API key lacks write access to the target library"
    if "403" in lower or "405" in lower:
        return (
            "403/405 write access denied - enable Zotero local API write access "
            "in Zotero Settings > Advanced > Config Editor: "
            "extensions.zotero.httpServer.localAPI.allowWriteAccess=true"
        )
    if "not reachable" in lower or "connect" in lower:
        return "Zotero local API not reachable - ensure Zotero desktop is running"
    if "local api disabled" in lower:
        return "Zotero local API disabled"
    return raw or "Unknown auto-import failure"


async def get_import_status(limit: int = 20) -> dict:
    """Return queue + diagnostics state for MCP status tooling."""
    recent = list(_import_attempts)[-max(1, min(limit, _MAX_IMPORT_ATTEMPTS)) :]
    queue_count = await _queue_count()
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT doi, attempts, last_error, run_after FROM import_queue ORDER BY queued_at LIMIT ?",
            (max(1, min(limit, _MAX_IMPORT_ATTEMPTS)),),
        )
        pending = [dict(row) for row in await cur.fetchall()]
    return {
        "auto_import_enabled": config.auto_import_to_zotero,
        "local_api_enabled": zot_config.local_enabled,
        "web_api_configured": zot_config.web_api_available,
        "attachment_backend": "webdav" if zotero_webdav.enabled() else "zotero_storage",
        "write_probe": dict(_write_probe_result),
        "queue_count": queue_count,
        "pending_imports": pending,
        "recent_attempts": recent,
    }


def get_auto_import_hint(doi: str) -> str | None:
    """Return a one-line hint when the most recent import state warrants surfacing."""
    if not config.auto_import_to_zotero or not doi:
        return None

    if _write_probe_result.get("state") == "denied":
        msg = _write_probe_result.get("message") or "write access not authorized"
        return f"[auto-import blocked: {msg}]"

    last = _latest_attempt_by_doi.get(doi)
    if not last:
        return None
    if last.get("status") == "queued":
        return "[auto-import queued; check zotero_import_status for attachment completion]"
    if last.get("status") != "error":
        return None

    try:
        ts = datetime.fromisoformat(last.get("timestamp", ""))
        if _utc_now() - ts > timedelta(minutes=15):
            return None
    except Exception:
        pass

    return f"[auto-import failed: {_friendly_import_error(last.get('error', ''))}]"


# ---------------------------------------------------------------------------
# Startup write probe
# ---------------------------------------------------------------------------

# Probe outcome is tri-state:
#   state = "denied"       -> writes are definitely not authorised
#   state = "unreachable"  -> Zotero desktop / local API not running
#   state = "unknown"      -> endpoint responded but we can't prove writes work
#                             without creating an item (we refuse to do so)
# `ok` is True only when we know writes are denied-free (currently always None
# unless state == "unknown" and we treat it as don't-surface). Do not flag
# failure in the LLM-facing footer unless state == "denied".
_write_probe_result: dict = {
    "checked_at": None,
    "state": "unchecked",
    "status_code": None,
    "message": "not checked",
}
_write_probe_ran = False
_local_api_reachable: bool | None = None


async def ensure_auto_import_initialized() -> None:
    """Run startup checks once and ensure the persistent worker is running."""
    global _write_probe_ran
    if not config.auto_import_to_zotero:
        return

    if not _write_probe_ran:
        _write_probe_ran = True
        await _probe_local_write_access()

    _ensure_worker_running()


async def _probe_local_write_access() -> None:
    """Probe whether local API writes are authorized, without creating any item.

    We POST an intentionally empty batch (``[]``). Zotero returns:
      * 403 / 405 when writes are forbidden -> state="denied" (actionable)
      * any other status (400 / 200 / etc.) -> state="unknown" — the endpoint
        is reachable but an empty batch can't *prove* writes are authorised.
        We do not surface this as a failure; real POSTs will either succeed or
        fall through to the standard per-request error handling.
    """
    global _local_api_reachable
    _write_probe_result.update({
        "checked_at": _iso_utc(),
        "state": "unchecked",
        "status_code": None,
        "message": "not checked",
    })

    # Keep metadata, duplicate checks and attachment uploads on the same
    # backend. Local keys can refer to items not yet synced to the Web API.
    if zot_config.web_api_available:
        _local_api_reachable = False
        await _probe_web_write_access()
        return

    if not zot_config.local_enabled:
        _local_api_reachable = False
        await _probe_web_write_access()
        return

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{zot_config.local_base}/items",
                json=[],
                headers={
                    "Content-Type": "application/json",
                    "Zotero-Allowed-Request": "1",
                },
            )
        _write_probe_result["status_code"] = resp.status_code
        _local_api_reachable = True
        if resp.status_code in (403, 405):
            if zot_config.web_api_available:
                await _probe_web_write_access()
                return
            _write_probe_result.update({
                "state": "denied",
                "message": (
                    "write access denied - enable Zotero local API write access "
                    "(extensions.zotero.httpServer.localAPI.allowWriteAccess=true)"
                ),
            })
            logger.warning(
                "Zotero auto-import is enabled but local API writes are not authorized "
                "(status %s). Enable extensions.zotero.httpServer.localAPI.allowWriteAccess=true",
                resp.status_code,
            )
            return
        _write_probe_result.update({
            "state": "unknown",
            "message": (
                f"endpoint reachable (status {resp.status_code}) — authorisation state "
                "cannot be proved without creating an item; will surface on first real import"
            ),
        })
    except (httpx.ConnectError, httpx.ConnectTimeout):
        _local_api_reachable = False
        if zot_config.web_api_available:
            await _probe_web_write_access()
        else:
            _write_probe_result.update({
                "state": "unreachable",
                "message": "Zotero local API not reachable",
            })
    except Exception as e:
        _write_probe_result.update({
            "state": "unknown",
            "message": f"write probe error: {e}",
        })


async def _probe_web_write_access() -> None:
    """Verify Web API writes with an empty, side-effect-free batch."""
    _write_probe_result["checked_at"] = _iso_utc()
    if not zot_config.web_api_available:
        _write_probe_result.update({
            "state": "denied",
            "message": "no writable Zotero API configured",
        })
        return
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"https://api.zotero.org{zot_config.library_prefix}/items",
                json=[],
                headers={
                    "Content-Type": "application/json",
                    "Zotero-API-Key": zot_config.api_key,
                    "Zotero-Write-Token": uuid.uuid4().hex,
                },
            )
        _write_probe_result["status_code"] = resp.status_code
        if resp.status_code != 200:
            message = (
                "Zotero Web API key lacks write access to the target library"
                if resp.status_code == 403
                else f"Zotero Web API key check failed ({resp.status_code})"
            )
            _write_probe_result.update({
                "state": "denied" if resp.status_code in (401, 403) else "unreachable",
                "message": message,
            })
            return

        _write_probe_result.update({
            "state": "ready",
            "message": "Zotero Web API write access verified",
        })
    except (httpx.ConnectError, httpx.ConnectTimeout):
        _write_probe_result.update({
            "state": "unreachable",
            "message": "Zotero Web API not reachable",
        })
    except Exception as e:
        _write_probe_result.update({
            "state": "unknown",
            "message": f"Zotero Web API key check failed: {e}",
        })


# ---------------------------------------------------------------------------
# Source eligibility
# ---------------------------------------------------------------------------

def _identity_verified(cached_article: CachedArticle) -> bool:
    """Only text confirmed to be the requested work may be written to Zotero.

    Entries cached before identity checks existed carry no verdict and are
    not imported; they are re-verified the next time they are read.
    """
    verdict = (cached_article.metadata or {}).get("identity")
    return isinstance(verdict, dict) and verdict.get("status") == "pass"


def _is_web_fetched(source: str) -> bool:
    """Return True if this article was fetched from the web, not from Zotero."""
    source_lower = source.lower()
    return not any(source_lower.startswith(prefix) for prefix in (
        "zotero_", "sqlite_",
    ))


# ---------------------------------------------------------------------------
# Duplicate detection
# ---------------------------------------------------------------------------

async def _doi_exists_in_zotero(doi: str) -> "dict | None":
    """Check if a DOI is already in Zotero. Returns the item if found, else None.

    Uses fresh target-library Web API data when configured, avoiding stale
    mirror records and keys belonging to a different group library.
    """
    # SQLite is a fallback only when no Web API target is configured.
    if zotero_sqlite.sqlite_config.available and not zot_config.web_api_available:
        try:
            result = await zotero_sqlite.search_by_doi(doi)
            if result:
                return {"key": result.key, "type": result.itemType, "title": result.title}
        except Exception as e:
            logger.debug("SQLite DOI check failed for %s: %s", doi, e)

    # Local API fallback (requires Zotero desktop running)
    resp = None
    if not zot_config.web_api_available and _local_api_reachable is not False:
        resp = await _local_api_get("/items", {
            "q": doi,
            "format": "json",
            "limit": "5",
        })
    if resp:
        try:
            items = resp.json()
            doi_clean = doi.lower().strip()
            for item in items:
                item_doi = (item.get("data") or {}).get("DOI", "").lower().strip()
                if item_doi and item_doi == doi_clean:
                    data = item.get("data", {})
                    return {"key": data.get("key"), "type": data.get("itemType"), "title": data.get("title")}
        except Exception as e:
            logger.debug("Local API DOI check failed for %s: %s", doi, e)

    if zot_config.web_api_available:
        return await _lookup_web_doi(doi)
    return None


def _mirror_doi_state(doi: str) -> tuple[str | None, int]:
    """Find a target-library key and synced version in the consistent mirror."""
    if not zotero_sqlite.sqlite_config.available:
        return None, 0
    try:
        uri = Path(zotero_sqlite.sqlite_config.db_path).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as db:
            account = db.execute(
                "SELECT value FROM settings WHERE setting='account' AND key='userID'"
            ).fetchone()
            if not account or str(account[0]) != str(zot_config.user_id):
                return None, 0
            if zot_config.library_type == "group":
                library = db.execute(
                    "SELECT l.libraryID, l.version FROM libraries l JOIN groups g USING(libraryID) WHERE g.groupID=?",
                    (zot_config.group_id,),
                ).fetchone()
            else:
                library = db.execute("SELECT libraryID, version FROM libraries WHERE type='user'").fetchone()
            if not library:
                return None, 0
            rows = db.execute(
                "SELECT i.key, v.value FROM items i JOIN itemData d USING(itemID) "
                "JOIN fields f USING(fieldID) JOIN itemDataValues v USING(valueID) "
                "WHERE i.libraryID=? AND f.fieldName='DOI' "
                "AND i.itemID NOT IN (SELECT itemID FROM deletedItems)", (library[0],),
            )
            key = next((key for key, value in rows if zotero._normalize_doi(value) == doi), None)
            return key, max(0, int(library[1]))
    except (sqlite3.Error, OSError, ValueError):
        return None, 0


async def _lookup_web_doi(doi: str) -> dict | None:
    # Web quicksearch does NOT search DOI fields, even with qmode=everything.
    # Seed from the synced mirror, verify the key against the target library,
    # then inspect every changed item since that snapshot. Without a usable
    # mirror this becomes a paginated full scan, preserving correctness.
    doi = zotero._normalize_doi(doi)
    key, version = await asyncio.to_thread(_mirror_doi_state, doi)
    if key:
        response = await zotero._web_api_get(f"/items/{key}", {"format": "json"})
        if response is not None:
            item = response.json()
            data = item.get("data") or {}
            if not data.get("deleted") and zotero._normalize_doi(data.get("DOI", "")) == doi:
                return {"key": item.get("key") or data.get("key"), "type": data.get("itemType"), "title": data.get("title")}
    start = 0
    while True:
        response = await zotero._web_api_get("/items/top", {
            "since": str(version), "start": str(start), "limit": "100", "format": "json",
        })
        if response is None:
            raise RuntimeError("Cannot verify Zotero duplicates: target library read failed")
        items = response.json()
        for item in items:
            data = item.get("data") or {}
            if not data.get("deleted") and zotero._normalize_doi(data.get("DOI", "")) == doi:
                return {"key": item.get("key") or data.get("key"), "type": data.get("itemType"), "title": data.get("title")}
        if len(items) < 100:
            return None
        start += len(items)


async def _item_has_pdf_attachment(item_key: str) -> bool:
    """Check if a Zotero item already has a PDF attachment."""
    resp = None
    if not zot_config.web_api_available and _local_api_reachable is not False:
        resp = await _local_api_get(f"/items/{item_key}/children", {"format": "json"})
    if not resp:
        resp = await zotero._web_api_get(f"/items/{item_key}/children", {"format": "json"})
        remote = True
    else:
        remote = False
    if not resp:
        return False
    try:
        children = resp.json()
        for child in children:
            data = child.get("data") or {}
            # A trashed attachment (e.g. a wrong PDF removed by the user) does
            # not count: the item still needs its real file.
            if data.get("contentType") != "application/pdf" or data.get("deleted"):
                continue
            if remote and zotero_webdav.enabled():
                if await zotero_webdav.has_file(child.get("key") or data["key"], data):
                    return True
            elif not remote or data.get("md5"):
                return True
        return False
    except (ValueError, KeyError):
        return False


# ---------------------------------------------------------------------------
# Metadata enrichment from Crossref
# ---------------------------------------------------------------------------

async def _fetch_crossref_metadata(doi: str, client: httpx.AsyncClient) -> "dict | None":
    """Fetch rich bibliographic metadata from Crossref for a DOI."""
    try:
        resp = await client.get(
            f"https://api.crossref.org/works/{doi}",
            headers={
                "User-Agent": (
                    f"academic-mcp/1.0 "
                    f"(mailto:{config.unpaywall_email or 'user@example.com'})"
                ),
            },
            timeout=15,
        )
        if resp.status_code != 200:
            return await _fetch_datacite_metadata(doi, client)

        work = resp.json().get("message") or {}

        return {
            "crossref_type": work.get("type", ""),
            "title": (work.get("title") or [""])[0],
            "container_title": (work.get("container-title") or [""])[0],
            "authors": work.get("author") or [],
            "year": str(
                (work.get("published") or work.get("issued") or {})
                .get("date-parts", [[None]])[0][0] or ""
            ),
            "volume": work.get("volume", ""),
            "issue": work.get("issue", ""),
            "pages": work.get("page", ""),
            "publisher": work.get("publisher", ""),
            "issn": (work.get("ISSN") or [""])[0],
            "isbn": (work.get("ISBN") or [""])[0],
            "abstract": work.get("abstract", ""),
            "doi": doi,
            "url": work.get("URL", f"https://doi.org/{doi}"),
            "language": work.get("language", ""),
            "event_name": (work.get("event") or {}).get("name", ""),
            "edition": work.get("edition-number", ""),
        }
    except Exception as e:
        logger.warning("Crossref metadata fetch failed for %s: %s", doi, e)
        return await _fetch_datacite_metadata(doi, client)


async def _fetch_datacite_metadata(doi: str, client: httpx.AsyncClient) -> dict | None:
    """Resolve DataCite records, including arXiv DOIs, to our metadata shape."""
    try:
        response = await client.get(f"https://api.datacite.org/dois/{doi}", timeout=15)
        if response.status_code != 200:
            return None
        data = response.json().get("data", {}).get("attributes", {})
        title = next((t["title"] for t in data.get("titles", []) if t.get("title")), "")
        if not title:
            return None
        resource = (data.get("types") or {}).get("resourceTypeGeneral", "")
        kind = {"Preprint": "posted-content", "JournalArticle": "journal-article",
                "ConferencePaper": "proceedings-article", "Book": "book",
                "BookChapter": "book-chapter", "Dissertation": "dissertation",
                "Report": "report"}.get(resource, "other")
        if doi.lower().startswith("10.48550/arxiv."):
            kind = "posted-content"
        return {
            "title": title, "doi": doi, "crossref_type": kind,
            "authors": [{"family": a.get("familyName", ""), "given": a.get("givenName", ""),
                         "name": a.get("name", "")} for a in data.get("creators", [])],
            "year": str(data.get("publicationYear") or ""),
            "publisher": data.get("publisher") or "",
            "container_title": "arXiv" if doi.lower().startswith("10.48550/arxiv.") else "",
            "url": data.get("url") or f"https://doi.org/{doi}",
            "abstract": next((d.get("description", "") for d in data.get("descriptions", [])
                              if d.get("descriptionType") == "Abstract"), ""),
        }
    except Exception as exc:
        logger.warning("DataCite metadata fetch failed for %s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Item type mapping
# ---------------------------------------------------------------------------

_CROSSREF_TO_ZOTERO_TYPE: dict[str, str] = {
    "journal-article":     "journalArticle",
    "proceedings-article": "conferencePaper",
    "book-chapter":        "bookSection",
    "book":                "book",
    "monograph":           "book",
    "edited-book":         "book",
    "reference-book":      "book",
    "report":              "report",
    "dissertation":        "thesis",
    "posted-content":      "preprint",
    "dataset":             "document",
    "peer-review":         "journalArticle",
    "component":           "journalArticle",
    "reference-entry":     "encyclopediaArticle",
    "report-series":       "report",
    "other":               "document",
    "standard":            "standard",
}

_OPENALEX_TO_ZOTERO_TYPE: dict[str, str] = {
    "article":      "journalArticle",
    "book":         "book",
    "book-chapter": "bookSection",
    "dataset":      "document",
    "dissertation": "thesis",
    "editorial":    "journalArticle",
    "erratum":      "journalArticle",
    "letter":       "journalArticle",
    "paratext":     "document",
    "peer-review":  "journalArticle",
    "preprint":     "preprint",
    "review":       "journalArticle",
    "standard":     "standard",
    "other":        "document",
}


def _resolve_zotero_item_type(
    crossref_meta: "dict | None",
    openalex_type: "str | None" = None,
    source: str = "",
) -> str:
    """Determine the Zotero item type from available metadata."""
    if crossref_meta and crossref_meta.get("crossref_type"):
        ztype = _CROSSREF_TO_ZOTERO_TYPE.get(crossref_meta["crossref_type"], "document")
        # Refine: conference proceedings with an event name
        if ztype == "journalArticle" and crossref_meta.get("event_name"):
            ztype = "conferencePaper"
        return ztype

    if openalex_type:
        # Search results and callers may supply native Zotero item types.
        if openalex_type in set(_CROSSREF_TO_ZOTERO_TYPE.values()):
            return openalex_type
        return _OPENALEX_TO_ZOTERO_TYPE.get(openalex_type, _CROSSREF_TO_ZOTERO_TYPE.get(openalex_type, "document"))

    # Heuristic fallback
    src = source.lower()
    if "arxiv" in src or "biorxiv" in src or "medrxiv" in src or "ssrn" in src:
        return "preprint"

    return "journalArticle"


# ---------------------------------------------------------------------------
# Build Zotero item JSON
# ---------------------------------------------------------------------------

def _build_zotero_item(
    doi: str,
    item_type: str,
    crossref_meta: "dict | None",
    cached_meta: "dict | None",
    crossref_incomplete: bool = False,
) -> dict:
    """Build a Zotero item JSON payload from available metadata."""
    cr = crossref_meta or {}
    cm = cached_meta or {}

    # Strip JATS XML tags from Crossref abstracts
    abstract = cr.get("abstract", "")
    if abstract:
        abstract = re.sub(r"<[^>]+>", "", abstract).strip()

    tags = [{"tag": "auto-imported"}]
    if crossref_incomplete:
        tags.append({"tag": "metadata-incomplete"})

    item: dict = {
        "itemType": item_type,
        "title": cr.get("title") or cm.get("title", ""),
        "DOI": doi,
        "url": cr.get("url") or (f"https://doi.org/{doi}" if doi else cm.get("url", "")),
        "accessDate": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "abstractNote": abstract,
        "tags": tags,
        "creators": [],
    }

    # Authors
    if cr.get("authors"):
        for author in cr["authors"]:
            creator: dict = {"creatorType": "author"}
            if author.get("family"):
                creator["lastName"] = author["family"]
                creator["firstName"] = author.get("given", "")
            elif author.get("name"):
                creator["name"] = author["name"]
            else:
                continue
            item["creators"].append(creator)
    elif cm.get("authors"):
        for name in cm["authors"]:
            parts = name.rsplit(" ", 1)
            if len(parts) == 2:
                item["creators"].append({
                    "creatorType": "author",
                    "firstName": parts[0],
                    "lastName": parts[1],
                })
            elif parts[0]:
                item["creators"].append({
                    "creatorType": "author",
                    "lastName": parts[0],
                    "firstName": "",
                })

    # Date
    item["date"] = cr.get("year") or cm.get("year", "")

    # Type-specific fields
    if item_type == "journalArticle":
        item["publicationTitle"] = cr.get("container_title") or cm.get("venue", "")
        item["volume"] = cr.get("volume", "")
        item["issue"] = cr.get("issue", "")
        item["pages"] = cr.get("pages", "")
        item["ISSN"] = cr.get("issn", "")
        item["language"] = cr.get("language", "")

    elif item_type == "conferencePaper":
        item["conferenceName"] = cr.get("event_name", "")
        item["proceedingsTitle"] = cr.get("container_title") or cm.get("venue", "")
        item["pages"] = cr.get("pages", "")
        item["publisher"] = cr.get("publisher", "")

    elif item_type == "bookSection":
        item["bookTitle"] = cr.get("container_title", "")
        item["pages"] = cr.get("pages", "")
        item["publisher"] = cr.get("publisher", "")
        item["ISBN"] = cr.get("isbn", "")
        item["edition"] = cr.get("edition", "")

    elif item_type == "book":
        item["publisher"] = cr.get("publisher", "")
        item["ISBN"] = cr.get("isbn", "")
        item["edition"] = cr.get("edition", "")
        item["numPages"] = cr.get("pages", "")

    elif item_type == "preprint":
        item["repository"] = cr.get("container_title") or cm.get("venue", "")

    elif item_type == "thesis":
        item["university"] = cr.get("publisher", "")
        item["thesisType"] = ""

    elif item_type == "report":
        item["institution"] = cr.get("publisher", "")
        item["reportType"] = ""

    else:
        # Generic documents do not support publicationTitle or publisher.
        venue = cr.get("container_title") or cm.get("venue", "")
        if venue:
            item["extra"] = f"Published in: {venue}"

    # Drop empty string values to keep the payload clean
    return {k: v for k, v in item.items() if v != "" and v != []}


# ---------------------------------------------------------------------------
# Local API: create item and attach PDF
# ---------------------------------------------------------------------------

async def _create_zotero_item_local(item_data: dict) -> "tuple[str | None, str, int | None]":
    """Create a new item in Zotero via the local API.

    Returns ``(item_key, error_message, status_code)``.
    """
    if not zot_config.local_enabled:
        return None, "local API disabled", None
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{zot_config.local_base}/items",
                json=[item_data],
                headers={
                    "Content-Type": "application/json",
                    "Zotero-Allowed-Request": "1",
                },
            )
            if resp.status_code in (200, 201):
                result = resp.json()
                successful = result.get("successful") or {}
                if "0" in successful:
                    return successful["0"].get("key"), "", resp.status_code
                if isinstance(result, list) and result:
                    return result[0].get("key"), "", resp.status_code
            else:
                msg = f"{resp.status_code} {resp.text[:200]}"
                logger.warning("Zotero item creation failed: %s", msg)
                return None, msg, resp.status_code
    except (httpx.ConnectError, httpx.ConnectTimeout):
        logger.debug("Zotero local API not reachable for item creation")
        return None, "Zotero local API not reachable", None
    except Exception as e:
        logger.warning("Unexpected error creating Zotero item: %s", e)
        return None, str(e), None
    return None, "unknown item creation failure", None


async def _create_zotero_item_web(item_data: dict) -> "tuple[str | None, str, int | None]":
    """Create an item through the authenticated Zotero Web API."""
    if not zot_config.web_api_available:
        return None, "Zotero Web API credentials are not configured", None
    headers = {
        "Content-Type": "application/json",
        "Zotero-API-Key": zot_config.api_key,
        "Zotero-Write-Token": uuid.uuid4().hex,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"https://api.zotero.org{zot_config.library_prefix}/items",
                json=[item_data], headers=headers,
            )
        if resp.status_code in (200, 201):
            result = resp.json()
            successful = result.get("successful") or result.get("success") or {}
            value = successful.get("0")
            if isinstance(value, str):
                return value, "", resp.status_code
            if isinstance(value, dict) and value.get("key"):
                return value["key"], "", resp.status_code
        detail = f"{resp.status_code} {resp.text[:1000]}"
        logger.warning("Zotero Web API item creation failed: %s", detail)
        return None, detail, resp.status_code
    except httpx.RequestError as e:
        return None, f"Zotero Web API request failed: {e}", None


async def _create_zotero_item(item_data: dict) -> "tuple[str | None, str, int | None]":
    """Use the Web API consistently when configured; otherwise try local."""
    if zot_config.web_api_available:
        return await _create_zotero_item_web(item_data)
    errors: list[str] = []
    if zot_config.local_enabled and _local_api_reachable is not False:
        key, error, status = await _create_zotero_item_local(item_data)
        if key:
            return key, "", status
        errors.append(f"local: {error}")
    if zot_config.web_api_available:
        key, error, status = await _create_zotero_item_web(item_data)
        if key:
            return key, "", status
        errors.append(f"web: {error}")
    return None, "; ".join(errors) or "no writable Zotero API configured", None


def _generate_zotero_key() -> str:
    """Generate an 8-character Zotero-style alphanumeric item key."""
    chars = string.ascii_uppercase + string.digits
    return "".join(random.choices(chars, k=8))


async def _attach_pdf_local(
    parent_key: str,
    pdf_path: Path,
    filename: "str | None" = None,
) -> bool:
    """Copy a PDF into Zotero storage and create an attachment item.

    Steps:
    1. Generate a new 8-char key for the attachment.
    2. Create ~/Zotero/storage/{KEY}/ directory.
    3. Copy the PDF into that directory.
    4. POST an attachment item to the local API as a child of parent_key.
    """
    if not zot_config.local_enabled:
        return False

    storage_base = Path(zot_config.local_storage_path)
    if not storage_base.is_dir():
        logger.debug("Zotero storage dir not found: %s", storage_base)
        return False

    if not pdf_path.exists():
        logger.debug("PDF no longer on disk, cannot attach: %s", pdf_path)
        return False

    att_key = _generate_zotero_key()
    att_dir = storage_base / att_key

    # Build a safe filename
    raw_name = filename or pdf_path.name
    safe_name = "".join(c for c in raw_name if c.isalnum() or c in " .-_,").strip()
    if not safe_name:
        safe_name = "paper"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"

    try:
        att_dir.mkdir(parents=True, exist_ok=True)
        dest = att_dir / safe_name
        shutil.copy2(pdf_path, dest)
    except OSError as e:
        logger.warning("Failed to copy PDF to Zotero storage: %s", e)
        return False

    attachment_data = {
        "itemType": "attachment",
        "parentItem": parent_key,
        "linkMode": "imported_file",
        "title": safe_name,
        "contentType": "application/pdf",
        "charset": "",
        "filename": safe_name,
        "tags": [],
        "relations": {},
        "path": f"storage:{att_key}/{safe_name}",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{zot_config.local_base}/items",
                json=[attachment_data],
                headers={
                    "Content-Type": "application/json",
                    "Zotero-Allowed-Request": "1",
                },
            )
            if resp.status_code in (200, 201):
                logger.info(
                    "Attached PDF to Zotero item %s → storage/%s/%s",
                    parent_key, att_key, safe_name,
                )
                return True
            else:
                logger.warning(
                    "Attachment creation failed: %d %s",
                    resp.status_code, resp.text[:200],
                )
                shutil.rmtree(att_dir, ignore_errors=True)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        logger.debug("Zotero local API not reachable for PDF attachment")
        shutil.rmtree(att_dir, ignore_errors=True)
    except Exception as e:
        logger.warning("Unexpected error attaching PDF to Zotero: %s", e)
        shutil.rmtree(att_dir, ignore_errors=True)

    return False


async def _stream_zotero_upload(prefix: bytes, pdf_path: Path, suffix: bytes):
    yield prefix
    with pdf_path.open("rb") as stream:
        while chunk := stream.read(64 * 1024):
            yield chunk
    yield suffix


async def _attach_pdf_web(parent_key: str, pdf_path: Path, filename: str) -> tuple[bool, str]:
    """Create a child attachment and stream its bytes via Zotero File Storage."""
    if not zot_config.web_api_available:
        return False, "Zotero Web API credentials are not configured"
    safe_name = "".join(c for c in filename if c.isalnum() or c in " .-_,").strip() or "paper.pdf"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"
    attachment = {
        "itemType": "attachment",
        "parentItem": parent_key,
        "linkMode": "imported_file",
        "title": safe_name,
        "contentType": "application/pdf",
        "charset": "",
        "filename": safe_name,
        "tags": [],
        "relations": {},
    }
    # A previous upload may have created the attachment but failed while
    # sending bytes (quota/network). Reuse that item instead of duplicating it.
    attachment_key = None
    children = await zotero._web_api_get(f"/items/{parent_key}/children", {"format": "json"})
    if children is not None and children.status_code == 200:
        for child in children.json():
            data = child.get("data") or {}
            if (data.get("contentType") == "application/pdf"
                    and data.get("linkMode") == "imported_file"
                    and not data.get("deleted")):
                key = child.get("key") or data.get("key")
                if not data.get("md5") or (zotero_webdav.enabled() and not await zotero_webdav.has_file(key, data)):
                    attachment_key = key
                    break
    error = ""
    if not attachment_key:
        attachment_key, error, _ = await _create_zotero_item_web(attachment)
    if not attachment_key:
        return False, f"attachment item creation failed: {error}"

    if zotero_webdav.enabled():
        item = await zotero._web_api_get(f"/items/{attachment_key}", {"format": "json"})
        if item is None:
            return False, "could not read attachment metadata before WebDAV upload"
        return await zotero_webdav.upload(attachment_key, pdf_path, item.json()["data"])

    digest = hashlib.md5(usedforsecurity=False)
    with pdf_path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    file_headers = {
        "Zotero-API-Key": zot_config.api_key,
        "If-None-Match": "*",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    file_url = f"https://api.zotero.org{zot_config.library_prefix}/items/{attachment_key}/file"
    form = {
        "md5": digest.hexdigest(),
        "filename": safe_name,
        "filesize": str(pdf_path.stat().st_size),
        "mtime": str(int(pdf_path.stat().st_mtime * 1000)),
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            auth = await client.post(file_url, data=form, headers=file_headers)
            if auth.status_code != 200:
                return False, f"upload authorization failed: {auth.status_code} {auth.text[:1000]}"
            upload = auth.json()
            if upload.get("exists"):
                return True, ""
            prefix = str(upload.get("prefix") or "").encode()
            suffix = str(upload.get("suffix") or "").encode()
            upload_resp = await client.post(
                upload["url"],
                content=_stream_zotero_upload(prefix, pdf_path, suffix),
                headers={
                    "Content-Type": upload["contentType"],
                    "Content-Length": str(len(prefix) + pdf_path.stat().st_size + len(suffix)),
                },
            )
            if upload_resp.status_code != 201:
                return False, f"file upload failed: {upload_resp.status_code} {upload_resp.text[:1000]}"
            registered = await client.post(
                file_url, data={"upload": upload["uploadKey"]}, headers=file_headers,
            )
            if registered.status_code != 204:
                return False, f"upload registration failed: {registered.status_code} {registered.text[:1000]}"
        return True, ""
    except (OSError, KeyError, httpx.RequestError) as e:
        return False, f"Web API PDF upload failed: {e}"


async def _attach_pdf_to_item(
    parent_key: str,
    pdf_path: Path,
    filename: "str | None" = None,
) -> bool:
    """Attach locally when possible, otherwise use the Zotero Web API."""
    global _last_attachment_error
    _last_attachment_error = ""
    if (
        not zot_config.web_api_available
        and zot_config.local_enabled
        and _local_api_reachable is not False
        and await _attach_pdf_local(parent_key, pdf_path, filename)
    ):
        return True
    if zot_config.web_api_available:
        success, error = await _attach_pdf_web(parent_key, pdf_path, filename or pdf_path.name)
        if not success:
            logger.warning("Zotero Web API PDF attachment failed: %s", error)
            _last_attachment_error = error
        return success
    _last_attachment_error = "no writable Zotero attachment backend configured"
    return False


# ---------------------------------------------------------------------------
# Filename generation
# ---------------------------------------------------------------------------

async def _existing_item_filename(item_key: str) -> "str | None":
    """'Author - Year - Title.pdf' for a library item, instead of a cache hash."""
    try:
        response = await zotero._web_api_get(f"/items/{item_key}", {"format": "json"})
        if response is not None and response.status_code == 200:
            return _generate_pdf_filename(response.json().get("data") or {})
    except Exception as exc:
        logger.debug("Could not read %s for its filename: %s", item_key, exc)
    return None


def _generate_pdf_filename(item_data: dict) -> str:
    """Generate 'AuthorLastName - Year - Title.pdf' from Zotero item data."""
    parts = []
    creators = item_data.get("creators") or []
    if creators:
        first = creators[0]
        name = first.get("lastName") or first.get("name", "Unknown")
        if len(creators) > 1:
            name += " et al."
        parts.append(name)

    year = (item_data.get("date") or "")[:4]
    if year:
        parts.append(year)

    title = (item_data.get("title") or "")[:80]
    if title:
        parts.append(title)

    filename = " - ".join(parts) if parts else "paper"
    filename = "".join(c for c in filename if c.isalnum() or c in " .-_,").strip()
    return f"{filename}.pdf"


# ---------------------------------------------------------------------------
# Import orchestrator
# ---------------------------------------------------------------------------

async def _remember_imported_doi(doi: str, item_key: str, has_pdf: bool) -> None:
    """Publish imports immediately, without waiting for the next Mac mirror."""
    try:
        index = await zotero.get_doi_index()
        index[zotero._normalize_doi(doi)] = {
            "item_key": item_key,
            "attachment_key": None,
            "has_pdf": has_pdf,
            "has_fulltext": None,
        }
        zotero._save_index(index)
    except Exception as exc:
        logger.warning("Imported item %s, but DOI index update failed: %s", item_key, exc)


async def import_to_zotero(
    doi: str,
    pdf_path: Path | None,
    cached_article: CachedArticle,
) -> bool:
    """Import a web-fetched paper with metadata and an optional PDF.

    Returns True if the import succeeded or was skipped (already imported),
    False on failure.
    """
    if not config.auto_import_to_zotero:
        _record_attempt(doi, "guard", "skipped", "auto-import disabled")
        return False

    if not doi or not re.match(r"^10\.\d{4,9}/\S+$", zotero._normalize_doi(doi)):
        logger.debug("Skipping Zotero import: invalid or synthetic DOI %r", doi)
        _record_attempt(doi, "guard", "skipped", "no valid DOI")
        return False

    if not _is_web_fetched(cached_article.source):
        logger.debug("Skipping Zotero import for %s: source is Zotero", doi)
        _record_attempt(doi, "guard", "skipped", "source is Zotero")
        return False

    if not _identity_verified(cached_article):
        verdict = (cached_article.metadata or {}).get("identity") or {}
        _record_attempt(
            doi, "guard", "skipped",
            "document identity not verified as this DOI (" + str(verdict.get("status") or "unchecked") + ")",
        )
        # True: the job is complete (deliberately not imported), not retryable.
        return True

    if not zot_config.local_enabled and not zot_config.web_api_available:
        logger.debug("Skipping Zotero import: no writable API configured")
        _record_attempt(doi, "guard", "error", "no writable Zotero API configured")
        return False

    if pdf_path is not None and not pdf_path.exists():
        logger.debug("Skipping Zotero import for %s: PDF no longer on disk", doi)
        _record_attempt(doi, "guard", "error", "PDF missing from cache")
        return False

    _record_attempt(doi, "start", "queued", details={"pdf_path": str(pdf_path)})

    # Duplicate check
    existing = await _doi_exists_in_zotero(doi)
    if existing:
        item_key = existing.get("key")
        if item_key:
            if pdf_path is None:
                _record_attempt(doi, "metadata", "skipped", "already in Zotero")
                return True
            if not await _item_has_pdf_attachment(item_key):
                logger.info("DOI %s in Zotero without PDF — attaching", doi)
                success = await _attach_pdf_to_item(item_key, pdf_path, await _existing_item_filename(item_key))
                if success:
                    _record_attempt(doi, "attach_existing", "success")
                    await _remember_imported_doi(doi, item_key, True)
                else:
                    _record_attempt(doi, "attach_existing", "error", _last_attachment_error)
                return success
        logger.debug("DOI %s already in Zotero with PDF — skipping", doi)
        _record_attempt(doi, "duplicate", "skipped", "already in Zotero")
        if item_key:
            await _remember_imported_doi(doi, item_key, True)
        return True

    # Fetch rich metadata from Crossref
    crossref_meta = None
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        crossref_meta = await _fetch_crossref_metadata(doi, client)

    crossref_incomplete = crossref_meta is None

    # Determine item type
    item_type = _resolve_zotero_item_type(
        crossref_meta,
        source=cached_article.source,
    )
    if doi.lower().startswith("10.48550/arxiv."):
        item_type = "preprint"

    # Build the Zotero item payload
    item_data = _build_zotero_item(
        doi, item_type, crossref_meta, cached_article.metadata,
        crossref_incomplete=crossref_incomplete,
    )

    # Create the item via local API
    item_key, create_error, _ = await _create_zotero_item(item_data)
    if not item_key:
        logger.warning("Failed to create Zotero item for %s", doi)
        _record_attempt(doi, "create_item", "error", create_error or "create item failed")
        return False

    if pdf_path is None:
        _record_attempt(doi, "metadata", "success", details={"item_key": item_key})
        await _remember_imported_doi(doi, item_key, False)
        return True

    # Attach the PDF
    filename = _generate_pdf_filename(item_data)
    success = await _attach_pdf_to_item(item_key, pdf_path, filename)

    if success:
        logger.info("Imported %s into Zotero as %s (%s)", doi, item_key, item_type)
        _record_attempt(doi, "attach_pdf", "success", details={"item_key": item_key})
        await _remember_imported_doi(doi, item_key, True)
    else:
        logger.warning(
            "Created Zotero item %s but PDF attachment failed for %s", item_key, doi
        )
        _record_attempt(
            doi,
            "attach_pdf",
            "error",
            f"Created item {item_key} but attachment failed: {_last_attachment_error}",
        )

    return success


# ---------------------------------------------------------------------------
# Background import queue
# ---------------------------------------------------------------------------

@dataclass
class _ImportJob:
    doi: str
    pdf_path: Path | None
    cached_article: CachedArticle


_IMPORT_DELAY_SECONDS = 5
_IMPORT_BACKOFF_BASE_SECONDS = 5
_IMPORT_BACKOFF_MAX_SECONDS = 300
_IMPORT_MAX_ATTEMPTS = 8
_QUEUE_DB_PATH = config.pdf_cache_dir / "import_queue.sqlite"
_worker_task: "asyncio.Task | None" = None
_worker_wakeup: "asyncio.Event | None" = None


async def _ensure_queue_db() -> None:
    _QUEUE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS import_queue (
                doi TEXT PRIMARY KEY,
                pdf_path TEXT NOT NULL,
                source TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                queued_at TEXT NOT NULL,
                run_after TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT ''
            )
            """
        )
        await db.commit()


async def _queue_count() -> int:
    await _ensure_queue_db()
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT COUNT(*) AS cnt FROM import_queue")
        row = await cur.fetchone()
        return int(row["cnt"] if row else 0)


async def _enqueue_job(job: _ImportJob) -> None:
    await _ensure_queue_db()
    # Keep queued bytes outside the evictable download cache. The durable
    # queue must remain usable after restarts and prolonged API outages.
    pending_dir = _QUEUE_DB_PATH.parent / "pending_imports"
    pending_dir.mkdir(parents=True, exist_ok=True)
    durable_pdf = pending_dir / f"{hashlib.sha256(job.doi.encode()).hexdigest()}.pdf"
    if job.pdf_path is not None and job.pdf_path.resolve() != durable_pdf.resolve() and not durable_pdf.exists():
        def copy_pdf():
            temporary = durable_pdf.with_suffix(f".{uuid.uuid4().hex}.tmp")
            shutil.copy2(job.pdf_path, temporary)
            temporary.replace(durable_pdf)
        await asyncio.to_thread(copy_pdf)
    run_after = _utc_now() + timedelta(seconds=_IMPORT_DELAY_SECONDS)
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO import_queue
                (doi, pdf_path, source, metadata_json, queued_at, run_after, attempts, last_error)
            VALUES (?, ?, ?, ?, ?, ?, 0, '')
            ON CONFLICT(doi) DO UPDATE SET
                pdf_path=CASE WHEN excluded.pdf_path='' THEN import_queue.pdf_path ELSE excluded.pdf_path END,
                source=excluded.source,
                metadata_json=excluded.metadata_json
            """,
            (
                job.doi,
                str(durable_pdf) if job.pdf_path is not None else "",
                job.cached_article.source,
                json.dumps(job.cached_article.metadata or {}),
                _iso_utc(),
                _iso_utc(run_after),
            ),
        )
        await db.commit()


async def _get_due_job() -> dict | None:
    await _ensure_queue_db()
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT doi, pdf_path, source, metadata_json, queued_at, run_after, attempts, last_error
            FROM import_queue
            WHERE run_after <= ?
            ORDER BY run_after ASC
            LIMIT 1
            """,
            (_iso_utc(),),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def _delete_job(doi: str) -> None:
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        await db.execute("DELETE FROM import_queue WHERE doi = ?", (doi,))
        await db.commit()
    pending = _QUEUE_DB_PATH.parent / "pending_imports" / f"{hashlib.sha256(doi.encode()).hexdigest()}.pdf"
    pending.unlink(missing_ok=True)


async def _reschedule_job(doi: str, attempts: int, last_error: str) -> None:
    backoff = min(
        3600 if attempts >= _IMPORT_MAX_ATTEMPTS else _IMPORT_BACKOFF_MAX_SECONDS,
        _IMPORT_BACKOFF_BASE_SECONDS * (2 ** min(attempts, 10)),
    )
    run_after = _utc_now() + timedelta(seconds=backoff)
    async with aiosqlite.connect(_QUEUE_DB_PATH) as db:
        await db.execute(
            """
            UPDATE import_queue
            SET attempts = ?,
                last_error = ?,
                run_after = ?
            WHERE doi = ?
            """,
            (attempts, last_error, _iso_utc(run_after), doi),
        )
        await db.commit()


def enqueue_zotero_import(
    doi: str,
    pdf_path: Path | None,
    cached_article: CachedArticle,
) -> None:
    """Add a paper to the background import queue. Non-blocking.

    Call this from _cache_pdf_and_return after a successful web fetch.
    """
    if not config.auto_import_to_zotero:
        return
    if not doi or not re.match(r"^10\.\d{4,9}/\S+$", zotero._normalize_doi(doi)):
        return
    if not _is_web_fetched(cached_article.source):
        return
    if (cached_article.source or "").lower().startswith("fallback") and not config.fallback_auto_import:
        return
    if not _identity_verified(cached_article):
        return
    if pdf_path is not None and not pdf_path.exists():
        return

    doi = zotero._normalize_doi(doi)
    job = _ImportJob(doi=doi, pdf_path=pdf_path, cached_article=cached_article)
    _record_attempt(doi, "enqueue", "queued", details={"pdf_path": str(pdf_path)})

    try:
        loop = asyncio.get_running_loop()
        async def persist_and_wake():
            try:
                await _enqueue_job(job)
                _ensure_worker_running()
                if _worker_wakeup is not None:
                    _worker_wakeup.set()
            except Exception as exc:
                _record_attempt(doi, "enqueue", "error", str(exc))
                logger.exception("Could not persist Zotero import for %s", doi)
        loop.create_task(persist_and_wake())
    except RuntimeError:
        # No running event loop (e.g. some unit tests)
        pass


def _ensure_worker_running() -> None:
    """Start the persistent queue worker once per process."""
    global _worker_task, _worker_wakeup

    # The worker rechecks denied permissions periodically without consuming
    # queued jobs, so an existing key can be granted writes without a restart.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    if _worker_wakeup is None:
        _worker_wakeup = asyncio.Event()

    if _worker_task and not _worker_task.done():
        return

    _worker_task = asyncio.create_task(_worker_loop())


async def _worker_loop() -> None:
    """Process persistent import jobs with retry/backoff."""
    await _ensure_queue_db()
    while True:
        try:
            if _write_probe_result.get("state") == "denied":
                checked = datetime.fromisoformat(_write_probe_result.get("checked_at") or "1970-01-01T00:00:00+00:00")
                if _utc_now() - checked >= timedelta(minutes=5):
                    await _probe_local_write_access()
                if _write_probe_result.get("state") == "denied":
                    await asyncio.sleep(10)
                    continue
            job = await _get_due_job()
            if not job:
                if _worker_wakeup is None:
                    await asyncio.sleep(2)
                else:
                    _worker_wakeup.clear()
                    await asyncio.wait_for(_worker_wakeup.wait(), timeout=2.0)
                continue

            doi = job["doi"]
            pdf_path = Path(job["pdf_path"]) if job["pdf_path"] else None
            metadata = json.loads(job.get("metadata_json") or "{}")
            cached_article = CachedArticle(
                doi=doi,
                text="",
                source=job.get("source") or "web",
                sections=[],
                section_detection="unknown",
                word_count=0,
                metadata=metadata,
            )

            try:
                ok = await import_to_zotero(doi, pdf_path, cached_article)
            except Exception as exc:
                _record_attempt(doi, "import", "error", str(exc))
                ok = False
            if ok:
                await _delete_job(doi)
                continue

            attempts = int(job.get("attempts") or 0) + 1
            last_error = _latest_error_by_doi.get(doi, "auto-import failed")
            if attempts >= _IMPORT_MAX_ATTEMPTS:
                _record_attempt(doi, "retry_later", "error", last_error, {"attempts": attempts})
            await _reschedule_job(doi, attempts, last_error)
        except TimeoutError:
            continue
        except Exception as e:
            logger.warning("Zotero auto-import worker error: %s", e)
            await asyncio.sleep(2)
