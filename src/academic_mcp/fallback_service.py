"""Last-resort retrieval of a work by DOI or ISBN through a fallback service.

Two parts, both optional and both configured only through the environment:

* the **Fallback Mapping DB** (``FALLBACK_DB_PATH``): a read-only SQLite file
  mapping DOIs and ISBNs to file MD5 hashes, with per-file metadata (format,
  size, title, author, language, year) that lets the pipeline choose the most
  machine-readable copy;
* the **Fallback URLs** (``FALLBACK_URL_1``, then ``_2`` and ``_3`` when an
  earlier one is offline): a download API that turns an MD5 into a download
  link, authorised with ``FALLBACK_API_KEY``.

Every request to the Fallback URLs and to the download links they return can
be routed through ``FALLBACK_PROXY_URL``. The lookup is cheap (a primary-key
read) and runs early, in parallel with the other tiers; a download is
requested only when every other tier has failed or is very likely to fail.

The server never trusts the mapping blindly: a downloaded file must hash to
the MD5 it was requested under, and its text then goes through the same
identity gate as every other source (``core.fetch``).
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote

import httpx

from .config import config

logger = logging.getLogger(__name__)

# Formats the server can turn into text (PDF pipeline, markitdown for EPUB).
READABLE_FORMATS = ("pdf", "epub")
_EXT = {"pdf": ".pdf", "epub": ".epub"}
_MIN_BYTES = 10 * 1024
_MAX_BYTES = int(os.getenv("FALLBACK_MAX_BYTES", str(400 * 1024 * 1024)))
_MIRROR_TTL = 600.0
_UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

_LOOKUP_SQL = """
SELECT
    lower(hex(f.md5)) AS md5,
    f.format, f.size_bytes, f.title, f.author, f.language_json, f.year,
    f.content_type, f.collections_json, f.has_aa_downloads, f.has_scidb,
    f.has_meaningful_problems
FROM identifiers AS i
JOIN files AS f ON f.file_id = i.file_id
WHERE i.kind = ? AND i.identifier = ?
"""


# ---------------------------------------------------------------------------
# Configuration state
# ---------------------------------------------------------------------------

def db_configured() -> bool:
    return bool(config.fallback_db_path)


def db_available() -> bool:
    return db_configured() and Path(config.fallback_db_path).is_file()


def api_configured() -> bool:
    return bool(config.fallback_urls and config.fallback_api_key)


def enabled() -> bool:
    """Lookups and downloads are both possible."""
    return db_available() and api_configured()


_KEY_PARAM = re.compile(r"([?&](?:api_?)?key=)[^&\s\"']+", re.I)


def _redact(text: str) -> str:
    key = config.fallback_api_key
    text = str(text)
    if key and key in text:
        text = text.replace(key, "<key>")
    return _KEY_PARAM.sub(r"\1<key>", text)


class _RedactKey(logging.Filter):
    """httpx logs request URLs; API keys (the Fallback URLs', Google Books')
    travel in the query string."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            try:
                args = record.args if isinstance(record.args, tuple) else (record.args,)
                record.args = tuple(
                    _redact(str(a)) if ("key=" in str(a).lower()
                                        or (config.fallback_api_key and config.fallback_api_key in str(a)))
                    else a
                    for a in args
                )
            except Exception:
                pass
        return True


logging.getLogger("httpx").addFilter(_RedactKey())
logging.getLogger("httpcore").addFilter(_RedactKey())


# ---------------------------------------------------------------------------
# Identifier normalisation
# ---------------------------------------------------------------------------

_DOI_PREFIX = re.compile(r"^(?:doi\s*:\s*|https?://(?:dx\.)?doi\.org/|(?:dx\.)?doi\.org/)", re.I)


def normalize_doi(raw: str | None) -> str | None:
    """``doi:``/doi.org prefixes removed, URL escapes decoded, trimmed, lower-cased."""
    text = (raw or "").strip()
    while True:
        stripped = _DOI_PREFIX.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
    if "%" in text:
        text = unquote(text)
    text = text.strip().lower()
    return text if re.match(r"^10\.\d{4,9}/\S+$", text) else None


def _isbn10_valid(digits: str) -> bool:
    if not re.fullmatch(r"\d{9}[\dX]", digits):
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(digits))
    return total % 11 == 0


def _isbn13_check(first12: str) -> str:
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(first12))
    return str((10 - total % 10) % 10)


def _isbn13_valid(digits: str) -> bool:
    return bool(re.fullmatch(r"97[89]\d{10}", digits)) and _isbn13_check(digits[:12]) == digits[12]


