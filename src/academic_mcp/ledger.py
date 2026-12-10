"""Research ledger: what each research task found, fetched, failed to fetch and
sent to the model.

Every research tool call runs inside a *call scope* (a context variable set by
the tools/call handler) that names a ledger. The ledger id is minted on the
first call and returned in the tool's text, so the model can pass it to later
calls; calls without one are still tied to the authenticated caller and a
time, so a report can be built with ``since``.

What the ledger can know, and what it cannot: it records what the server
*sent*. It cannot know what a client kept (a client may save a long result to
a file or cut it), what the model read, or what it relied on. Delivery
records therefore carry the result size and a flag when a single result was
above a known client threshold.

Recording never raises: a ledger failure is logged and the tool carries on.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# Fixed reason codes for a failed acquisition stage. ``identity_mismatch``
# (a source served a different work, rejected by the identity gate) is
# specific to this server and matters to the user more than most.
REASON_CODES = (
    "not_oa", "http_401", "http_403", "paywall_detected", "antibot_challenge",
    "rate_limited_429", "timeout", "doi_unresolvable", "pdf_parse_failed",
    "scanned_no_text_layer", "html_abstract_only", "licence_blocked",
    "identity_mismatch", "not_found_404", "network_error", "other",
)

# Single-result sizes above which a client may not hand the whole result to
# the model. Claude Code writes a result over 50,000 characters to a file
# unless the tool raises the limit with anthropic/maxResultSizeChars, and cuts
# results over MAX_MCP_OUTPUT_TOKENS (25,000 by default; estimated here at
# 3 characters per token, which errs towards flagging). claude.ai and Claude
# Desktop write results over about 150,000 characters to the sandbox.
CLAUDE_CODE_FILE_CHARS = 50_000
CLAUDE_CODE_TOKEN_CHARS = 25_000 * 3
CLAUDE_AI_FILE_CHARS = 150_000

LEDGER_ID_RE = re.compile(r"^L-[A-Za-z0-9_-]{12}$")
PAPER_ID_RE = re.compile(r"^p[0-9a-f]{12}$")

# Status of a paper, derived from its events.
STATUSES = ("in_zotero", "cached", "fetched_now", "abstract_only", "failed", "pending", "found")


# ---------------------------------------------------------------------------
# Identity helpers
# ---------------------------------------------------------------------------

def new_ledger_id() -> str:
    return "L-" + secrets.token_urlsafe(9)  # 12 url-safe characters, 72 bits


def normalize_doi(doi: str | None) -> str:
    d = (doi or "").strip()
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", d, flags=re.I)
    return d.lower()


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def paper_key(*, doi: str | None = None, zotero_key: str | None = None,
              url: str | None = None, title: str | None = None) -> str | None:
    """The identity a paper is filed under: DOI first, then title, then handles."""
    d = normalize_doi(doi)
    if d and not d.startswith(("url:", "zotero:")):
        return "doi:" + d
    if title and _norm_title(title):
        return "title:" + _norm_title(title)
    if zotero_key:
        return "zotero:" + zotero_key.upper()
    if url:
        return "url:" + url.strip()
    if d:
        return d
    return None


def paper_id_for(key: str) -> str:
    return "p" + hashlib.sha1(key.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Reason codes
# ---------------------------------------------------------------------------

_REASON_PATTERNS: list[tuple[str, str]] = [
    (r"identity|different (work|document)|mismatch", "identity_mismatch"),
    (r"\b401\b|login required", "http_401"),
    (r"\b403\b|subscription required|forbidden", "http_403"),
    (r"\b429\b|rate.?limit", "rate_limited_429"),
    (r"\b404\b|not found", "not_found_404"),
    (r"captcha|cloudflare|challenge|anti.?bot|turnstile|\b503\b", "antibot_challenge"),
    (r"time(d)?.?out", "timeout"),
    (r"abstract", "html_abstract_only"),
    (r"paywall|landing or login page|not a pdf", "paywall_detected"),
    (r"scanned|no text layer|ocr", "scanned_no_text_layer"),
    (r"pars|extract|corrupt|damaged", "pdf_parse_failed"),
    (r"licen[cs]e", "licence_blocked"),
    (r"not (open access|oa)|no oa|closed access|no free", "not_oa"),
    (r"doi.*(unresolv|resolve)|unresolv|invalid doi", "doi_unresolvable"),
    (r"network error|connect|dns|ssl", "network_error"),
]


def reason_code(text: str | None) -> str:
    t = (text or "").lower()
    for pattern, code in _REASON_PATTERNS:
        if re.search(pattern, t):
            return code
    return "other"


_VIA_STAGE = {
    "direct": "pdf_url",
    "download": "pdf_url",
    "institutional proxy": "proxy",
    "browser": "stealth_browser",
    "fallback service": "fallback_service",
}


def stage_for_source(source: str) -> str:
    """Normalise a fetch result's source label into a pipeline stage name."""
    s = (source or "").lower()
    if s.startswith(("zotero_", "sqlite_")) or "zotero" in s:
        return "zotero_attachment"
    if "(cached)" in s or s == "cache":
        return "cache"
    if "unpaywall" in s or s.startswith("oa"):
        return "unpaywall_oa"
    if "core.ac.uk" in s or s.startswith("core"):
        return "core"
    if s.startswith("html") or "html_extraction" in s:
        return "publisher_html"
    if "proxied" in s or "proxy" in s:
        return "proxy"
    if "browser" in s or "stealth" in s:
        return "stealth_browser"
    if "fallback" in s:
        return "fallback_service"
    if "document" in s or "markitdown" in s:
        return "fetch_document_conversion"
    return re.sub(r"[^a-z0-9_]+", "_", s).strip("_")[:40] or "unknown"


