"""Direct read-only access to Zotero's local SQLite database.

This module provides the fastest possible search and retrieval path by
reading the synced zotero.sqlite file directly — no API calls, no running
Zotero instance required. It supports:

  - Full metadata search (title, creators, DOI, abstract, tags, fulltext)
  - DOI lookup (instant, via SQL — no index building needed)
  - Fulltext search using Zotero's word index (fulltextItemWords)
  - Group library support (all libraries in a single DB)
  - Attachment/PDF resolution via local storage, local WebDAV dir, or WebDAV HTTP

IMPORTANT: The database is opened READ-ONLY. This module never writes to
zotero.sqlite. Zotero's documentation explicitly warns against writing.

All database access uses ``aiosqlite`` for native async I/O, eliminating
the thread-pool overhead that ``asyncio.to_thread()`` + ``sqlite3`` incurs
on every query.

Typical Zotero data directory layout:
  ~/Zotero/
    zotero.sqlite          ← main database (metadata + fulltext word index)
    storage/
      ABCD1234/            ← attachment folders (8-char keys)
        paper.pdf
        .zotero-ft-cache   ← cached fulltext plain text

The .zotero-ft-cache files in storage/ contain the full extracted text
of PDFs, which is what Zotero uses for its fulltext search index. We can
read these directly for instant fulltext retrieval without PDF parsing.

WebDAV local path:
  If your WebDAV server (e.g. self-hosted Nextcloud) stores the zotero/
  directory locally, set ZOTERO_WEBDAV_LOCAL_PATH to that directory.
  This avoids HTTP round-trips entirely — reads <key>.zip directly from disk.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import aiosqlite
import httpx

from .config import config as app_config
from .models import (
    AttachmentInfo, Creator, FulltextInfo, LEGAL_ITEM_TYPES, LibraryInfo,
    PaperContent, ZoteroItem,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class ZoteroSQLiteConfig:
    """Configuration for direct SQLite access."""

    def __init__(self):
        self.db_path = str(Path(os.getenv(
            "ZOTERO_SQLITE_PATH",
            str(Path.home() / "Zotero" / "zotero.sqlite"),
        )).expanduser())
        self.storage_path = str(Path(os.getenv(
            "ZOTERO_LOCAL_STORAGE",
            str(Path.home() / "Zotero" / "storage"),
        )).expanduser())
        self.webdav_url = os.getenv("ZOTERO_WEBDAV_URL", "")
        self.webdav_user = os.getenv("ZOTERO_WEBDAV_USER", "")
        self.webdav_pass = os.getenv("ZOTERO_WEBDAV_PASS", "")
        # Local WebDAV directory — if the WebDAV server (e.g. Nextcloud)
        # stores zotero/<key>.zip on this machine, point here to skip HTTP.
        self.webdav_local_path = os.getenv("ZOTERO_WEBDAV_LOCAL_PATH", "")

    @property
    def available(self) -> bool:
        p = Path(self.db_path)
        return p.exists() and p.is_file()

    @property
    def webdav_http_available(self) -> bool:
        return bool(self.webdav_url)

    @property
    def webdav_local_available(self) -> bool:
        if not self.webdav_local_path:
            return False
        return Path(self.webdav_local_path).is_dir()


sqlite_config = ZoteroSQLiteConfig()


# ---------------------------------------------------------------------------
# Shadow copy — fallback for when Zotero holds an exclusive lock
# ---------------------------------------------------------------------------

# Zotero uses PRAGMA locking_mode=EXCLUSIVE on its main database to prevent
# external writers from corrupting it. This blocks even read-only connections
# from other processes while Zotero is running, regardless of journal mode.
#
# Solution: keep a shadow copy of zotero.sqlite in the MCP cache directory.
# Whenever we successfully connect to the primary (Zotero is closed), we
# refresh the shadow in the background. When the primary is locked (Zotero
# is open), we fall back to the shadow silently.
#
# The shadow is at most one "Zotero-closed" cycle out of date, which is fine
# for search. The SQLite backup API guarantees a consistent copy even if the
# source has an open read connection.

def _shadow_path() -> Path:
    return app_config.pdf_cache_dir.parent / "zotero-shadow.sqlite"


# Backup throttle: a shadow copy is a fallback for when Zotero is locked, so
# being a few minutes stale is fine.  Without coalescing, a hot search path
# makes one connection per result and stacks dozens of multi-MB backups in
# parallel — enough to OOM the container.
_SHADOW_REFRESH_INTERVAL_SEC = 300.0
_shadow_last_refresh: float = 0.0
_shadow_refresh_in_flight: bool = False
_shadow_lock = threading.Lock()


def _do_backup(src_path: str, dst_path: Path) -> None:
    """Synchronous SQLite backup — runs in a thread."""
    global _shadow_last_refresh, _shadow_refresh_in_flight
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_suffix(".tmp")
    try:
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=5)
        dst = sqlite3.connect(str(tmp))
        src.backup(dst, pages=256)   # 256 pages ≈ 1 MB per step
        src.close()
        dst.close()
        tmp.replace(dst_path)        # atomic rename
        logger.info("Zotero shadow copy updated: %s", dst_path)
    except Exception as e:
        logger.debug("Shadow copy failed (non-fatal): %s", e)
        tmp.unlink(missing_ok=True)
    finally:
        with _shadow_lock:
            _shadow_last_refresh = time.monotonic()
            _shadow_refresh_in_flight = False


def _maybe_schedule_shadow_refresh(src_path: str, dst_path: Path) -> None:
    """Fire a shadow backup at most once per ``_SHADOW_REFRESH_INTERVAL_SEC``.

    Coalesces concurrent callers and skips when the shadow is already fresh
    enough — without this, a single user search can stack dozens of parallel
    multi-MB backups and OOM the container.
    """
    global _shadow_refresh_in_flight
    now = time.monotonic()
    with _shadow_lock:
        if _shadow_refresh_in_flight:
            return
        if now - _shadow_last_refresh < _SHADOW_REFRESH_INTERVAL_SEC:
            return
        _shadow_refresh_in_flight = True
    try:
        asyncio.get_event_loop().run_in_executor(
            None, _do_backup, src_path, dst_path,
        )
    except Exception:
        with _shadow_lock:
            _shadow_refresh_in_flight = False


# ---------------------------------------------------------------------------
# Database connection (read-only, shadow fallback)
# ---------------------------------------------------------------------------

async def _get_connection() -> aiosqlite.Connection:
    """Open a read-only aiosqlite connection.

    Strategy:
      1. Try the primary zotero.sqlite with a short timeout (3 s).
      2. If it's locked (Zotero has an exclusive lock), fall back to the
         shadow copy at ~/.cache/academic-mcp/zotero-shadow.sqlite.
      3. When the primary succeeds, schedule a background shadow refresh so
         the shadow stays current for the next time Zotero is open.
    """
    shadow = _shadow_path()
    snapshot = (Path(sqlite_config.db_path).parent / ".last-sync").is_file()
    uri_primary = Path(sqlite_config.db_path).resolve().as_uri() + "?mode=ro"
    if snapshot:
        uri_primary += "&immutable=1"

    # ── Attempt 1: primary DB ────────────────────────────────────────────
    conn = None
    try:
        conn = await aiosqlite.connect(uri_primary, uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        await conn.execute("PRAGMA query_only=ON")
        # Probe: verify data reads actually work, not just the connection.
        # Zotero's exclusive lock blocks data reads but not the connect or
        # simple PRAGMAs, so without this the fallback never fires.
        await conn.execute("SELECT 1 FROM libraries LIMIT 1")
        # Primary is genuinely readable — schedule shadow refresh in background
        # (throttled + coalesced so a hot search path doesn't OOM the container).
        # The sync script publishes immutable snapshots by atomic rename and
        # marks their directory with .last-sync. Another periodic shadow copy
        # of that mirror adds disk I/O without improving availability.
        _dir = Path(sqlite_config.db_path).parent
        if not (_dir / ".last-sync").is_file() and not (_dir / ".api-mirror").is_file():
            # The API mirror is written in WAL mode by this process and is
            # never locked by a desktop Zotero, so it needs no shadow.
            _maybe_schedule_shadow_refresh(sqlite_config.db_path, shadow)
        return conn
    except Exception as e:
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass
        msg = str(e).lower()
        if "locked" not in msg and "busy" not in msg:
            raise  # unexpected error — propagate

    # ── Attempt 2: shadow copy ───────────────────────────────────────────
    if shadow.exists():
        logger.info(
            "Primary Zotero DB locked (Zotero is probably open); "
            "using shadow copy %s", shadow
        )
        uri_shadow = f"file:{shadow}?mode=ro"
        conn = await aiosqlite.connect(uri_shadow, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        await conn.execute("PRAGMA query_only=ON")
        return conn

    raise RuntimeError(
        "Zotero database is locked and no shadow copy exists yet. "
        "Close Zotero, then run refresh_zotero_index once to create the shadow."
    )


# ---------------------------------------------------------------------------
# Field ID resolution (cached in-process)
# ---------------------------------------------------------------------------

_field_ids: dict[str, int] = {}


async def _get_field_id(conn: aiosqlite.Connection, field_name: str) -> Optional[int]:
    if not _field_ids:
        for table in ("fields", "fieldsCombined"):
            try:
                cursor = await conn.execute(
                    f"SELECT fieldID, fieldName FROM {table}"
                )
                rows = await cursor.fetchall()
                for r in rows:
                    _field_ids.setdefault(r["fieldName"], r["fieldID"])
            except Exception:
                pass
    return _field_ids.get(field_name)


# ---------------------------------------------------------------------------
# Library enumeration
# ---------------------------------------------------------------------------

async def _get_all_libraries(conn: aiosqlite.Connection) -> list[LibraryInfo]:
    cursor = await conn.execute("""
        SELECT l.libraryID, l.type,
               COALESCE(g.name, 'My Library') AS name,
               g.groupID
        FROM libraries l
        LEFT JOIN groups g ON l.libraryID = g.libraryID
        ORDER BY l.libraryID
    """)
    rows = await cursor.fetchall()
    return [
        LibraryInfo(
            libraryID=r["libraryID"], type=r["type"],
            name=r["name"], groupID=r["groupID"],
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Item field value retrieval
# ---------------------------------------------------------------------------

async def _get_item_fields(conn: aiosqlite.Connection, item_id: int) -> dict[str, str]:
    cursor = await conn.execute("""
        SELECT f.fieldName, idv.value
        FROM itemData id
        JOIN fields f ON id.fieldID = f.fieldID
        JOIN itemDataValues idv ON id.valueID = idv.valueID
        WHERE id.itemID = ?
    """, (item_id,))
    rows = await cursor.fetchall()
    return {r["fieldName"]: r["value"] for r in rows}


async def _get_item_creators(conn: aiosqlite.Connection, item_id: int) -> list[Creator]:
    cursor = await conn.execute("""
        SELECT c.firstName, c.lastName, ct.creatorType
        FROM itemCreators ic
        JOIN creators c ON ic.creatorID = c.creatorID
        JOIN creatorTypes ct ON ic.creatorTypeID = ct.creatorTypeID
        WHERE ic.itemID = ?
        ORDER BY ic.orderIndex
    """, (item_id,))
    rows = await cursor.fetchall()
    return [
        Creator(firstName=r["firstName"], lastName=r["lastName"],
                creatorType=r["creatorType"])
        for r in rows
    ]


async def _get_item_tags(conn: aiosqlite.Connection, item_id: int) -> list[str]:
    cursor = await conn.execute("""
        SELECT t.name FROM itemTags it
        JOIN tags t ON it.tagID = t.tagID
        WHERE it.itemID = ?
    """, (item_id,))
    rows = await cursor.fetchall()
    return [r["name"] for r in rows]


# ---------------------------------------------------------------------------
# PDF attachment resolution
# ---------------------------------------------------------------------------

async def _get_pdf_attachment(conn: aiosqlite.Connection, item_id: int) -> Optional[AttachmentInfo]:
    cursor = await conn.execute("""
        SELECT ia.itemID, i.key, ia.path, ia.linkMode
        FROM itemAttachments ia
        JOIN items i ON ia.itemID = i.itemID
        WHERE ia.parentItemID = ?
          AND ia.contentType = 'application/pdf'
          AND ia.itemID NOT IN (SELECT itemID FROM deletedItems)
        ORDER BY ia.itemID
    """, (item_id,))
    rows = await cursor.fetchall()
    trashed = _trashed_since_sync([row["key"] for row in rows])
    for row in rows:
        if row["key"] in trashed:
            continue
        return AttachmentInfo(
            itemID=row["itemID"], key=row["key"],
            path=row["path"] or "", linkMode=row["linkMode"] or 0,
        )
    return None


def _trashed_since_sync(keys: list[str]) -> set[str]:
    """Attachments trashed in Zotero since the mirror was last synced."""
    if not keys:
        return set()
    try:
        from .zotero_catalog import trashed_keys
        return trashed_keys(keys)
    except Exception as e:
        logger.debug("Catalog trash check failed: %s", e)
        return set()


# ---------------------------------------------------------------------------
# Fulltext retrieval — .zotero-ft-cache files
# ---------------------------------------------------------------------------

def _get_fulltext_from_cache(attachment_key: str) -> Optional[str]:
    """Read the .zotero-ft-cache file, capped at the context limit.

    Some OCR'd textbooks produce ft-cache files exceeding 50–100 MB.
    Reading the whole file into RAM only to truncate it later is wasteful,
    so we stop at ``max_context_length`` characters.
    """
    cache_path = Path(sqlite_config.storage_path) / attachment_key / ".zotero-ft-cache"
    try:
        if cache_path.exists():
            with open(cache_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read(app_config.max_context_length)
    except OSError as e:
        logger.debug("Failed to read ft-cache for %s: %s", attachment_key, e)
    return None


# ---------------------------------------------------------------------------
# PDF retrieval — return Path (zero-copy), never bytes
# ---------------------------------------------------------------------------

def _get_pdf_path_from_local_storage(attachment_key: str) -> Optional[Path]:
    """Return the Path to a locally stored PDF (no bytes loaded)."""
    storage_dir = Path(sqlite_config.storage_path) / attachment_key
    try:
        if not storage_dir.exists():
            return None
        for f in storage_dir.iterdir():
            if f.suffix.lower() == ".pdf" and f.is_file():
                return f
    except OSError as e:
        logger.debug("Failed to find local PDF for %s: %s", attachment_key, e)
    return None


# Zotero linkMode constants — see Zotero source: chrome/content/zotero/xpcom/data/item.js
_LINK_MODE_IMPORTED_FILE = 0
_LINK_MODE_IMPORTED_URL = 1
_LINK_MODE_LINKED_FILE = 2  # file lives at an absolute path; Zotero just references it
_LINK_MODE_LINKED_URL = 3


def _resolve_attachment_pdf_path(att: "AttachmentInfo") -> Optional[Path]:
    """Resolve the PDF path for an attachment, handling all linkMode flavours.

    - linkMode 0/1 (IMPORTED_FILE / IMPORTED_URL): file in storage/{key}/.
      Path column may carry a ``storage:filename.pdf`` hint we prefer; otherwise
      we pick the first PDF in the directory.
    - linkMode 2 (LINKED_FILE): file lives at the absolute path stored in the
      ``path`` column (sometimes prefixed ``attachments:``).  Zotero/storage
      will not contain the file at all.
    - linkMode 3 (LINKED_URL): nothing on disk, give up.
    """
    if att.linkMode == _LINK_MODE_LINKED_URL:
        return None
    if att.linkMode == _LINK_MODE_LINKED_FILE and att.path:
        raw = att.path
        if raw.startswith("attachments:"):
            raw = raw[len("attachments:"):]
        p = Path(raw).expanduser()
        try:
            if p.is_file() and p.suffix.lower() == ".pdf":
                return p
        except OSError:
            pass
        return None
    # IMPORTED_FILE / IMPORTED_URL — in storage/{key}/
    storage_dir = Path(sqlite_config.storage_path) / att.key
    try:
        if not storage_dir.exists():
            return None
        if att.path and att.path.startswith("storage:"):
            named = storage_dir / att.path[len("storage:"):]
            if named.is_file() and named.suffix.lower() == ".pdf":
                return named
        for f in storage_dir.iterdir():
            if f.suffix.lower() == ".pdf" and f.is_file():
                return f
    except OSError as e:
        logger.debug("Failed to find local PDF for %s: %s", att.key, e)
    return None


# Maximum bytes we'll extract from a single zip member.  Anything larger
# than this is almost certainly not a legitimate academic PDF (or is a
# zip bomb).  150 MB is generous — most papers are well under 50 MB.
_MAX_EXTRACTED_BYTES = 150 * 1024 * 1024


def _extract_pdf_from_zip_to_path(zip_path: Path, dest: Path) -> Optional[Path]:
    """Extract a PDF from a Zotero WebDAV zip to *dest*, returning the Path.

    Falls back to treating the file as a raw PDF if it is not a valid zip.
    Enforces a size cap (``_MAX_EXTRACTED_BYTES``) to guard against zip bombs.
    """
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for name in zf.namelist():
                with zf.open(name) as member:
                    header = member.read(5)
                    if header == b"%PDF-":
                        written = 0
                        with open(dest, "wb") as out:
                            out.write(header)
                            written += len(header)
                            while True:
                                block = member.read(65536)
                                if not block:
                                    break
                                written += len(block)
                                if written > _MAX_EXTRACTED_BYTES:
                                    logger.warning(
                                        "Zip member %r in %s exceeds %d MB "
                                        "size limit — aborting extraction "
                                        "(possible zip bomb)",
                                        name, zip_path.name,
                                        _MAX_EXTRACTED_BYTES // (1024 * 1024),
                                    )
                                    # Clean up the partial file
                                    out.close()
                                    dest.unlink(missing_ok=True)
                                    return None
                                out.write(block)
                        return dest
    except zipfile.BadZipFile:
        # Might be a raw PDF rather than a zip
        try:
            with open(zip_path, "rb") as f:
                if f.read(5) == b"%PDF-":
                    zip_path.rename(dest)
                    return dest
        except OSError:
            pass
    return None


def _get_pdf_path_from_webdav_local(attachment_key: str) -> Optional[Path]:
    """Read PDF from a locally-mounted WebDAV directory, extracting to cache.

    When the WebDAV server (e.g. Nextcloud) stores zotero/<key>.zip on the
    same machine, we skip HTTP entirely and read the zip from disk.
    """
    if not sqlite_config.webdav_local_available:
        return None
    zip_path = Path(sqlite_config.webdav_local_path) / f"{attachment_key}.zip"
    try:
        if not zip_path.exists():
            return None
        dest = app_config.pdf_cache_dir / f"sqlite_webdav_local_{attachment_key}.pdf"
        if dest.exists():
            return dest
        return _extract_pdf_from_zip_to_path(zip_path, dest)
    except OSError as e:
        logger.debug("Local WebDAV read failed for %s: %s", attachment_key, e)
    return None


async def _get_pdf_path_from_webdav_http(attachment_key: str) -> Optional[Path]:
    """Fetch PDF from WebDAV over HTTP, streaming zip to disk then extracting."""
    if not sqlite_config.webdav_http_available:
        return None
    dest = app_config.pdf_cache_dir / f"sqlite_webdav_http_{attachment_key}.pdf"
    if dest.exists():
        return dest
    zip_url = urljoin(
        sqlite_config.webdav_url.rstrip("/") + "/",
        f"{attachment_key}.zip",
    )
    auth = (
        (sqlite_config.webdav_user, sqlite_config.webdav_pass)
        if sqlite_config.webdav_user else None
    )
    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            async with client.stream("GET", zip_url, auth=auth) as resp:
                if resp.status_code != 200:
                    return None
                # Stream to a temp zip file on disk
                fd, tmp_name = tempfile.mkstemp(
                    dir=app_config.pdf_cache_dir, suffix=".zip.tmp",
                )
                tmp_zip = Path(tmp_name)
                try:
                    with open(fd, "wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            f.write(chunk)
                    return _extract_pdf_from_zip_to_path(tmp_zip, dest)
                finally:
                    tmp_zip.unlink(missing_ok=True)
    except httpx.HTTPStatusError as e:
        logger.debug("WebDAV HTTP error for %s: %s", attachment_key, e)
    except httpx.RequestError as e:
        logger.debug("WebDAV request failed for %s: %s", attachment_key, e)
    return None


# ---------------------------------------------------------------------------
# Fulltext index info
# ---------------------------------------------------------------------------

async def _get_fulltext_info(
    conn: aiosqlite.Connection, attachment_item_id: int,
) -> Optional[FulltextInfo]:
    cursor = await conn.execute("""
        SELECT indexedPages, totalPages, indexedChars, totalChars, version
        FROM fulltextItems WHERE itemID = ?
    """, (attachment_item_id,))
    row = await cursor.fetchone()
    if row:
        return FulltextInfo(
            indexedPages=row["indexedPages"], totalPages=row["totalPages"],
            indexedChars=row["indexedChars"], totalChars=row["totalChars"],
            version=row["version"],
        )
    return None


# ---------------------------------------------------------------------------
# Core: Build a ZoteroItem from an itemID
# ---------------------------------------------------------------------------

async def _build_item(conn: aiosqlite.Connection, item_id: int) -> Optional[ZoteroItem]:
    cursor = await conn.execute("""
        SELECT i.itemID, i.key, i.libraryID, it.typeName,
               i.dateAdded, i.dateModified
        FROM items i
        JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
        WHERE i.itemID = ?
    """, (item_id,))
    item_row = await cursor.fetchone()
    if not item_row:
        return None

    fields = await _get_item_fields(conn, item_id)
    creators = await _get_item_creators(conn, item_id)
    tags = await _get_item_tags(conn, item_id)

    cursor = await conn.execute("""
        SELECT l.type, COALESCE(g.name, 'My Library') AS name, g.groupID
        FROM libraries l
        LEFT JOIN groups g ON l.libraryID = g.libraryID
        WHERE l.libraryID = ?
    """, (item_row["libraryID"],))
    lib_row = await cursor.fetchone()

    # Title and date live in type-specific fields for some item types: legal
    # cases use caseName/dateDecided, statutes nameOfAct/dateEnacted. Fall back
    # through these so legal materials get a proper title and a date when one
    # was entered (without being excluded when it wasn't).
    title = fields.get("title") or fields.get("caseName") or fields.get("nameOfAct") or ""
    date = (
        fields.get("date")
        or fields.get("dateDecided")
        or fields.get("dateEnacted")
        or ""
    )

    return ZoteroItem(
        itemID=item_id, key=item_row["key"],
        libraryID=item_row["libraryID"],
        libraryName=lib_row["name"] if lib_row else "Unknown",
        libraryType=lib_row["type"] if lib_row else "unknown",
        groupID=lib_row["groupID"] if lib_row else None,
        itemType=item_row["typeName"],
        title=title,
        DOI=fields.get("DOI", ""),
        url=fields.get("url", ""),
        date=date,
        abstractNote=fields.get("abstractNote", ""),
        publicationTitle=fields.get("publicationTitle", ""),
        creators=creators, tags=tags,
        extra=fields.get("extra", ""),
        dateAdded=item_row["dateAdded"],
        dateModified=item_row["dateModified"],
        fields=fields,
    )


async def _legal_type_ids(conn: aiosqlite.Connection) -> list[int]:
    """itemTypeIDs for legal materials (case/statute/bill/hearing)."""
    ph = ",".join("?" * len(LEGAL_ITEM_TYPES))
    cursor = await conn.execute(
        f"SELECT itemTypeID FROM itemTypes WHERE typeName IN ({ph})",
        tuple(LEGAL_ITEM_TYPES),
    )
    rows = await cursor.fetchall()
    return [r["itemTypeID"] for r in rows]


async def _excluded_type_ids(conn: aiosqlite.Connection) -> list[int]:
    cursor = await conn.execute("""
        SELECT itemTypeID FROM itemTypes
        WHERE typeName IN ('attachment', 'note', 'annotation')
    """)
    rows = await cursor.fetchall()
    ids = [r["itemTypeID"] for r in rows]
    return ids if ids else [14, 1, 36]


# ---------------------------------------------------------------------------
# Search: by DOI
# ---------------------------------------------------------------------------

async def search_by_doi(doi: str) -> Optional[ZoteroItem]:
    """Look up an item by DOI.

    Libraries often hold the same work two or three times. The copy chosen is
    the one most likely to have the right file: an item with a PDF attachment,
    added by the user rather than by auto-import, oldest first.
    """
    if not sqlite_config.available:
        return None
    doi_clean = (
        doi.lower()
        .replace("https://doi.org/", "")
        .replace("http://doi.org/", "")
        .strip()
    )
    conn = await _get_connection()
    try:
        doi_fid = await _get_field_id(conn, "DOI")
        if doi_fid is None:
            return None

        cursor = await conn.execute("""
            SELECT id.itemID FROM itemData id
            JOIN itemDataValues idv ON id.valueID = idv.valueID
            WHERE id.fieldID = ? AND LOWER(TRIM(idv.value)) = ?
              AND id.itemID NOT IN (SELECT itemID FROM deletedItems)
        """, (doi_fid, doi_clean))
        ids = [row["itemID"] for row in await cursor.fetchall()]

        if not ids:
            extra_fid = await _get_field_id(conn, "extra")
            if extra_fid:
                cursor = await conn.execute("""
                    SELECT id.itemID FROM itemData id
                    JOIN itemDataValues idv ON id.valueID = idv.valueID
                    WHERE id.fieldID = ? AND LOWER(idv.value) LIKE ?
                      AND id.itemID NOT IN (SELECT itemID FROM deletedItems)
                """, (extra_fid, f"%{doi_clean}%"))
                ids = [row["itemID"] for row in await cursor.fetchall()]

        if not ids:
            return None
        ranked = await _rank_items(conn, ids)
        return ranked[0][0] if ranked else None
    except Exception as e:
        logger.warning("SQLite DOI lookup failed: %s", e)
        return None
    finally:
        await conn.close()


def _isbn10_of(isbn13: str) -> str | None:
    if not isbn13.startswith("978") or len(isbn13) != 13:
        return None
    core = isbn13[3:12]
    check = (11 - sum((10 - i) * int(c) for i, c in enumerate(core)) % 11) % 11
    return core + ("X" if check == 10 else str(check))


async def search_by_isbn(isbn13: str) -> Optional[ZoteroItem]:
    """The library's best copy of the book with this (normalised) ISBN-13.

    Zotero's ISBN field is free text, often hyphenated and holding several
    ISBNs (print, e-book, ISBN-10), so candidates are matched on the digits
    and confirmed by parsing the field.
    """
    if not sqlite_config.available or not isbn13:
        return None
    from .fallback_service import isbns_in

    forms = [f for f in (isbn13, _isbn10_of(isbn13)) if f]
    conn = await _get_connection()
    try:
        fid = await _get_field_id(conn, "ISBN")
        if fid is None:
            return None
        ids: list[int] = []
        for form in forms:
            cursor = await conn.execute("""
                SELECT id.itemID, idv.value FROM itemData id
                JOIN itemDataValues idv ON id.valueID = idv.valueID
                WHERE id.fieldID = ?
                  AND UPPER(REPLACE(REPLACE(idv.value, '-', ''), ' ', '')) LIKE ?
                  AND id.itemID NOT IN (SELECT itemID FROM deletedItems)
            """, (fid, f"%{form}%"))
            for row in await cursor.fetchall():
                if isbn13 in isbns_in(row["value"]):
                    ids.append(row["itemID"])
        if not ids:
            return None
        ranked = await _rank_items(conn, ids)
        return ranked[0][0] if ranked else None
    except Exception as e:
        logger.warning("SQLite ISBN lookup failed: %s", e)
        return None
    finally:
        await conn.close()


async def holding_by_doi(doi: str) -> Optional[dict]:
    """The library's best copy of a DOI, with its PDF attachment and pinned citekey.

    Returns ``{"item_key", "library_type", "group_id", "attachment_key",
    "citation_key", "date_modified"}`` or ``None``.
    """
    item = await search_by_doi(doi)
    return await _holding_of(item)


async def holding_by_key(key: str) -> Optional[dict]:
    """Like holding_by_doi, for an item known by its Zotero key."""
    return await _holding_of(await search_by_key(key))


async def _holding_of(item: Optional[ZoteroItem]) -> Optional[dict]:
    if item is None:
        return None
    conn = await _get_connection()
    attachments: list[dict] = []
    try:
        cursor = await conn.execute(
            "SELECT itemID FROM items WHERE key = ? AND libraryID = ?", (item.key, item.libraryID))
        row = await cursor.fetchone()
        if row:
            attachments = await _pdf_attachments(conn, row["itemID"])
    except Exception as e:
        logger.debug("Attachment lookup failed for %s: %s", item.key, e)
    return {
        "item_key": item.key,
        "library_type": item.libraryType or "user",
        "group_id": item.groupID,
        "attachment_key": attachments[0]["key"] if attachments else None,
        "citation_key": citation_key_of(item),
        "date_modified": item.dateModified or "",
    }


def citation_key_of(item: ZoteroItem) -> str:
    """A Better BibTeX key pinned on the item (native field or 'Citation Key:' in Extra)."""
    key = (item.fields or {}).get("citationKey") or ""
    if not key:
        for line in (item.extra or "").splitlines():
            if line.lower().startswith("citation key:"):
                key = line.split(":", 1)[1].strip()
                break
    return key if re.fullmatch(r"[^\s{},%#~\\]+", key or "") else ""


async def _pdf_attachments(conn: aiosqlite.Connection, item_id: int) -> list[dict]:
    """Non-trashed PDF attachments of *item_id*, oldest first."""
    cursor = await conn.execute("""
        SELECT ai.key, ia.path FROM itemAttachments ia
        JOIN items ai ON ia.itemID = ai.itemID
        WHERE ia.parentItemID = ? AND ia.contentType = 'application/pdf'
          AND ai.itemID NOT IN (SELECT itemID FROM deletedItems)
        ORDER BY ia.itemID
    """, (item_id,))
    out = []
    rows = await cursor.fetchall()
    trashed = _trashed_since_sync([row["key"] for row in rows])
    for row in rows:
        if row["key"] in trashed:
            continue
        path = row["path"] or ""
        out.append({"key": row["key"], "filename": path.split(":", 1)[-1] if path.startswith("storage:") else path})
    return out


async def _rank_items(
    conn: aiosqlite.Connection, item_ids: list[int],
) -> list[tuple[ZoteroItem, list[dict]]]:
    """Items with their PDF attachments, best copy of a work first."""
    ranked = []
    for item_id in dict.fromkeys(item_ids):
        item = await _build_item(conn, item_id)
        if item is None:
            continue
        ranked.append((item, await _pdf_attachments(conn, item_id)))
    ranked.sort(key=lambda pair: (
        not pair[1],                                # has a PDF
        "auto-imported" in (pair[0].tags or []),    # the user's own copy
        _is_preprint(pair[0]),                      # the published version
        pair[0].dateAdded or "",                    # the original entry
    ))
    return ranked


def _is_preprint(item: ZoteroItem) -> bool:
    doi = (item.DOI or "").lower()
    return item.itemType in ("preprint", "report") or doi.startswith(("10.2139/", "10.48550/", "10.31235/"))


def candidate_summary(item: ZoteroItem, attachments: list[dict]) -> dict:
    """What a caller needs to tell duplicate or similar library items apart."""
    year = re.search(r"\b(1[5-9]|20)\d\d\b", item.date or "")
    return {
        "zotero_key": item.key,
        "library": item.libraryName or "",
        "title": item.title,
        "authors": [c.lastName or c.firstName for c in item.creators][:3],
        "year": year.group(0) if year else "",
        "doi": item.DOI or "",
        "citation_key": getattr(item, "citation_key", "") or "",
        "has_pdf": bool(attachments),
        "attachment": attachments[0]["filename"] if attachments else "",
        "auto_imported": "auto-imported" in (item.tags or []),
    }


# (db mtime, rows) where rows are (itemID, folded title, surnames, year, folded main title).
_title_rows: tuple[float, list[tuple[int, str, list[str], str, str]]] = (0.0, [])


async def _title_index(conn: aiosqlite.Connection) -> list[tuple[int, str, list[str], str, str]]:
    global _title_rows
    try:
        mtime = Path(sqlite_config.db_path).stat().st_mtime
    except OSError:
        mtime = 0.0
    if _title_rows[1] and _title_rows[0] == mtime:
        return _title_rows[1]
    from .identity import _fold
    from .core.refs import main_title
    cursor = await conn.execute("""
        SELECT i.itemID,
               MAX(CASE WHEN f.fieldName = 'title' THEN v.value END) AS title,
               MAX(CASE WHEN f.fieldName = 'date' THEN v.value END) AS date
        FROM items i
        JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
        JOIN itemData d ON d.itemID = i.itemID
        JOIN fields f ON f.fieldID = d.fieldID
        JOIN itemDataValues v ON v.valueID = d.valueID
        WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
          AND i.itemID NOT IN (SELECT itemID FROM deletedItems)
          AND f.fieldName IN ('title', 'date')
        GROUP BY i.itemID
    """)
    titles = {r["itemID"]: (r["title"] or "", r["date"] or "") for r in await cursor.fetchall()}
    cursor = await conn.execute("""
        SELECT ic.itemID, c.lastName, c.firstName FROM itemCreators ic
        JOIN creators c ON c.creatorID = ic.creatorID
        ORDER BY ic.itemID, ic.orderIndex
    """)
    surnames: dict[int, list[str]] = {}
    for r in await cursor.fetchall():
        name = _fold(r["lastName"] or r["firstName"] or "")
        if name:
            surnames.setdefault(r["itemID"], []).append(name)
    rows = []
    for item_id, (title, date) in titles.items():
        folded = _fold(title)
        if folded:
            year = re.search(r"\b(1[5-9]|20)\d\d\b", date)
            rows.append((item_id, folded, surnames.get(item_id, []), year.group(0) if year else "",
                         main_title(title)))
    _title_rows = (mtime, rows)
    return rows


async def find_by_title(ref: str) -> list[tuple[ZoteroItem, list[dict], float]]:
    """Library items whose title (plus optional author/year) matches *ref*.

    Returns ``(item, pdf_attachments, score)``, best first. Only strong
    matches are returned: the whole title, or its main title, must appear in
    *ref*, or the two must be near-identical; any other words in *ref* must
    name one of the item's authors.
    """
    from .identity import _fold
    from .core.refs import match_title
    if not sqlite_config.available:
        return []
    folded_ref = _fold(ref)
    if not folded_ref:
        return []
    conn = await _get_connection()
    try:
        rows = await _title_index(conn)
        scored = []
        for item_id, folded_title, surnames, year, folded_main in rows:
            score = match_title(folded_ref, folded_title, surnames, year, folded_main)
            if score is not None:
                scored.append((item_id, score))
        if not scored:
            return []
        scored.sort(key=lambda pair: -pair[1])
        best = scored[0][1]
        keep = {item_id: score for item_id, score in scored if score >= best - 0.08}
        ranked = await _rank_items(conn, list(keep)[:25])
        return [(item, atts, keep[item.itemID]) for item, atts in ranked]
    except Exception as e:
        logger.warning("SQLite title lookup failed: %s", e)
        return []
    finally:
        await conn.close()


async def search_by_key(key: str) -> Optional[ZoteroItem]:
    """Look up an item by its 8-char Zotero key — pure async, no thread pool."""
    if not sqlite_config.available:
        return None
    key_clean = key.strip()
    if not key_clean:
        return None
    conn = await _get_connection()
    try:
        cursor = await conn.execute(
            "SELECT itemID FROM items WHERE key = ? LIMIT 1", (key_clean,)
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return await _build_item(conn, row["itemID"])
    except Exception as e:
        logger.warning("SQLite key lookup failed: %s", e)
        return None
    finally:
        await conn.close()


_ITEM_KEY_RE = re.compile(r"^[A-Z0-9]{8}$")
_ZOTERO_LINK_RE = re.compile(r"^zotero://select/(?:library|users/\d+|groups/\d+)/items/([A-Z0-9]{8})", re.I)


def normalize_reference_key(ref: str) -> str:
    """Strip zotero:// select links and whitespace from an item reference."""
    ref = (ref or "").strip()
    m = _ZOTERO_LINK_RE.match(ref)
    return m.group(1).upper() if m else ref