def normalize_isbn(raw: str | None) -> str | None:
    """A checksum-valid ISBN-13 (ISBN-10 converted), or None."""
    text = (raw or "").strip().upper()
    text = re.sub(r"^ISBN(?:-1[03])?\s*:?\s*", "", text)
    digits = re.sub(r"[\s\-‐‑–]", "", text)
    if _isbn13_valid(digits):
        return digits
    if _isbn10_valid(digits):
        first12 = "978" + digits[:9]
        return first12 + _isbn13_check(first12)
    return None


def isbns_in(text: str | None) -> list[str]:
    """Every valid ISBN in free text (Zotero's ISBN field holds several)."""
    out: list[str] = []
    # Hyphenated or bare runs first; space-separated digit groups only when
    # nothing else parses (spaces also separate one ISBN from the next).
    for pattern in (r"(?<![\dXx])[\dXx][\dXx\-]{8,15}[\dXx](?![\dXx])",
                    r"(?<![\dXx])\d[\d\s\-]{8,20}[\dXx](?![\dXx])"):
        for token in re.findall(pattern, text or ""):
            isbn = normalize_isbn(token)
            if isbn and isbn not in out:
                out.append(isbn)
        if out:
            break
    return out


def classify(identifier: str, kind: str | None = None) -> tuple[str, str]:
    """``(kind, normalised)``; raises ValueError when it is neither a DOI nor an ISBN."""
    kind = (kind or "").strip().lower() or None
    if kind not in (None, "doi", "isbn"):
        raise ValueError("kind must be 'doi' or 'isbn'")
    if kind in (None, "doi"):
        doi = normalize_doi(identifier)
        if doi:
            return "doi", doi
    if kind in (None, "isbn"):
        isbn = normalize_isbn(identifier)
        if isbn:
            return "isbn", isbn
    raise ValueError(
        f"{identifier!r} is not a valid {kind.upper() if kind else 'DOI or ISBN'}"
        + (" (ISBN checksum failed?)" if kind == "isbn" or re.search(r"\d{9}", identifier or "") else "")
    )


# ---------------------------------------------------------------------------
# Fallback Mapping DB
# ---------------------------------------------------------------------------