def is_zotero_source(source: str) -> bool:
    return (source or "").lower().startswith(("zotero_", "sqlite_"))


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def _db_path() -> Path:
    configured = os.getenv("LEDGER_DB_PATH", "").strip()
    if configured:
        return Path(configured).expanduser()
    cache = Path(os.getenv("PDF_CACHE_DIR", "/var/cache/academic-mcp/pdfs")).expanduser()
    return cache.parent / "ledger.sqlite3"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledgers (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title TEXT
);
CREATE INDEX IF NOT EXISTS ledgers_owner ON ledgers(owner, updated_at);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    result_chars INTEGER,
    is_error INTEGER,
    size_flags TEXT
);
CREATE INDEX IF NOT EXISTS calls_ledger ON calls(ledger_id);
CREATE INDEX IF NOT EXISTS calls_owner ON calls(owner, started_at);
CREATE TABLE IF NOT EXISTS papers (
    ledger_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    key TEXT NOT NULL,
    doi TEXT,
    title TEXT,
    authors TEXT,
    year TEXT,
    venue TEXT,
    url TEXT,
    zotero_key TEXT,
    zotero_library TEXT,
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ledger_id, paper_id)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    call_id INTEGER,
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_paper ON events(ledger_id, paper_id, id);
CREATE TABLE IF NOT EXISTS citation_cache (
    key TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS annotations (
    ledger_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    used_in_answer INTEGER NOT NULL,
    notes TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (ledger_id, paper_id)
);
"""


class Store:
    """Small synchronous SQLite store. Writes are tiny; WAL keeps readers apart."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Writes happen on the event loop: no fsync per commit. Under WAL this
        # cannot corrupt the database; a power cut may lose the last moments.
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)

    def _exec(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # ── ledgers ──────────────────────────────────────────────────────
    def owner_of(self, ledger_id: str) -> str | None:
        rows = self._query("SELECT owner FROM ledgers WHERE id = ?", (ledger_id,))
        return rows[0]["owner"] if rows else None

    def resolve(self, requested: str | None, owner: str) -> tuple[str, str | None]:
        """The ledger to record into, and a note when the request was not honoured.

        An id that does not exist, or that belongs to someone else, is never
        written to: a fresh ledger is minted instead and the note says why.
        """
        note = None
        if requested:
            requested = requested.strip()
            existing = self.owner_of(requested) if LEDGER_ID_RE.match(requested) else None
            if existing == owner:
                self._exec("UPDATE ledgers SET updated_at = ? WHERE id = ?", (_now(), requested))
                return requested, None
            note = f"ledger {requested} was not found; recording under a new ledger"
        ledger_id = new_ledger_id()
        now = _now()
        self._exec("INSERT INTO ledgers (id, owner, created_at, updated_at) VALUES (?, ?, ?, ?)",
                   (ledger_id, owner, now, now))
        return ledger_id, note

    def set_title(self, ledger_id: str, title: str) -> None:
        self._exec("UPDATE ledgers SET title = ? WHERE id = ?", (title[:200], ledger_id))

    def owned_ledgers(self, owner: str, ledger_ids: list[str] | None, since: str | None) -> list[str]:
        """Ledger ids the owner may read: the named ones, plus any active since *since*."""
        out: list[str] = []
        for lid in ledger_ids or []:
            if LEDGER_ID_RE.match(lid or "") and self.owner_of(lid) == owner and lid not in out:
                out.append(lid)
        if since:
            for row in self._query(
                "SELECT id FROM ledgers WHERE owner = ? AND updated_at >= ? ORDER BY created_at",
                (owner, since),
            ):
                if row["id"] not in out:
                    out.append(row["id"])
        return out

    # ── calls ────────────────────────────────────────────────────────
    def start_call(self, ledger_id: str, owner: str, tool: str, args: dict) -> int:
        cur = self._exec(
            "INSERT INTO calls (ledger_id, owner, tool, args, started_at) VALUES (?, ?, ?, ?, ?)",
            (ledger_id, owner, tool, _compact_args(args), _now()),
        )
        return int(cur.lastrowid)

    def finish_call(self, call_id: int, result_chars: int, is_error: bool, size_flags: list[str]) -> None:
        self._exec(
            "UPDATE calls SET finished_at = ?, result_chars = ?, is_error = ?, size_flags = ? WHERE id = ?",
            (_now(), result_chars, int(is_error), json.dumps(size_flags), call_id),
        )

    # ── papers and events ────────────────────────────────────────────
    def upsert_paper(self, ledger_id: str, key: str, meta: dict) -> str:
        pid = paper_id_for(key)
        now = _now()
        authors = meta.get("authors")
        if isinstance(authors, list):
            authors = json.dumps([str(a) for a in authors[:20]], ensure_ascii=False)
        elif authors:
            authors = json.dumps([str(authors)], ensure_ascii=False)
        values = {
            "doi": normalize_doi(meta.get("doi")) or None,
            "title": _plain(meta.get("title")),
            "authors": authors or None,
            "year": str(meta["year"]) if meta.get("year") else None,
            "venue": _plain(meta.get("venue")),
            "url": meta.get("url") or None,
            "zotero_key": meta.get("zotero_key") or None,
            "zotero_library": meta.get("zotero_library") or None,
        }
        if values["doi"] and values["doi"].startswith(("url:", "zotero:", "isbn:")):
            values["doi"] = None
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO papers (ledger_id, paper_id, key, first_seen, updated_at) "
                "VALUES (?, ?, ?, ?, ?)", (ledger_id, pid, key, now, now))
            # Fill gaps; never overwrite known metadata with empty values.
            sets = ", ".join(f"{k} = COALESCE({k}, ?)" for k in values)
            self._conn.execute(
                f"UPDATE papers SET {sets}, updated_at = ? WHERE ledger_id = ? AND paper_id = ?",
                (*values.values(), now, ledger_id, pid))
            self._conn.commit()
        return pid

    def add_event(self, ledger_id: str, paper_id: str, call_id: int | None, kind: str, data: dict) -> None:
        self._exec(
            "INSERT INTO events (ledger_id, paper_id, call_id, kind, at, data) VALUES (?, ?, ?, ?, ?, ?)",
            (ledger_id, paper_id, call_id, kind, _now(), json.dumps(data, ensure_ascii=False, default=str)),
        )
        if call_id is None or kind == "acquisition":
            # Outside a call (or a fetch finishing after its call): keep
            # 'since' reports current. Calls touch the ledger when they open.
            self._exec("UPDATE ledgers SET updated_at = ? WHERE id = ?", (_now(), ledger_id))

    def annotate(self, ledger_id: str, paper_ids: list[str], used: bool, notes: str | None) -> int:
        n = 0
        for pid in paper_ids:
            if not self._query("SELECT 1 FROM papers WHERE ledger_id = ? AND paper_id = ?", (ledger_id, pid)):
                continue
            self._exec(
                "INSERT OR REPLACE INTO annotations (ledger_id, paper_id, used_in_answer, notes, at) "
                "VALUES (?, ?, ?, ?, ?)", (ledger_id, pid, int(used), (notes or "")[:2000] or None, _now()))
            n += 1
        return n

    # ── reading ──────────────────────────────────────────────────────
    def papers(self, ledger_ids: list[str]) -> list[sqlite3.Row]:
        if not ledger_ids:
            return []
        marks = ",".join("?" * len(ledger_ids))
        return self._query(f"SELECT * FROM papers WHERE ledger_id IN ({marks}) ORDER BY first_seen", ledger_ids)

    def events(self, ledger_ids: list[str], paper_id: str | None = None) -> list[sqlite3.Row]:
        if not ledger_ids:
            return []
        marks = ",".join("?" * len(ledger_ids))
        sql = (f"SELECT e.*, c.tool AS call_tool, c.started_at AS call_started, c.result_chars, c.size_flags "
               f"FROM events e LEFT JOIN calls c ON c.id = e.call_id WHERE e.ledger_id IN ({marks})")
        params: list = list(ledger_ids)
        if paper_id:
            sql += " AND e.paper_id = ?"
            params.append(paper_id)
        return self._query(sql + " ORDER BY e.id", params)

    def calls(self, ledger_ids: list[str]) -> list[sqlite3.Row]:
        if not ledger_ids:
            return []
        marks = ",".join("?" * len(ledger_ids))
        return self._query(f"SELECT * FROM calls WHERE ledger_id IN ({marks}) ORDER BY id", ledger_ids)

    def annotations(self, ledger_ids: list[str]) -> dict[tuple[str, str], sqlite3.Row]:
        if not ledger_ids:
            return {}
        marks = ",".join("?" * len(ledger_ids))
        rows = self._query(f"SELECT * FROM annotations WHERE ledger_id IN ({marks})", ledger_ids)
        return {(r["ledger_id"], r["paper_id"]): r for r in rows}