def is_item_key(ref: str) -> bool:
    return bool(_ITEM_KEY_RE.match(ref or ""))


async def search_by_citekey(citekey: str) -> Optional[ZoteroItem]:
    """Resolve a Better BibTeX / Zotero 7 citation key to an item.

    Checks the native ``citationKey`` field and the legacy ``Citation Key:``
    line in Extra, in the desktop mirror and then the live Web API catalog.
    """
    citekey = (citekey or "").strip()
    if not citekey:
        return None
    if sqlite_config.available:
        conn = await _get_connection()
        try:
            for field_name, op, value in (
                ("citationKey", "=", citekey),
                ("extra", "LIKE", f"%Citation Key: {citekey}%"),
            ):
                fid = await _get_field_id(conn, field_name)
                if fid is None:
                    continue
                cursor = await conn.execute(
                    f"""SELECT id.itemID FROM itemData id
                        JOIN itemDataValues idv ON id.valueID = idv.valueID
                        JOIN items i ON i.itemID = id.itemID
                        LEFT JOIN deletedItems di ON di.itemID = i.itemID
                        WHERE id.fieldID = ? AND idv.value {op} ? AND di.itemID IS NULL
                        LIMIT 1""",
                    (fid, value),
                )
                row = await cursor.fetchone()
                if row:
                    item = await _build_item(conn, row["itemID"])
                    if item:
                        return item
        except Exception as e:
            logger.warning("SQLite citekey lookup failed: %s", e)
        finally:
            await conn.close()
    from .zotero_catalog import find_keys
    keys = find_keys(citekey=citekey)
    if keys:
        hydrated = await search_by_keys(keys[:1])
        return hydrated.get(keys[0])
    return None