class _MappingDB:
    """One read-only connection, reopened when the file is replaced."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._stamp: tuple | None = None

    def _open(self, path: str) -> sqlite3.Connection:
        uri = f"file:{quote(path)}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.execute("SELECT 1 FROM identifiers LIMIT 1")
        except sqlite3.OperationalError:
            # A read-only mount cannot hold the -shm file a WAL database
            # wants; a file that is not being written can be read immutable.
            conn = sqlite3.connect(uri + "&immutable=1", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def connection(self) -> sqlite3.Connection:
        path = config.fallback_db_path
        st = os.stat(path)
        stamp = (path, st.st_ino, st.st_mtime_ns, st.st_size)
        if self._conn is None or stamp != self._stamp:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
            self._conn = self._open(path)
            self._stamp = stamp
        return self._conn

    def query(self, kind: str, identifier: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.connection().execute(_LOOKUP_SQL, (kind, identifier)))

    def info(self) -> dict:
        with self._lock:
            conn = self.connection()
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM metadata")}
            return meta


_db = _MappingDB()


def _decode_list(raw: str | None) -> list:
    try:
        value = json.loads(raw or "[]")
        return value if isinstance(value, list) else [value]
    except (TypeError, ValueError):
        return []


def _file_dict(row: sqlite3.Row) -> dict:
    fmt = (row["format"] or "").strip().lower()
    return {
        "md5": row["md5"],
        "format": fmt,
        "size_bytes": row["size_bytes"],
        "title": row["title"] or "",
        "author": row["author"] or "",
        "languages": _decode_list(row["language_json"]),
        "year": row["year"] or "",
        "content_type": row["content_type"] or "",
        "collections": _decode_list(row["collections_json"]),
        # Snapshot flags, not verified current availability.
        "listed_for_download": bool(row["has_aa_downloads"]),
        "listed_as_paper": bool(row["has_scidb"]),
        "has_problems": bool(row["has_meaningful_problems"]),
        "readable": fmt in READABLE_FORMATS,
    }


@dataclass
class Lookup:
    kind: str
    normalized_identifier: str
    files: list[dict] = field(default_factory=list)
    error: str = ""

    @property
    def candidate_count(self) -> int:
        return len(self.files)

    def as_dict(self) -> dict:
        out = {
            "kind": self.kind,
            "normalized_identifier": self.normalized_identifier,
            "candidate_count": self.candidate_count,
            "files": self.files,
        }
        if self.error:
            out["error"] = self.error
        return out


async def lookup(identifier: str, kind: str | None = None, format: str | None = None) -> Lookup:
    """Every file the Mapping DB lists for *identifier* (optionally one format)."""
    try:
        kind, norm = classify(identifier, kind)
    except ValueError as exc:
        return Lookup(kind or "", identifier or "", error=str(exc))
    if not db_available():
        return Lookup(kind, norm, error="the Fallback Mapping DB is not configured or not found")
    try:
        rows = await asyncio.to_thread(_db.query, kind, norm)
    except Exception as exc:
        logger.warning("Fallback Mapping DB lookup failed for %s %s: %s", kind, norm, exc)
        return Lookup(kind, norm, error=f"Fallback Mapping DB lookup failed: {type(exc).__name__}")
    files = [_file_dict(r) for r in rows]
    if format:
        files = [f for f in files if f["format"] == format.strip().lower()]
    return Lookup(kind, norm, files=files)


def db_info() -> dict:
    return _db.info()


# ---------------------------------------------------------------------------
# Choosing a copy
# ---------------------------------------------------------------------------

def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (text or "").lower())).strip()


def title_similarity(a: str, b: str) -> float:
    """1.0 when one title contains the other (subtitle present or not)."""
    fa, fb = _fold(a), _fold(b)
    if not fa or not fb:
        return 0.0
    short, long_ = sorted((fa, fb), key=len)
    if len(short) >= 12 and short in long_:
        return 1.0
    return difflib.SequenceMatcher(None, fa, fb).ratio()


def rank(files: list[dict], expected_title: str = "", formats: list[str] | None = None) -> list[dict]:
    """Copies worth downloading, best first; unreadable formats are left out.

    Order: matching title, no known problems, preferred (most machine-
    readable) format, listed as downloadable, known size.
    """
    prefs = [f for f in (formats or config.fallback_formats) if f in READABLE_FORMATS] or list(READABLE_FORMATS)
    usable = [
        f for f in files
        if f["format"] in prefs and (f["size_bytes"] is None or f["size_bytes"] >= _MIN_BYTES)
    ]

    def key(f: dict):
        sim = title_similarity(f["title"], expected_title) if expected_title else 1.0
        return (
            sim < 0.75,
            f["has_problems"],
            prefs.index(f["format"]),
            not (f["listed_for_download"] or f["listed_as_paper"]),
            f["size_bytes"] is None,
            -round(sim, 1),
        )

    return sorted(usable, key=key)


# ---------------------------------------------------------------------------
# Fallback URLs
# ---------------------------------------------------------------------------

_mirror_state: dict = {"base": None, "checked": 0.0}


def _client(timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        proxy=config.fallback_proxy_url or None,
        timeout=httpx.Timeout(timeout, connect=15.0),
        follow_redirects=True,
        headers={"User-Agent": _UA, "Accept": "application/json,*/*;q=0.5"},
    )


def _api_url(base: str) -> str:
    path = config.fallback_api_path or ""
    return base.rstrip("/") + ("/" + path.lstrip("/") if path else "")


def _is_api_answer(resp: httpx.Response) -> dict | None:
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) and "download_url" in data else None


async def probe_urls(force: bool = False) -> list[dict]:
    """Which Fallback URLs answer (no file requested, so nothing is spent)."""
    results = []
    chosen = False
    async with _client(timeout=15.0) as client:
        for i, base in enumerate(config.fallback_urls, 1):
            started = time.monotonic()
            try:
                resp = await client.get(_api_url(base))
                ok = _is_api_answer(resp) is not None
                detail = f"HTTP {resp.status_code}" + ("" if ok else " (not the expected JSON)")
            except httpx.HTTPError as exc:
                ok, detail = False, f"network error ({type(exc).__name__})"
            results.append({"url": f"Fallback URL {i}", "ok": ok, "detail": detail,
                            "seconds": round(time.monotonic() - started, 1)})
            if ok and not chosen:
                chosen = True
                _mirror_state.update(base=base, checked=time.monotonic())
            if ok and not force:
                break
    return results


async def _ordered_bases() -> list[str]:
    bases = list(config.fallback_urls)
    preferred = _mirror_state.get("base")
    if preferred in bases and time.monotonic() - _mirror_state["checked"] < _MIRROR_TTL:
        bases.remove(preferred)
        bases.insert(0, preferred)
    return bases


async def warm() -> None:
    """Find a Fallback URL that is up while the slower tiers run."""
    if not api_configured():
        return
    if _mirror_state.get("base") and time.monotonic() - _mirror_state["checked"] < _MIRROR_TTL:
        return
    try:
        await probe_urls()
    except Exception as exc:
        logger.debug("Fallback URL probe failed: %s", _redact(exc))


async def request_link(md5: str, domain_index: int | None = None) -> tuple[str | None, str]:
    """``(download_url, "")`` or ``(None, reason)``.

    A Fallback URL that cannot be reached, or answers with a server error or
    something other than the API's JSON, is skipped for the next one. A JSON
    refusal (unknown file, key problem, allowance used up) is final: every
    Fallback URL serves the same account.
    """
    params: dict = {"md5": md5, "key": config.fallback_api_key}
    if domain_index is not None:
        params["domain_index"] = domain_index
    reasons = []
    async with _client() as client:
        for base in await _ordered_bases():
            label = f"Fallback URL {config.fallback_urls.index(base) + 1}"
            try:
                resp = await client.get(_api_url(base), params=params)
            except httpx.HTTPError as exc:
                reasons.append(f"{label}: network error ({type(exc).__name__})")
                continue
            data = _is_api_answer(resp)
            if data is None or resp.status_code >= 500:
                reasons.append(f"{label}: HTTP {resp.status_code}")
                continue
            _mirror_state.update(base=base, checked=time.monotonic())
            if resp.status_code in (200, 204) and data.get("download_url"):
                return str(data["download_url"]), ""
            return None, _redact(f"{label}: {data.get('error') or f'HTTP {resp.status_code}'}")
    return None, "; ".join(reasons) or "no Fallback URL configured"


def _sniff(path: Path) -> str | None:
    with path.open("rb") as fh:
        head = fh.read(1024)
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as archive:
                if archive.read("mimetype").strip() == b"application/epub+zip":
                    return "epub"
        except (KeyError, zipfile.BadZipFile):
            return None
    return None


def cached_file(md5: str) -> tuple[Path, str] | None:
    """A copy already downloaded (costs nothing to reuse)."""
    for kind, ext in _EXT.items():
        path = config.pdf_cache_dir / f"fallback-{md5}{ext}"
        if path.is_file() and path.stat().st_size > 0:
            return path, kind
    return None


async def _stream(url: str, md5: str) -> tuple[Path | None, str | None, str]:
    fd, tmp_name = tempfile.mkstemp(dir=config.pdf_cache_dir, suffix=".tmp")
    tmp = Path(tmp_name)
    digest = hashlib.md5()
    size = 0
    try:
        async with _client(timeout=120.0) as client:
            async with client.stream("GET", url, headers={"Accept": "*/*"}) as resp:
                if resp.status_code != 200:
                    return None, None, f"download link answered HTTP {resp.status_code}"
                with open(fd, "wb", closefd=True) as out:
                    fd = -1
                    async for chunk in resp.aiter_bytes(65536):
                        size += len(chunk)
                        if size > _MAX_BYTES:
                            return None, None, f"file exceeds {_MAX_BYTES // (1024 * 1024)} MB"
                        digest.update(chunk)
                        out.write(chunk)
        if digest.hexdigest() != md5:
            return None, None, "downloaded file does not match the listed MD5 (discarded)"
        kind = _sniff(tmp)
        if kind is None:
            return None, None, "downloaded file is neither a PDF nor an EPUB"
        dest = config.pdf_cache_dir / f"fallback-{md5}{_EXT[kind]}"
        tmp.replace(dest)
        return dest, kind, f"{kind.upper()} ({size // 1024} KB)"
    except httpx.HTTPError as exc:
        return None, None, f"download failed ({type(exc).__name__})"
    finally:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)


async def download(md5: str) -> tuple[Path | None, str | None, str]:
    """``(path, kind, detail)`` for the file with *md5*; path None on failure.

    A copy already on disk is reused. When the first download server's link
    fails, a second server is asked for once.
    """
    md5 = (md5 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None, None, "not an MD5 hash"
    hit = cached_file(md5)
    if hit:
        return hit[0], hit[1], "already downloaded"
    if not api_configured():
        return None, None, "no Fallback URL or key configured"
    config.evict_cache_lru()
    detail = ""
    for domain_index in (None, 1):
        link, reason = await request_link(md5, domain_index)
        if not link:
            return None, None, reason
        path, kind, detail = await _stream(link, md5)
        if path:
            return path, kind, detail
        logger.info("Fallback download of %s failed: %s", md5, _redact(detail))
        if "MD5" in detail or "neither" in detail:
            break  # a different server will not change the file
    return None, None, _redact(detail)