def _plain(text: Any) -> str | None:
    """Titles and venues arrive with HTML entities or tags from some sources."""
    if not text:
        return None
    import html
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", str(text)))).strip()[:500] or None


def _compact_args(args: dict) -> str:
    out = {}
    for k, v in (args or {}).items():
        if k.startswith("_"):
            continue
        if isinstance(v, str) and len(v) > 300:
            v = v[:300] + "…"
        elif isinstance(v, list) and len(v) > 20:
            v = v[:20] + ["…"]
        out[k] = v
    return json.dumps(out, ensure_ascii=False, default=str)[:4000]


_store: Store | None = None
_store_lock = threading.Lock()


def store() -> Store:
    global _store
    with _store_lock:
        if _store is None:
            _store = Store(_db_path())
        return _store


def reset_store_for_tests(path: Path | None = None) -> Store | None:
    global _store
    with _store_lock:
        _store = Store(path) if path else None
        return _store


# ---------------------------------------------------------------------------
# Call scope
# ---------------------------------------------------------------------------

@dataclass
class CallScope:
    ledger_id: str
    owner: str
    tool: str
    call_id: int
    max_result_chars: int | None = None
    note: str | None = None
    started: float = field(default_factory=time.monotonic)


_scope: contextvars.ContextVar[CallScope | None] = contextvars.ContextVar("ledger_scope", default=None)
_background: contextvars.ContextVar[bool] = contextvars.ContextVar("ledger_background", default=False)