def reference_url_patterns(url: str) -> tuple[list[str], list[str]]:
    """Return (LIKE patterns for a url field, equivalent DOIs) for a web address.

    SSRN abstract pages and arXiv abs/pdf pages are matched by their numeric
    identifiers so that every URL spelling finds the same library item.
    """
    url = (url or "").strip()
    dois: list[str] = []
    patterns: list[str] = []
    m = re.search(r"ssrn\.com/.*?abstract(?:_id)?=(\d+)", url, re.I) or re.search(
        r"10\.2139/ssrn\.(\d+)", url, re.I)
    if m:
        sid = m.group(1)
        dois.append(f"10.2139/ssrn.{sid}")
        patterns += [f"%abstract_id={sid}%", f"%abstract={sid}%", f"%ssrn.{sid}%"]
        return patterns, dois
    m = re.search(r"arxiv\.org/(?:abs|pdf)/([0-9]{4}\.[0-9]{4,5}|[a-z\-]+/[0-9]{7})", url, re.I) or re.search(
        r"10\.48550/arxiv\.([0-9]{4}\.[0-9]{4,5})", url, re.I)
    if m:
        aid = m.group(1)
        dois.append(f"10.48550/arxiv.{aid.lower()}")
        patterns.append(f"%arxiv.org/%/{aid}%")
        return patterns, dois
    core = re.sub(r"^https?://(www\.)?", "", url, flags=re.I).split("#", 1)[0].rstrip("/")
    if core:
        patterns += [f"http://{core}", f"https://{core}", f"http://www.{core}",
                     f"https://www.{core}", f"http%://{core}/", f"http%://www.{core}/"]
    return patterns, dois