def mark_background() -> None:
    """Acquisitions from here on (in this task) are the server's own prewarming."""
    _background.set(True)


def current() -> CallScope | None:
    return _scope.get()


def begin_call(tool: str, owner: str, requested_ledger: str | None, args: dict,
               max_result_chars: int | None = None) -> tuple[CallScope | None, Any]:
    """Open a call scope. Returns (scope, token); both None if the ledger is unavailable."""
    try:
        s = store()
        ledger_id, note = s.resolve(requested_ledger, owner)
        call_id = s.start_call(ledger_id, owner, tool, args)
    except Exception:
        logger.exception("ledger: could not open a call scope for %s", tool)
        return None, None
    scope = CallScope(ledger_id, owner, tool, call_id, max_result_chars, note)
    return scope, _scope.set(scope)


def size_flags(result_chars: int, max_result_chars: int | None) -> list[str]:
    """Known client thresholds a single result of this size is above."""
    flags = []
    if result_chars > (max_result_chars or CLAUDE_CODE_FILE_CHARS):
        flags.append("claude_code_saved_to_file")
    if result_chars > CLAUDE_CODE_TOKEN_CHARS:
        flags.append("claude_code_token_limit")
    if result_chars > CLAUDE_AI_FILE_CHARS:
        flags.append("claude_ai_saved_to_file")
    return flags


def end_call(scope: CallScope | None, token: Any, result_chars: int, is_error: bool,
             deliveries: list[dict]) -> list[str]:
    """Close the scope; record deliveries harvested from the result. Returns size flags."""
    if scope is None:
        return []
    flags = size_flags(result_chars, scope.max_result_chars)
    try:
        s = store()
        s.finish_call(scope.call_id, result_chars, is_error, flags)
        for d in deliveries:
            _record_delivery(scope, d, result_chars, flags)
    except Exception:
        logger.exception("ledger: could not close call %s", scope.call_id)
    finally:
        try:
            _scope.reset(token)
        except Exception:
            pass
    return flags


def _paper(scope: CallScope, meta: dict) -> str | None:
    key = paper_key(doi=meta.get("doi"), zotero_key=meta.get("zotero_key"),
                    url=meta.get("url"), title=meta.get("title"))
    if not key:
        return None
    s = store()
    zkey = (meta.get("zotero_key") or "").upper()
    if zkey and not key.startswith("doi:"):
        # The same Zotero item, first seen by title (a DOI-less search hit).
        rows = s._query("SELECT key FROM papers WHERE ledger_id = ? AND zotero_key = ? ORDER BY first_seen LIMIT 1",
                        (scope.ledger_id, zkey))
        if rows:
            return s.upsert_paper(scope.ledger_id, rows[0]["key"], meta)
    if key.startswith("doi:"):
        # Already filed (perhaps under its title) with this DOI: same row.
        rows = s._query("SELECT key FROM papers WHERE ledger_id = ? AND doi = ? ORDER BY first_seen LIMIT 1",
                        (scope.ledger_id, key[4:]))
        if rows:
            return s.upsert_paper(scope.ledger_id, rows[0]["key"], meta)
        # First seen by title, now with a DOI: adopt the DOI-less title row.
        if meta.get("title"):
            tkey = "title:" + _norm_title(meta["title"])
            rows = s._query("SELECT doi FROM papers WHERE ledger_id = ? AND key = ?", (scope.ledger_id, tkey))
            if rows and not rows[0]["doi"]:
                return s.upsert_paper(scope.ledger_id, tkey, meta)
    return s.upsert_paper(scope.ledger_id, key, meta)


def _safe(fn):
    def wrapper(*args, **kwargs):
        if _scope.get() is None:
            return None
        try:
            return fn(_scope.get(), *args, **kwargs)
        except Exception:
            logger.exception("ledger: %s failed", fn.__name__)
            return None
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


# ---------------------------------------------------------------------------
# Recorders (no-ops outside a call scope)
# ---------------------------------------------------------------------------

def hit_meta(hit: Any) -> dict:
    """Paper metadata from a SearchHit (or a dict with the same names)."""
    g = (lambda k: hit.get(k)) if isinstance(hit, dict) else (lambda k: getattr(hit, k, None))
    library = None
    if g("zotero_library_type") == "group" and g("zotero_group_id"):
        library = f"groups/{g('zotero_group_id')}"
    elif g("zotero_key"):
        library = "user"
    return {
        "doi": g("doi"), "title": g("title"), "authors": g("authors") or [],
        "year": g("year"), "venue": g("venue"), "url": g("url"),
        "zotero_key": g("zotero_key"), "zotero_library": library,
    }


@_safe
def note_discovery(scope: CallScope, hits: list, query: str, *, filters: dict | None = None,
                   abstracts_sent: bool = False, abstract_chars: int = 400) -> list[str]:
    """Record a ranked list of search hits. Returns their paper ids, in order."""
    ids = []
    for rank, hit in enumerate(hits, start=1):
        meta = hit_meta(hit)
        pid = _paper(scope, meta)
        if not pid:
            continue
        ids.append(pid)
        g = (lambda k: hit.get(k)) if isinstance(hit, dict) else (lambda k: getattr(hit, k, None))
        store().add_event(scope.ledger_id, pid, scope.call_id, "discovery", {
            "query": (query or "")[:500], "tool": scope.tool, "rank": rank,
            "sources": list(g("found_in") or []), "filters": filters or {},
        })
        in_zotero = bool(g("in_zotero"))
        store().add_event(scope.ledger_id, pid, scope.call_id, "availability", {
            "in_zotero": in_zotero, "zotero_key": g("zotero_key"),
            "zotero_library": meta.get("zotero_library"), "has_oa_pdf": bool(g("has_oa_pdf")),
            "retracted": bool(g("retracted")),
        })
        abstract = g("abstract") or ""
        if abstracts_sent and abstract:
            store().add_event(scope.ledger_id, pid, scope.call_id, "delivery", {
                "kind": "abstract_only", "body_chars": min(len(abstract), abstract_chars),
                "total_chars": None, "pct": None, "sections_sent": [], "sections_omitted": [],
                "server_truncated": len(abstract) > abstract_chars, "tool": scope.tool,
            })
    return ids


@_safe
def note_acquisition_start(scope: CallScope, *, doi=None, zotero_key=None, url=None, title=None,
                           prior: dict | None = None) -> str | None:
    pid = _paper(scope, {"doi": doi, "zotero_key": zotero_key, "url": url, "title": title})
    if pid:
        store().add_event(scope.ledger_id, pid, scope.call_id, "acquisition_start", {
            "tool": scope.tool, "prior": prior or {}, "background": _background.get(),
        })
    return pid


def acquisition_record(fa: Any, attempts: list[dict], rejections: list[dict],
                       prior: dict | None = None) -> dict:
    """The ordered stage list and outcome for one fetch_article result."""
    stages: list[dict] = []
    prior = prior or {}
    if prior.get("in_cache"):
        stages.append({"stage": "cache", "outcome": "available", "reason": None,
                       "detail": "text already in Academic's cache", "url": None})
    for a in attempts or []:
        result = str(a.get("result") or "")
        ok = result.startswith("got ")
        stages.append({
            "stage": _VIA_STAGE.get(str(a.get("via") or ""), stage_for_source(str(a.get("via") or ""))),
            "outcome": "ok" if ok else "failed",
            "reason": None if ok else reason_code(result),
            "detail": result[:200],
            "url": _https_or_none(a.get("url")),
        })
    for r in rejections or []:
        stages.append({
            "stage": stage_for_source(str(r.get("source") or "")),
            "outcome": "rejected", "reason": "identity_mismatch",
            "detail": f"served '{str(r.get('found_title') or 'a different work')[:120]}' ({r.get('reason')})",
            "url": None,
        })
    source = getattr(fa, "source", "") or ""
    error = getattr(fa, "error", None)
    ok = bool(source) and not error
    if ok:
        stages.append({"stage": stage_for_source(source), "outcome": "ok", "reason": None,
                       "detail": source[:200], "url": None})
    elif not any(s["outcome"] == "failed" for s in stages):
        hints = " ".join(getattr(fa, "failure_hints", None) or [])
        stages.append({"stage": "all_sources", "outcome": "failed",
                       "reason": reason_code(f"{error or ''} {hints}"),
                       "detail": (error or "no source returned text")[:300], "url": None})
    meta = getattr(fa, "metadata", None) or {}
    warnings = list(getattr(fa, "content_warnings", None) or [])
    return {
        "outcome": "ok" if ok else "failed",
        "source": source,
        "stage": stage_for_source(source) if ok else (stages[-1]["stage"] if stages else None),
        "reason": None if ok else next((s["reason"] for s in reversed(stages) if s["reason"]), "other"),
        "stages": stages,
        "zotero_key": meta.get("zotero_key"),
        "attachment_key": meta.get("attachment_key") or meta.get("zotero_attachment_key"),
        "zotero_library": meta.get("library"),
        "identity": (getattr(fa, "identity", None) or {}).get("status"),
        "warnings": warnings[:5],
        "total_chars": getattr(fa, "total_chars", 0) or None,
        "browser_acquisition": (getattr(fa, "browser_acquisition", None) or {}).get("id"),
        "prior": prior,
    }