async def search_by_url(url: str) -> Optional[ZoteroItem]:
    """Find a library item whose url field (or SSRN/arXiv identifier) matches *url*."""
    patterns, dois = reference_url_patterns(url)
    for doi in dois:
        item = await search_by_doi(doi)
        if item:
            return item
    if sqlite_config.available and patterns:
        conn = await _get_connection()
        try:
            fid = await _get_field_id(conn, "url")
            if fid is not None:
                for pattern in patterns:
                    cursor = await conn.execute(
                        """SELECT id.itemID FROM itemData id
                           JOIN itemDataValues idv ON id.valueID = idv.valueID
                           JOIN items i ON i.itemID = id.itemID
                           JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
                           LEFT JOIN deletedItems di ON di.itemID = i.itemID
                           WHERE id.fieldID = ? AND idv.value LIKE ?
                             AND it.typeName NOT IN ('attachment', 'note', 'annotation')
                             AND di.itemID IS NULL
                           LIMIT 1""",
                        (fid, pattern),
                    )
                    row = await cursor.fetchone()
                    if row:
                        item = await _build_item(conn, row["itemID"])
                        if item:
                            return item
        except Exception as e:
            logger.warning("SQLite url lookup failed: %s", e)
        finally:
            await conn.close()
    from .zotero_catalog import find_keys
    keys = find_keys(url_patterns=patterns, dois=dois)
    if keys:
        hydrated = await search_by_keys(keys[:1])
        return hydrated.get(keys[0])
    return None