@_safe
def note_acquisition(scope: CallScope, fa: Any, attempts: list[dict], rejections: list[dict],
                     *, requested: dict | None = None, prior: dict | None = None) -> str | None:
    meta = dict(getattr(fa, "metadata", None) or {})
    req = requested or {}
    pid = _paper(scope, {
        "doi": getattr(fa, "doi", None) or req.get("doi"), "title": meta.get("title") or req.get("title"),
        "authors": meta.get("authors"), "year": meta.get("year"), "venue": meta.get("venue"),
        "url": req.get("url"), "zotero_key": meta.get("zotero_key") or req.get("zotero_key"),
        "zotero_library": meta.get("library"),
    })
    if pid:
        record = acquisition_record(fa, attempts, rejections, prior)
        record["background"] = _background.get()
        store().add_event(scope.ledger_id, pid, scope.call_id, "acquisition", record)
    return pid


def delivery_record(*, paper: dict, kind: str, body_chars: int, total_chars: int | None,
                    sections_sent: list[str] | None = None, sections_omitted: list[str] | None = None,
                    server_truncated: bool = False) -> dict:
    """A delivery to attach to a result item (harvested when the call ends)."""
    pct = None
    if total_chars:
        pct = round(min(100.0, 100.0 * body_chars / total_chars), 1)
    return {
        "paper": {k: v for k, v in paper.items() if v},
        "kind": kind, "body_chars": int(body_chars), "total_chars": total_chars or None, "pct": pct,
        "sections_sent": [s[:120] for s in (sections_sent or [])][:60],
        "sections_omitted": [s[:120] for s in (sections_omitted or [])][:60],
        "server_truncated": bool(server_truncated),
    }


def _record_delivery(scope: CallScope, d: dict, result_chars: int, flags: list[str]) -> None:
    pid = _paper(scope, d.get("paper") or {})
    if not pid:
        return
    data = {k: v for k, v in d.items() if k != "paper"}
    data.update({"tool": scope.tool, "result_chars": result_chars, "client_risk": flags})
    store().add_event(scope.ledger_id, pid, scope.call_id, "delivery", data)


@_safe
def note_delivery(scope: CallScope, record: dict) -> None:
    """Record a delivery immediately (result size filled in when known)."""
    _record_delivery(scope, record, 0, [])


@_safe
def note_zotero_saved(scope: CallScope, *, doi=None, title=None, item_key=None,
                      attachment: bool | None = None, status: str = "", newly_saved: bool = True) -> None:
    pid = _paper(scope, {"doi": doi, "title": title, "zotero_key": item_key})
    if pid:
        store().add_event(scope.ledger_id, pid, scope.call_id, "zotero_save", {
            "item_key": item_key, "attachment": attachment, "status": status[:200],
            "newly_saved": newly_saved,
        })


@_safe
def note_retraction(scope: CallScope, *, doi: str, status: str, detail: str = "",
                    only_existing: bool = False) -> None:
    """Record a retraction/editorial notice. With only_existing, only for papers
    this ledger already holds (a library-wide scan must not add papers)."""
    key = paper_key(doi=doi)
    if not key:
        return
    if only_existing and not store()._query(
            "SELECT 1 FROM papers WHERE ledger_id = ? AND (key = ? OR doi = ?)",
            (scope.ledger_id, key, normalize_doi(doi))):
        return
    pid = _paper(scope, {"doi": doi})
    if pid:
        store().add_event(scope.ledger_id, pid, scope.call_id, "retraction",
                          {"status": status, "detail": detail[:300]})


def _https_or_none(url: Any) -> str | None:
    u = str(url or "")
    return u if u.startswith("https://") else None


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _paper_state(paper: sqlite3.Row, events: list[sqlite3.Row], annotation) -> dict:
    discoveries, deliveries, acquisitions = [], [], []
    prior_zotero = False
    prior_cache = False
    zotero_key = paper["zotero_key"]
    attachment: bool | None = None  # None: not known (search hits do not say)
    saved = None
    retraction = None
    pending = False
    for e in events:
        data = json.loads(e["data"])
        kind = e["kind"]
        if kind == "discovery":
            discoveries.append({**data, "at": e["at"]})
        elif kind == "availability":
            prior_zotero = prior_zotero or bool(data.get("in_zotero"))
            zotero_key = zotero_key or data.get("zotero_key")
            if data.get("retracted") and not retraction:
                retraction = {"status": "retracted", "detail": "flagged in search metadata"}
        elif kind == "acquisition_start":
            pending = pending or not data.get("background")
            prior_cache = prior_cache or bool((data.get("prior") or {}).get("in_cache"))
            prior_zotero = prior_zotero or bool((data.get("prior") or {}).get("in_zotero"))
        elif kind == "acquisition":
            if not data.get("background"):
                pending = False
            # A background prewarm that failed was never asked for: it stays
            # in the history but does not make the paper "failed".
            if data.get("outcome") == "ok" or not data.get("background"):
                acquisitions.append({**data, "at": e["at"], "tool": e["call_tool"]})
            if data.get("zotero_key"):
                zotero_key = data["zotero_key"]
            if data.get("attachment_key") or (data.get("outcome") == "ok" and is_zotero_source(data.get("source", ""))):
                attachment = True
        elif kind == "delivery":
            deliveries.append({**data, "at": e["at"], "call_started": e["call_started"]})
        elif kind == "zotero_save":
            saved = {**data, "at": e["at"]}
            zotero_key = zotero_key or data.get("item_key")
        elif kind == "retraction":
            retraction = data
        elif kind == "zotero_recheck":
            zotero_key = data.get("item_key") or zotero_key
            if data.get("present"):
                prior_zotero = True
            attachment = bool(data.get("attachment"))

    last = acquisitions[-1] if acquisitions else None
    full_kinds = {"full_text", "sections", "range", "preview", "passages"}
    if pending:
        status = "pending"
    elif last and last["outcome"] == "ok":
        if is_zotero_source(last.get("source", "")) or last.get("stage") == "zotero_attachment":
            status = "in_zotero"
        elif prior_cache or last.get("stage") == "cache":
            status = "cached"
        else:
            status = "fetched_now"
    elif last:
        status = "failed"
    elif any(d.get("kind") in full_kinds for d in deliveries):
        status = "fetched_now"
    elif deliveries:
        status = "abstract_only"
    else:
        status = "found"

    sent = _delivery_summary(deliveries)
    authors = json.loads(paper["authors"]) if paper["authors"] else []
    return {
        "paper_id": paper["paper_id"],
        "ledger_id": paper["ledger_id"],
        "doi": paper["doi"],
        "title": paper["title"] or (paper["doi"] or paper["key"]),
        "authors": authors,
        "year": paper["year"],
        "venue": paper["venue"],
        "url": _https_or_none(paper["url"]),
        "status": status,
        "queries": sorted({d["query"] for d in discoveries if d.get("query")}),
        "sources": sorted({s for d in discoveries for s in d.get("sources", [])}),
        "best_rank": min((d["rank"] for d in discoveries if d.get("rank")), default=None),
        "last_stage": last.get("stage") if last else None,
        "last_reason": last.get("reason") if last else None,
        "zotero": {
            "present": bool(prior_zotero or zotero_key or (last and is_zotero_source(last.get("source", "")))),
            "prior": prior_zotero,
            "item_key": zotero_key,
            "library": paper["zotero_library"],
            "attachment": attachment,
            "saved_by_academic": bool(saved and saved.get("item_key") and saved.get("newly_saved", True)),
        },
        "sent": sent,
        "retraction": retraction,
        "cited_in_answer": bool(annotation and annotation["used_in_answer"]),
        "notes": annotation["notes"] if annotation else None,
    }


def _delivery_summary(deliveries: list[dict]) -> dict:
    if not deliveries:
        return {"kind": "none", "deliveries": 0, "body_chars": 0, "total_chars": None, "pct": None,
                "sections_sent": [], "sections_omitted": [], "server_truncated": False, "client_risk": []}
    order = ["none", "abstract_only", "section_map", "passages", "preview", "range", "sections", "full_text"]
    kind = max((d.get("kind", "none") for d in deliveries), key=lambda k: order.index(k) if k in order else 0)
    total = max((d.get("total_chars") or 0 for d in deliveries), default=0) or None
    body = sum(d.get("body_chars") or 0 for d in deliveries if d.get("kind") != "abstract_only")
    if kind == "abstract_only":
        body = max(d.get("body_chars") or 0 for d in deliveries)
    sent_sections = sorted({s for d in deliveries for s in d.get("sections_sent") or []})
    omitted = sorted({s for d in deliveries for s in d.get("sections_omitted") or []} - set(sent_sections))
    pct = round(min(100.0, 100.0 * body / total), 1) if total and kind != "abstract_only" else None
    return {
        "kind": kind, "deliveries": len(deliveries), "body_chars": body, "total_chars": total,
        "pct": pct, "sections_sent": sent_sections, "sections_omitted": omitted,
        "server_truncated": any(d.get("server_truncated") for d in deliveries),
        "client_risk": sorted({f for d in deliveries for f in d.get("client_risk") or []}),
    }