async def resolve_reference(ref: str) -> tuple[Optional[ZoteroItem], str]:
    """Resolve an item key, zotero:// link, citekey or URL to a library item.

    Returns ``(item, resolved_via)``; *item* is None when nothing matches.
    """
    ref = normalize_reference_key(ref)
    if not ref:
        return None, ""
    if is_item_key(ref):
        item = await search_by_key(ref)
        if item is None:
            hydrated = await search_by_keys([ref])
            item = hydrated.get(ref)
        if item is not None:
            return item, "item_key"
    if re.match(r"^https?://", ref, re.I):
        item = await search_by_url(ref)
        return (item, "url") if item else (None, "")
    if re.match(r"^[\w:\-.+/]+$", ref) and not ref.startswith("10."):
        item = await search_by_citekey(ref)
        if item is not None:
            return item, "citekey"
    return None, ""


async def search_by_keys(keys: list[str]) -> dict[str, ZoteroItem]:
    """Look up many items at once, over a single connection.

    Hydrating N search hits with ``search_by_key`` opens N read-only
    connections and schedules N shadow-refresh probes. This does it once.

    Returns a ``{key: ZoteroItem}`` map; keys with no matching item are absent.
    """
    wanted = [k.strip() for k in keys if k and k.strip()]
    if not wanted:
        return {}

    from .zotero_catalog import hydrate_keys
    if not sqlite_config.available:
        return await hydrate_keys(wanted, {})
    conn = await _get_connection()
    try:
        id_to_key: dict[int, str] = {}
        chunk_size = 900  # SQLite caps bound parameters at 999
        for start in range(0, len(wanted), chunk_size):
            chunk = wanted[start:start + chunk_size]
            placeholders = ",".join("?" * len(chunk))
            cursor = await conn.execute(
                f"SELECT itemID, key FROM items WHERE key IN ({placeholders})",
                chunk,
            )
            for row in await cursor.fetchall():
                id_to_key[row["itemID"]] = row["key"]

        out: dict[str, ZoteroItem] = {}
        for item_id, item_key in id_to_key.items():
            item = await _build_item(conn, item_id)
            if item:
                out[item_key] = item
        return await hydrate_keys(wanted, out)
    except Exception as e:
        logger.warning("SQLite batch key lookup failed: %s", e)
        return {}
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Search: keyword
# ---------------------------------------------------------------------------

async def search_items(
    query: str, limit: int = 20,
    library_id: Optional[int] = None,
    include_fulltext: bool = True,
    include_groups: bool = True,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
) -> list[ZoteroItem]:
    """Full keyword search — pure async, no thread pool."""
    if not sqlite_config.available:
        return []
    conn = await _get_connection()
    try:
        terms = [t.strip().lower() for t in query.split() if t.strip()]
        if not terms:
            return []

        if library_id is not None:
            lib_filter = "AND i.libraryID = ?"
            lib_params: list = [library_id]
        elif not include_groups:
            lib_filter = "AND i.libraryID = 1"
            lib_params = []
        else:
            lib_filter = ""
            lib_params = []

        excl = await _excluded_type_ids(conn)
        type_ph = ",".join("?" * len(excl))

        # ── Year filter setup ──────────────────────────────────────
        # Zotero stores dates as free-form strings (e.g. "2023-04-15",
        # "March 2021", "2020"). We parse the first 4 characters as the
        # year for filtering via a subquery on the 'date' field.
        year_filter = ""
        year_params: list = []
        if start_year or end_year:
            date_fid = await _get_field_id(conn, "date")
            if date_fid:
                if start_year and end_year:
                    range_cond = "CAST(SUBSTR(idv2.value, 1, 4) AS INTEGER) BETWEEN ? AND ?"
                    range_params = [date_fid, start_year, end_year]
                elif start_year:
                    range_cond = "CAST(SUBSTR(idv2.value, 1, 4) AS INTEGER) >= ?"
                    range_params = [date_fid, start_year]
                else:
                    range_cond = "CAST(SUBSTR(idv2.value, 1, 4) AS INTEGER) <= ?"
                    range_params = [date_fid, end_year]

                # An item passes the year filter if EITHER its date is in range,
                # OR it has no `date` value at all (undated items must never be
                # penalised), OR it is a legal item type (cases/statutes/bills
                # carry their date in type-specific fields, when at all).
                legal_ids = await _legal_type_ids(conn)
                legal_clause = ""
                if legal_ids:
                    legal_ph = ",".join("?" * len(legal_ids))
                    legal_clause = f" OR i.itemTypeID IN ({legal_ph})"
                year_filter = (
                    "AND ("
                    "  i.itemID IN ("
                    "    SELECT id2.itemID FROM itemData id2"
                    "    JOIN itemDataValues idv2 ON id2.valueID = idv2.valueID"
                    f"   WHERE id2.fieldID = ? AND {range_cond}"
                    "  )"
                    "  OR i.itemID NOT IN ("
                    "    SELECT id3.itemID FROM itemData id3 WHERE id3.fieldID = ?"
                    "  )"
                    f"{legal_clause}"
                    ")"
                )
                year_params = range_params + [date_fid] + list(legal_ids)

        meta: set[int] = set()
        ft: set[int] = set()

        # Phase 1: Title (incl. legal title fields — cases store their name in
        # caseName, statutes in nameOfAct, so a search by case name still hits).
        title_fids = [
            fid for fid in (
                await _get_field_id(conn, "title"),
                await _get_field_id(conn, "caseName"),
                await _get_field_id(conn, "nameOfAct"),
            ) if fid is not None
        ]
        if title_fids:
            title_ph = ",".join("?" * len(title_fids))
            like_parts = " AND ".join(["LOWER(idv.value) LIKE ?"] * len(terms))
            cursor = await conn.execute(f"""
                SELECT DISTINCT id.itemID FROM itemData id
                JOIN itemDataValues idv ON id.valueID = idv.valueID
                JOIN items i ON id.itemID = i.itemID
                WHERE id.fieldID IN ({title_ph}) AND {like_parts}
                  AND i.itemTypeID NOT IN ({type_ph}) {lib_filter}
                  {year_filter}
                LIMIT ?
            """, title_fids + [f"%{t}%" for t in terms] + excl + lib_params + year_params + [limit * 3])
            rows = await cursor.fetchall()
            meta.update(r["itemID"] for r in rows)

        # Phase 2: DOI exact
        doi_fid = await _get_field_id(conn, "DOI")
        if doi_fid and len(terms) == 1:
            cursor = await conn.execute(f"""
                SELECT DISTINCT id.itemID FROM itemData id
                JOIN itemDataValues idv ON id.valueID = idv.valueID
                JOIN items i ON id.itemID = i.itemID
                WHERE id.fieldID = ? AND LOWER(TRIM(idv.value)) = ?
                  AND i.itemTypeID NOT IN ({type_ph}) {lib_filter}
                  {year_filter}
                LIMIT 5
            """, [doi_fid, terms[0]] + excl + lib_params + year_params)
            rows = await cursor.fetchall()
            meta.update(r["itemID"] for r in rows)

        # Phase 3: Creator
        for term in terms:
            cursor = await conn.execute(f"""
                SELECT DISTINCT ic.itemID FROM itemCreators ic
                JOIN creators c ON ic.creatorID = c.creatorID
                JOIN items i ON ic.itemID = i.itemID
                WHERE (LOWER(c.lastName) LIKE ? OR LOWER(c.firstName) LIKE ?)
                  AND i.itemTypeID NOT IN ({type_ph}) {lib_filter}
                  {year_filter}
                LIMIT ?
            """, [f"%{term}%", f"%{term}%"] + excl + lib_params + year_params + [limit * 2])
            rows = await cursor.fetchall()
            meta.update(r["itemID"] for r in rows)

        # Phase 4: Abstract
        abs_fid = await _get_field_id(conn, "abstractNote")
        if abs_fid and len(meta) < limit:
            like_parts = " AND ".join(["LOWER(idv.value) LIKE ?"] * len(terms))
            cursor = await conn.execute(f"""
                SELECT DISTINCT id.itemID FROM itemData id
                JOIN itemDataValues idv ON id.valueID = idv.valueID
                JOIN items i ON id.itemID = i.itemID
                WHERE id.fieldID = ? AND {like_parts}
                  AND i.itemTypeID NOT IN ({type_ph}) {lib_filter}
                  {year_filter}
                LIMIT ?
            """, [abs_fid] + [f"%{t}%" for t in terms] + excl + lib_params + year_params + [limit * 2])
            rows = await cursor.fetchall()
            meta.update(r["itemID"] for r in rows)

        # Phase 5: Tags
        for term in terms:
            cursor = await conn.execute(f"""
                SELECT DISTINCT it.itemID FROM itemTags it
                JOIN tags t ON it.tagID = t.tagID
                JOIN items i ON it.itemID = i.itemID
                WHERE LOWER(t.name) LIKE ?
                  AND i.itemTypeID NOT IN ({type_ph}) {lib_filter}
                  {year_filter}
                LIMIT ?
            """, [f"%{term}%"] + excl + lib_params + year_params + [limit])
            rows = await cursor.fetchall()
            meta.update(r["itemID"] for r in rows)

        # Phase 6: Fulltext word index
        if include_fulltext and len(meta) < limit:
            for term in terms:
                cursor = await conn.execute(f"""
                    SELECT DISTINCT ia.parentItemID AS itemID
                    FROM fulltextItemWords fiw
                    JOIN fulltextWords fw ON fiw.wordID = fw.wordID
                    JOIN itemAttachments ia ON fiw.itemID = ia.itemID
                    JOIN items i ON ia.parentItemID = i.itemID
                    WHERE LOWER(fw.word) LIKE ?
                      AND ia.parentItemID IS NOT NULL
                      AND i.itemTypeID NOT IN ({type_ph}) {lib_filter}
                      {year_filter}
                    LIMIT ?
                """, [f"%{term}%"] + excl + lib_params + year_params + [limit * 2])
                rows = await cursor.fetchall()
                for r in rows:
                    if r["itemID"] not in meta:
                        ft.add(r["itemID"])

        all_ids = list(meta)[:limit]
        remaining = limit - len(all_ids)
        if remaining > 0:
            all_ids.extend(list(ft)[:remaining])

        results = []
        for item_id in all_ids:
            item = await _build_item(conn, item_id)
            if item:
                item._match_type = "metadata" if item_id in meta else "fulltext"
                results.append(item)
        return results
    except Exception:
        logger.exception("SQLite search failed")
        return []
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Get paper content
# ---------------------------------------------------------------------------