def build_report(owner: str, ledger_ids: list[str] | None = None, since: str | None = None) -> dict:
    """Every paper in the caller's ledgers, with derived status. Owner-checked."""
    s = store()
    since_iso = parse_since(since) if since else None
    ids = s.owned_ledgers(owner, ledger_ids, since_iso)
    papers = s.papers(ids)
    events = s.events(ids)
    notes = s.annotations(ids)
    by_paper: dict[tuple[str, str], list] = {}
    for e in events:
        by_paper.setdefault((e["ledger_id"], e["paper_id"]), []).append(e)
    rows = [_paper_state(p, by_paper.get((p["ledger_id"], p["paper_id"]), []),
                         notes.get((p["ledger_id"], p["paper_id"]))) for p in papers]
    calls = s.calls(ids)
    queries = sorted({json.loads(c["args"] or "{}").get("query") for c in calls
                      if json.loads(c["args"] or "{}").get("query")})
    counts = {k: 0 for k in STATUSES}
    for r in rows:
        counts[r["status"]] += 1
    return {
        "schemaVersion": SCHEMA_VERSION,
        "ledger_ids": ids,
        "generated_at": _now(),
        "counts": counts,
        "papers_total": len(rows),
        "queries": queries,
        "calls": len(calls),
        "calls_flagged": sum(1 for c in calls if json.loads(c["size_flags"] or "[]")),
        "saved_to_zotero": sum(1 for r in rows if r["zotero"]["saved_by_academic"]),
        "full_text_sent": sum(1 for r in rows if r["sent"]["kind"] in ("full_text", "sections", "range", "preview")),
        "rows": rows,
    }


def untitled_dois(owner: str, ledger_ids: list[str], limit: int = 30) -> list[tuple[str, str]]:
    """(ledger_id, doi) for papers known only by DOI, e.g. a fetch that failed."""
    s = store()
    ids = s.owned_ledgers(owner, ledger_ids, None)
    return [(p["ledger_id"], p["doi"]) for p in s.papers(ids) if p["doi"] and not p["title"]][:limit]


def fill_metadata(ledger_id: str, doi: str, meta: dict) -> None:
    key = "doi:" + normalize_doi(doi)
    rows = store()._query("SELECT key FROM papers WHERE ledger_id = ? AND doi = ? LIMIT 1",
                          (ledger_id, normalize_doi(doi)))
    store().upsert_paper(ledger_id, rows[0]["key"] if rows else key, {**meta, "doi": doi})


def paper_detail(owner: str, ledger_ids: list[str], paper_id: str) -> dict | None:
    if not PAPER_ID_RE.match(paper_id or ""):
        return None
    s = store()
    ids = s.owned_ledgers(owner, ledger_ids, None)
    for p in s.papers(ids):
        if p["paper_id"] != paper_id:
            continue
        evs = [e for e in s.events([p["ledger_id"]], paper_id)]
        state = _paper_state(p, evs, s.annotations([p["ledger_id"]]).get((p["ledger_id"], paper_id)))
        timeline = []
        for e in evs:
            timeline.append({"kind": e["kind"], "at": e["at"], "tool": e["call_tool"],
                             "data": json.loads(e["data"])})
        return {"schemaVersion": SCHEMA_VERSION, "paper": state, "events": timeline}
    return None


def parse_since(since: str) -> str:
    """'2h', '30m', '1d' or an ISO time → ISO UTC string."""
    m = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", since or "")
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]
        return (datetime.now(UTC) - delta).isoformat(timespec="milliseconds")
    try:
        dt = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("since must be like '2h', '30m', '1d' or an ISO 8601 time") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="milliseconds")


def summary_text(report: dict, title: str | None = None) -> str:
    """The 3–6 line text the model sees for show_research_report."""
    c = report["counts"]
    n = report["papers_total"]
    lid = ", ".join(report["ledger_ids"]) or "none"
    if not n:
        return (f"No papers recorded yet for ledger {lid}. Pass the ledger_id from earlier Academic "
                "results, or since='2h' to include recent unlinked work.")
    queries = len(report["queries"])
    full = c["in_zotero"] + c["cached"] + c["fetched_now"]
    lines = [
        (f"{title}: " if title else "")
        + f"{n} papers via {queries} quer{'y' if queries == 1 else 'ies'} across {report['calls']} calls.",
        f"Full text obtained for {full} ({c['in_zotero']} from Zotero, {c['cached']} cached, "
        f"{c['fetched_now']} fetched now); {c['abstract_only']} abstract only; {c['failed']} failed; "
        f"{c['found']} listed but not read" + (f"; {c['pending']} still fetching" if c["pending"] else "") + ".",
    ]
    if report["saved_to_zotero"]:
        lines.append(f"{report['saved_to_zotero']} newly saved to Zotero by Academic.")
    if report["calls_flagged"]:
        lines.append(f"{report['calls_flagged']} result(s) were large enough that a client may have saved "
                     "or cut them before the model read them.")
    failed = [r for r in report["rows"] if r["status"] == "failed"][:5]
    if failed:
        lines.append("Failed: " + "; ".join(
            f"{(r['doi'] or r['title'])[:60]} ({r['last_reason']})" for r in failed)
            + ("…" if c["failed"] > 5 else ""))
    lines.append(f"ledger: {lid}")
    return "\n".join(lines)