async def get_paper_content(item: ZoteroItem) -> PaperContent:
    """Get full content for a Zotero item — pure async, returns Path not bytes."""
    result = PaperContent(
        found=True, item_key=item.key,
        title=item.title, DOI=item.DOI, creators=item.creators,
        date=item.date, abstractNote=item.abstractNote,
        publicationTitle=item.publicationTitle, itemType=item.itemType,
        url=item.url, libraryName=item.libraryName, tags=list(item.tags),
    )
    if not sqlite_config.available:
        return result

    conn = await _get_connection()
    try:
        att = await _get_pdf_attachment(conn, item.itemID)
        if not att:
            result.source = "sqlite_metadata_only"
            return result
        result.attachment_key = att.key

        # Resolve a PDF path through the full fallback chain so callers always
        # know where the file lives, regardless of whether we also have text:
        #   1) local storage  →  2) local WebDAV dir  →  3) WebDAV over HTTP
        # Each tier returns the first hit; later tiers are skipped.  The text
        # path runs in parallel because text-and-PDF are not mutually exclusive
        # (Zotero indexes the body, the PDF still lives on disk).
        # Local-storage tier: handles imported files in storage/{key}/ AND
        # linked-file attachments stored at arbitrary paths on disk.
        pdf_path: Optional[Path] = _resolve_attachment_pdf_path(att)
        pdf_source: Optional[str] = "sqlite_local_pdf" if pdf_path else None
        if not pdf_path:
            pdf_path = _get_pdf_path_from_webdav_local(att.key)
            if pdf_path:
                pdf_source = "sqlite_webdav_local_pdf"
        if not pdf_path:
            pdf_path = await _get_pdf_path_from_webdav_http(att.key)
            if pdf_path:
                pdf_source = "sqlite_webdav_http_pdf"

        # 1. ft-cache (fastest text — plain-text file, no PDF parsing)
        cached = _get_fulltext_from_cache(att.key)
        if cached:
            result.text = cached
            ft = await _get_fulltext_info(conn, att.itemID)
            if ft:
                result.indexed_pages = ft.indexedPages
                result.total_pages = ft.totalPages
                result.truncated = ft.is_truncated
            if pdf_path:
                result.pdf_path = pdf_path
                result.source = pdf_source or "sqlite_ft_cache"
            else:
                result.source = "sqlite_ft_cache"
            return result

        # No text — PDF-only paths
        if pdf_path:
            result.pdf_path = pdf_path
            result.source = pdf_source
            return result

        result.source = "sqlite_metadata_only"
        return result
    except Exception as e:
        logger.warning("SQLite content retrieval error: %s", e)
        result.source = "sqlite_error"
        return result
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# List libraries
# ---------------------------------------------------------------------------

async def list_libraries() -> list[LibraryInfo]:
    """List all Zotero libraries — pure async."""
    if not sqlite_config.available:
        return []
    conn = await _get_connection()
    try:
        libs = await _get_all_libraries(conn)
        for lib in libs:
            cursor = await conn.execute("""
                SELECT COUNT(*) AS cnt FROM items i
                JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
                WHERE i.libraryID = ?
                  AND it.typeName NOT IN ('attachment', 'note', 'annotation')
            """, (lib.libraryID,))
            row = await cursor.fetchone()
            lib.itemCount = row["cnt"] if row else 0
        return libs
    except Exception as e:
        logger.warning("SQLite list libraries failed: %s", e)
        return []
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# DOI index
# ---------------------------------------------------------------------------

async def build_doi_index() -> dict[str, dict]:
    """Build DOI → item metadata index from SQLite — pure async."""
    if not sqlite_config.available:
        return {}
    conn = await _get_connection()
    try:
        doi_fid = await _get_field_id(conn, "DOI")
        if doi_fid is None:
            return {}
        cursor = await conn.execute("""
            SELECT id.itemID, i.key AS item_key, idv.value AS doi, i.libraryID
            FROM itemData id
            JOIN itemDataValues idv ON id.valueID = idv.valueID
            JOIN items i ON id.itemID = i.itemID
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            WHERE id.fieldID = ?
              AND TRIM(idv.value) != ''
              AND it.typeName NOT IN ('attachment', 'note', 'annotation')
        """, (doi_fid,))
        rows = await cursor.fetchall()

        index: dict[str, dict] = {}
        for r in rows:
            dc = (r["doi"].lower()
                  .replace("https://doi.org/", "")
                  .replace("http://doi.org/", "").strip())
            if dc:
                index[dc] = {
                    "item_key": r["item_key"], "itemID": r["itemID"],
                    "libraryID": r["libraryID"],
                    "attachment_key": None, "has_pdf": None, "has_fulltext": None,
                }
        logger.info("Built SQLite DOI index: %d entries", len(index))
        return index
    except Exception as e:
        logger.warning("SQLite DOI index build failed: %s", e)
        return {}
    finally:
        await conn.close()


async def list_items_with_doi(
    limit: int = 200,
    collection: str | None = None,
) -> list[dict[str, str]]:
    """List Zotero items that have a DOI, optionally filtered by collection.

    ``collection`` accepts either a Zotero collection key or a collection name
    fragment (case-insensitive).
    """
    if not sqlite_config.available:
        return []

    conn = await _get_connection()
    try:
        doi_fid = await _get_field_id(conn, "DOI")
        title_fid = await _get_field_id(conn, "title")
        if doi_fid is None:
            return []

        base = f"""
            SELECT DISTINCT
                i.key AS item_key,
                TRIM(idv_doi.value) AS doi,
                COALESCE(idv_title.value, '') AS title
            FROM items i
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            JOIN itemData id_doi ON id_doi.itemID = i.itemID AND id_doi.fieldID = ?
            JOIN itemDataValues idv_doi ON idv_doi.valueID = id_doi.valueID
            LEFT JOIN itemData id_title ON id_title.itemID = i.itemID AND id_title.fieldID = ?
            LEFT JOIN itemDataValues idv_title ON idv_title.valueID = id_title.valueID
        """

        params: list = [doi_fid, title_fid or -1]
        where = [
            "it.typeName NOT IN ('attachment', 'note', 'annotation')",
            "TRIM(idv_doi.value) != ''",
        ]

        if collection:
            base += """
                JOIN collectionItems ci ON ci.itemID = i.itemID
                JOIN collections c ON c.collectionID = ci.collectionID
            """
            where.append("(c.key = ? OR LOWER(c.collectionName) LIKE ?)")
            params.extend([collection.strip(), f"%{collection.strip().lower()}%"])

        query = (
            base
            + "\nWHERE "
            + " AND ".join(where)
            + "\nORDER BY i.dateModified DESC\nLIMIT ?"
        )
        params.append(max(1, min(int(limit), 2000)))

        cur = await conn.execute(query, params)
        rows = await cur.fetchall()
        out: list[dict[str, str]] = []
        for row in rows:
            out.append({
                "item_key": row["item_key"],
                "doi": row["doi"],
                "title": row["title"],
            })
        return out
    except Exception as e:
        logger.warning("SQLite DOI listing failed: %s", e)
        return []
    finally:
        await conn.close()


async def list_items_for_semantic_index() -> list[dict[str, str]]:
    """Return metadata needed for semantic indexing from the SQLite shadow DB."""
    if not sqlite_config.available:
        from .zotero_catalog import overlay
        return await overlay([])

    conn = await _get_connection()
    try:
        title_fid = await _get_field_id(conn, "title")
        abs_fid = await _get_field_id(conn, "abstractNote")
        doi_fid = await _get_field_id(conn, "DOI")
        book_title_fid = await _get_field_id(conn, "bookTitle")
        pub_title_fid = await _get_field_id(conn, "publicationTitle")
        publisher_fid = await _get_field_id(conn, "publisher")

        if title_fid is None and abs_fid is None:
            raise RuntimeError("Snapshot schema has no title or abstract fields")

        # Also pull the first PDF attachment's key so callers can read
        # .zotero-ft-cache without a second round-trip per item.
        query = """
            SELECT
                i.itemID,
                i.key AS item_key,
                i.dateModified,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS title,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS abstractNote,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS doi,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS bookTitle,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS publicationTitle,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS publisher,
                (
                    SELECT ai.key FROM itemAttachments ia
                    JOIN items ai ON ia.itemID = ai.itemID
                    WHERE ia.parentItemID = i.itemID
                      AND ia.contentType = 'application/pdf'
                      AND ai.itemID NOT IN (SELECT itemID FROM deletedItems)
                    ORDER BY ia.itemID LIMIT 1
                ) AS attachment_key
            FROM items i
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            LEFT JOIN itemData id ON id.itemID = i.itemID
            LEFT JOIN itemDataValues idv ON idv.valueID = id.valueID
            WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
              AND i.itemID NOT IN (SELECT itemID FROM deletedItems)
            GROUP BY i.itemID, i.key, i.dateModified
            ORDER BY i.dateModified DESC
        """

        cur = await conn.execute(
            query,
            (
                title_fid or -1,
                abs_fid or -1,
                doi_fid or -1,
                book_title_fid or -1,
                pub_title_fid or -1,
                publisher_fid or -1,
            ),
        )
        rows = await cur.fetchall()

        # Collect all item IDs so we can batch-fetch authors.
        item_ids = [row["itemID"] for row in rows]

        # Batch-fetch creator surnames per item.
        authors_by_item: dict[int, list[str]] = {}
        if item_ids:
            # SQLite supports up to 999 params in IN clause; chunk if needed.
            chunk_size = 900
            for chunk_start in range(0, len(item_ids), chunk_size):
                id_chunk = item_ids[chunk_start : chunk_start + chunk_size]
                placeholders = ",".join("?" * len(id_chunk))
                creator_cur = await conn.execute(
                    f"""
                    SELECT ic.itemID, c.lastName
                    FROM itemCreators ic
                    JOIN creators c ON ic.creatorID = c.creatorID
                    WHERE ic.itemID IN ({placeholders})
                    ORDER BY ic.itemID, ic.orderIndex
                    """,
                    id_chunk,
                )
                creator_rows = await creator_cur.fetchall()
                for cr in creator_rows:
                    last = (cr["lastName"] or "").strip()
                    if last:
                        authors_by_item.setdefault(cr["itemID"], []).append(last)

        out: list[dict[str, str]] = []
        for row in rows:
            title = (row["title"] or "").strip()
            abstract = (row["abstractNote"] or "").strip()
            if not title and not abstract:
                continue
            out.append({
                "item_key": row["item_key"],
                "title": title,
                "abstract": abstract,
                "doi": (row["doi"] or "").strip(),
                "dateModified": (row["dateModified"] or ""),
                "attachment_key": (row["attachment_key"] or ""),
                "bookTitle": (row["bookTitle"] or "").strip(),
                "publicationTitle": (row["publicationTitle"] or "").strip(),
                "publisher": (row["publisher"] or "").strip(),
                "authors": authors_by_item.get(row["itemID"], []),
            })
        from .zotero_catalog import overlay
        return await overlay(out)
    except Exception as e:
        logger.warning("SQLite semantic source listing failed: %s", e)
        raise RuntimeError("Zotero index source read failed; retaining existing index") from e
    finally:
        await conn.close()


async def list_items_for_lexical_index() -> list[dict]:
    """Return every indexable item with the fields the FTS5 mirror needs.

    Unlike the semantic listing this carries full creator names, tags, and the
    legal title fields (``caseName`` / ``nameOfAct``), because those are the
    fields the old LIKE-based ``search_items`` matched on.
    """
    if not sqlite_config.available:
        from .zotero_catalog import overlay
        return await overlay([])

    conn = await _get_connection()
    try:
        fids = {
            name: await _get_field_id(conn, name)
            for name in (
                "title", "caseName", "nameOfAct", "abstractNote", "DOI",
                "publicationTitle", "bookTitle", "publisher",
            )
        }
        if fids["title"] is None and fids["abstractNote"] is None:
            raise RuntimeError("Snapshot schema has no title or abstract fields")

        def _f(name: str) -> int:
            fid = fids.get(name)
            return fid if fid is not None else -1

        cur = await conn.execute(
            """
            SELECT
                i.itemID,
                i.key AS item_key,
                i.dateModified,
                it.typeName AS item_type,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS title,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS caseName,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS nameOfAct,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS abstractNote,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS doi,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS publicationTitle,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS bookTitle,
                MAX(CASE WHEN id.fieldID = ? THEN idv.value END) AS publisher,
                (
                    SELECT ai.key FROM itemAttachments ia
                    JOIN items ai ON ia.itemID = ai.itemID
                    WHERE ia.parentItemID = i.itemID
                      AND ia.contentType = 'application/pdf'
                      AND ai.itemID NOT IN (SELECT itemID FROM deletedItems)
                    ORDER BY ia.itemID LIMIT 1
                ) AS attachment_key
            FROM items i
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            LEFT JOIN itemData id ON id.itemID = i.itemID
            LEFT JOIN itemDataValues idv ON idv.valueID = id.valueID
            WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
              AND i.itemID NOT IN (SELECT itemID FROM deletedItems)
            GROUP BY i.itemID, i.key, i.dateModified, it.typeName
            """,
            (
                _f("title"), _f("caseName"), _f("nameOfAct"), _f("abstractNote"),
                _f("DOI"), _f("publicationTitle"), _f("bookTitle"), _f("publisher"),
            ),
        )
        rows = await cur.fetchall()
        item_ids = [r["itemID"] for r in rows]

        authors_by_item: dict[int, list[str]] = {}
        tags_by_item: dict[int, list[str]] = {}
        chunk_size = 900
        for start in range(0, len(item_ids), chunk_size):
            chunk = item_ids[start:start + chunk_size]
            ph = ",".join("?" * len(chunk))

            cur = await conn.execute(
                f"""
                SELECT ic.itemID, c.firstName, c.lastName
                FROM itemCreators ic
                JOIN creators c ON ic.creatorID = c.creatorID
                WHERE ic.itemID IN ({ph})
                ORDER BY ic.itemID, ic.orderIndex
                """,
                chunk,
            )
            for cr in await cur.fetchall():
                name = f"{(cr['firstName'] or '').strip()} {(cr['lastName'] or '').strip()}".strip()
                if name:
                    authors_by_item.setdefault(cr["itemID"], []).append(name)

            cur = await conn.execute(
                f"""
                SELECT it2.itemID, t.name
                FROM itemTags it2
                JOIN tags t ON it2.tagID = t.tagID
                WHERE it2.itemID IN ({ph})
                """,
                chunk,
            )
            for tg in await cur.fetchall():
                name = (tg["name"] or "").strip()
                if name:
                    tags_by_item.setdefault(tg["itemID"], []).append(name)

        out: list[dict] = []
        for r in rows:
            title = (r["title"] or r["caseName"] or r["nameOfAct"] or "").strip()
            abstract = (r["abstractNote"] or "").strip()
            if not title and not abstract:
                continue
            venue = (r["publicationTitle"] or r["bookTitle"] or r["publisher"] or "").strip()
            out.append({
                "item_key": r["item_key"],
                "title": title,
                "abstract": abstract,
                "venue": venue,
                "doi": (r["doi"] or "").strip(),
                "item_type": r["item_type"] or "",
                "dateModified": r["dateModified"] or "",
                "attachment_key": (r["attachment_key"] or ""),
                "authors": authors_by_item.get(r["itemID"], []),
                "tags": tags_by_item.get(r["itemID"], []),
            })
        from .zotero_catalog import overlay
        return await overlay(out)
    except Exception as e:
        logger.warning("SQLite lexical source listing failed: %s", e)
        raise RuntimeError("Zotero index source read failed; retaining existing index") from e
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

async def check_status() -> dict:
    """Report connection and index stats — pure async."""
    status: dict = {
        "configured": bool(sqlite_config.db_path),
        "available": sqlite_config.available,
        "db_path": sqlite_config.db_path,
        "storage_path": sqlite_config.storage_path,
        "webdav_local_configured": sqlite_config.webdav_local_available,
        "webdav_local_path": sqlite_config.webdav_local_path,
        "webdav_http_configured": sqlite_config.webdav_http_available,
    }
    if sqlite_config.available:
        try:
            conn = await _get_connection()
            libs = await _get_all_libraries(conn)
            status["libraries"] = [lib.to_dict() for lib in libs]
            status["library_count"] = len(libs)
            status["group_count"] = sum(1 for lib in libs if lib.type == "group")

            cursor = await conn.execute("""
                SELECT COUNT(*) AS cnt FROM items i
                JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
                WHERE it.typeName NOT IN ('attachment', 'note', 'annotation')
            """)
            row = await cursor.fetchone()
            status["total_items"] = row["cnt"] if row else 0

            doi_fid = await _get_field_id(conn, "DOI")
            if doi_fid:
                cursor = await conn.execute("""
                    SELECT COUNT(*) AS cnt FROM itemData id
                    JOIN itemDataValues idv ON id.valueID = idv.valueID
                    WHERE id.fieldID = ? AND TRIM(idv.value) != ''
                """, (doi_fid,))
                row = await cursor.fetchone()
                status["items_with_doi"] = row["cnt"] if row else 0

            cursor = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM fulltextItems"
            )
            row = await cursor.fetchone()
            status["fulltext_indexed"] = row["cnt"] if row else 0
            await conn.close()
        except Exception as e:
            status["error"] = str(e)
    return status
