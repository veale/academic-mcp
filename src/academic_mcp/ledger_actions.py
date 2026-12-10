"""Actions the research-report view performs: Zotero rechecks, citations, exports.

Every entry point takes the caller (owner) and the ledger ids the view was
opened with, and acts only on papers in those ledgers.

Where citations come from (the server runs apart from Zotero desktop, so
Better BibTeX's local JSON-RPC is out of reach):
  * BibLaTeX for an item in Zotero: Zotero's own BibLaTeX export from the Web
    API, with the Better BibTeX citation key substituted when one is pinned on
    the item. Otherwise an approximate entry built from Crossref/ledger data.
  * OSCOLA: citeproc-py in citation (note) mode with a CSL file (OSCOLA_CSL_PATH,
    default the bundled repository OSCOLA style), from the item's CSL-JSON in
    Zotero, or Crossref/ledger metadata when it is not in Zotero.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from . import ledger

logger = logging.getLogger(__name__)

MAX_IDS = 200
# Part of every cached citation's key: bump when rendering changes.
RENDER_VERSION = 2
ZOTERO_KEY_RE = re.compile(r"^[A-Z0-9]{8}$")
_BUNDLED_CSL = Path(__file__).parent / "csl" / "oscola.csl"


class ActionError(ValueError):
    """A request the view should show as an error (bad ids, nothing to do)."""


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

def _validate_ids(paper_ids: list[str]) -> list[str]:
    ids = [p for p in dict.fromkeys(paper_ids or []) if isinstance(p, str)]
    if not ids:
        raise ActionError("No papers selected.")
    if len(ids) > MAX_IDS:
        raise ActionError(f"At most {MAX_IDS} papers at a time.")
    bad = [p for p in ids if not ledger.PAPER_ID_RE.match(p)]
    if bad:
        raise ActionError(f"Invalid paper id: {bad[0][:40]}")
    return ids


def rows_for(owner: str, ledger_ids: list[str], paper_ids: list[str]) -> list[dict]:
    """The report rows for *paper_ids*, all of which must be in the caller's ledgers."""
    ids = _validate_ids(paper_ids)
    report = ledger.build_report(owner, ledger_ids)
    by_id = {r["paper_id"]: r for r in report["rows"]}
    missing = [p for p in ids if p not in by_id]
    if missing:
        raise ActionError(f"{len(missing)} paper id(s) are not in this report.")
    return [by_id[p] for p in ids]


# ---------------------------------------------------------------------------
# Zotero
# ---------------------------------------------------------------------------

_sync_lock = asyncio.Lock()
_last_sync = 0.0


async def _sync_mirror() -> str | None:
    """Pull recent Zotero changes into the server's copy, at most every 20 s."""
    global _last_sync
    from . import zotero_api_mirror
    if not zotero_api_mirror.enabled():
        return None
    async with _sync_lock:
        if time.monotonic() - _last_sync < 20:
            return None
        try:
            await asyncio.wait_for(zotero_api_mirror.sync(fulltext=True), timeout=40)
            _last_sync = time.monotonic()
            return None
        except Exception as exc:  # a stale copy is still worth checking
            logger.warning("Zotero mirror sync before recheck failed: %s", exc)
            return "Zotero sync did not finish; results may be a few minutes old."


async def _holding_by_key(key: str) -> dict | None:
    from . import zotero_sqlite
    try:
        return await zotero_sqlite.holding_by_key(key)
    except Exception as exc:
        logger.debug("Zotero holding lookup failed for %s: %s", key, exc)
        return None


async def _holding(doi: str) -> dict | None:
    from . import zotero_sqlite
    try:
        return await zotero_sqlite.holding_by_doi(doi)
    except Exception as exc:
        logger.debug("Zotero holding lookup failed for %s: %s", doi, exc)
        return None


def zotero_uri(item_key: str | None, library: str | None) -> str | None:
    """zotero://select URI for an item (opens Zotero desktop when pasted in a browser)."""
    if not item_key or not ZOTERO_KEY_RE.match(item_key):
        return None
    m = re.fullmatch(r"groups/(\d+)", library or "")
    if m:
        return f"zotero://select/groups/{m.group(1)}/items/{item_key}"
    return f"zotero://select/library/items/{item_key}"


async def zotero_recheck(owner: str, ledger_ids: list[str], paper_ids: list[str]) -> dict:
    rows = rows_for(owner, ledger_ids, paper_ids)
    note = await _sync_mirror()
    results = []
    sem = asyncio.Semaphore(8)

    async def one(row):
        key = row["zotero"].get("item_key")
        if not row["doi"] and not (key and ZOTERO_KEY_RE.match(key)):
            return {"paper_id": row["paper_id"], "checked": False, "reason": "no DOI or Zotero key to look up"}
        async with sem:
            h = await _holding(row["doi"]) if row["doi"] else await _holding_by_key(key)
        library = None
        if h:
            library = f"groups/{h['group_id']}" if h.get("library_type") == "group" and h.get("group_id") else "user"
        state = {
            "paper_id": row["paper_id"], "checked": True, "present": bool(h),
            "item_key": h["item_key"] if h else None, "library": library,
            "attachment": bool(h and h.get("attachment_key")),
            "attachment_key": h.get("attachment_key") if h else None,
            "zotero_uri": zotero_uri(h["item_key"] if h else None, library),
            "was_present": row["zotero"]["present"], "had_attachment": row["zotero"]["attachment"],
        }
        await asyncio.to_thread(
            ledger.store().add_event, row["ledger_id"], row["paper_id"], None, "zotero_recheck",
            {k: state[k] for k in ("present", "item_key", "library", "attachment", "attachment_key")})
        return state

    results = await asyncio.gather(*(one(r) for r in rows))
    return {
        "schemaVersion": ledger.SCHEMA_VERSION,
        "results": list(results),
        "now_with_attachment": sum(1 for r in results if r.get("attachment")),
        "note": note,
    }


async def _web_api(prefix: str, path: str, params: dict) -> Any:
    from .zotero import zot_config
    import httpx
    if not zot_config.web_api_available:
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"https://api.zotero.org{prefix}{path}", params=params,
                                 headers={"Zotero-API-Key": zot_config.api_key, "Zotero-API-Version": "3"})
        if r.status_code != 200:
            return None
        return r
    except httpx.HTTPError:
        return None


def _prefix_for(library: str | None) -> str:
    from .zotero import zot_config
    m = re.fullmatch(r"groups/(\d+)", library or "")
    return f"/groups/{m.group(1)}" if m else f"/users/{zot_config.user_id}"


async def _zotero_item_for(row: dict) -> dict | None:
    """{item_key, library, citation_key, version} for a row's paper in Zotero, if any."""
    h = await _holding(row["doi"]) if row["doi"] else None
    if h:
        library = f"groups/{h['group_id']}" if h.get("library_type") == "group" and h.get("group_id") else "user"
        return {"item_key": h["item_key"], "library": library, "citation_key": h.get("citation_key") or "",
                "version": h.get("date_modified") or ""}
    key = row["zotero"].get("item_key")
    if key and ZOTERO_KEY_RE.match(key):
        return {"item_key": key, "library": row["zotero"].get("library"), "citation_key": "", "version": ""}
    return None


# ---------------------------------------------------------------------------
# Citation cache
# ---------------------------------------------------------------------------

def _cache_get(key: str) -> dict | None:
    rows = ledger.store()._query("SELECT data FROM citation_cache WHERE key = ?", (key,))
    return json.loads(rows[0]["data"]) if rows else None


def _cache_put(key: str, value: dict) -> None:
    ledger.store()._exec("INSERT OR REPLACE INTO citation_cache (key, data, at) VALUES (?, ?, ?)",
                         (key, json.dumps(value, ensure_ascii=False), ledger._now()))


# ---------------------------------------------------------------------------
# CSL-JSON
# ---------------------------------------------------------------------------

_CROSSREF_TYPES = {
    "journal-article": "article-journal", "book-chapter": "chapter", "book": "book",
    "edited-book": "book", "monograph": "book", "proceedings-article": "paper-conference",
    "report": "report", "dissertation": "thesis", "posted-content": "article",
    "reference-entry": "entry", "dataset": "dataset",
}


def _clean(text: Any) -> Any:
    """Crossref strings carry HTML entities and JATS/HTML tags: plain text only."""
    if not isinstance(text, str):
        return text
    import html
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", text))).strip()


def crossref_to_csl(work: dict, doi: str) -> dict:
    def first(v):
        return _clean((v[0] if isinstance(v, list) and v else v) or None)

    csl: dict[str, Any] = {"id": doi, "type": _CROSSREF_TYPES.get(work.get("type", ""), "article-journal"),
                           "title": first(work.get("title")) or "", "DOI": doi}
    for src, dst in (("author", "author"), ("editor", "editor")):
        names = []
        for a in work.get(src) or []:
            if a.get("family"):
                names.append({"family": _clean(a["family"]), "given": _clean(a.get("given", ""))})
            elif a.get("name"):
                names.append({"literal": _clean(a["name"])})
        if names:
            csl[dst] = names
    if first(work.get("container-title")):
        csl["container-title"] = first(work["container-title"])
    for k in ("volume", "issue", "page", "publisher", "publisher-place", "URL"):
        if work.get(k):
            csl[k] = _clean(work[k])
    issued = work.get("published-print") or work.get("published") or work.get("issued")
    if issued and issued.get("date-parts") and issued["date-parts"][0] and issued["date-parts"][0][0]:
        csl["issued"] = {"date-parts": [issued["date-parts"][0]]}
    return csl


def row_to_csl(row: dict) -> dict:
    """CSL-JSON from what the ledger knows (no network)."""
    from .core.export import _csl_author
    csl: dict[str, Any] = {"id": row["paper_id"], "type": "article-journal", "title": row["title"] or ""}
    if row.get("authors"):
        csl["author"] = [_csl_author(a) for a in row["authors"]]
    year = str(row.get("year") or "")[:4]
    if year.isdigit():
        csl["issued"] = {"date-parts": [[int(year)]]}
    if row.get("venue"):
        csl["container-title"] = row["venue"]
    else:
        csl["type"] = "article"
    if row.get("doi"):
        csl["DOI"] = row["doi"]
    if row.get("url"):
        csl["URL"] = row["url"]
    return csl


async def csl_for(row: dict, zitem: dict | None) -> tuple[dict, str]:
    """(CSL-JSON, source) for a row: Zotero's own data first, then Crossref, then the ledger."""
    if zitem:
        r = await _web_api(_prefix_for(zitem["library"]), f"/items/{zitem['item_key']}", {"format": "csljson"})
        if r is not None:
            try:
                data = r.json()
                items = data.get("items") if isinstance(data, dict) else data
                if isinstance(items, list) and items:
                    return items[0], "zotero"
                if isinstance(data, dict) and data.get("type"):
                    return data, "zotero"
            except ValueError:
                pass
    if row.get("doi"):
        from . import apis
        try:
            work = await apis.crossref_work(row["doi"])
        except Exception:
            work = None
        if work:
            return crossref_to_csl(work, row["doi"]), "crossref"
    return row_to_csl(row), "ledger"


# ---------------------------------------------------------------------------
# OSCOLA (citation / note form)
# ---------------------------------------------------------------------------

_style_cache: dict[tuple[str, float], Any] = {}


def csl_path() -> Path:
    configured = os.getenv("OSCOLA_CSL_PATH", "").strip()
    return Path(configured).expanduser() if configured else _BUNDLED_CSL


def _load_style(path: Path):
    """Parse the CSL file, adjusted for citeproc-py.

    citeproc-py ignores ``initialize="false"`` on <name>, so a style-level
    ``initialize-with`` would turn "Michael Veale" into "M Veale" in notes.
    Only citations are rendered here, so the attribute moves to
    <bibliography>, where the style wants initials.
    """
    from lxml import etree
    from citeproc import CitationStylesStyle
    key = (str(path), path.stat().st_mtime)
    if key in _style_cache:
        return _style_cache[key]
    tree = etree.parse(str(path))
    root = tree.getroot()
    ns = root.nsmap.get(None) or "http://purl.org/net/xbiblio/csl"
    value = root.attrib.pop("initialize-with", None)
    bib = root.find(f"{{{ns}}}bibliography")
    if value is not None and bib is not None and "initialize-with" not in bib.attrib:
        bib.set("initialize-with", value)
    from io import BytesIO
    style = CitationStylesStyle(BytesIO(etree.tostring(tree)), locale="en-GB", validate=False)
    _style_cache.clear()
    _style_cache[key] = style
    return style


def style_fingerprint() -> str:
    p = csl_path()
    try:
        return hashlib.sha1(p.read_bytes()).hexdigest()[:12]
    except OSError:
        return "missing"


def render_note(csl: dict) -> tuple[str, str]:
    """(plain, html) first-citation note for one CSL-JSON item."""
    from citeproc import Citation, CitationItem, CitationStylesBibliography, formatter
    from citeproc.source.json import CiteProcJSON
    item = dict(csl)
    item["id"] = "item"
    item.pop("abstract", None)
    style = _load_style(csl_path())
    out = []
    for fmt in (formatter.plain, formatter.html):
        bib = CitationStylesBibliography(style, CiteProcJSON([item]), fmt)
        citation = Citation([CitationItem("item")])
        bib.register(citation)
        out.append(str(bib.cite(citation, lambda _missing: None)))
    # The plain formatter emits no markup; OSCOLA's <https://…> links are text.
    return out[0].strip(), out[1].strip()


async def cite_oscola_note(owner: str, ledger_ids: list[str], paper_ids: list[str]) -> dict:
    rows = rows_for(owner, ledger_ids, paper_ids)
    if not csl_path().exists():
        raise ActionError(f"OSCOLA style file not found: {csl_path()}")
    fp = style_fingerprint()
    sem = asyncio.Semaphore(6)

    async def one(row):
        async with sem:
            zitem = await _zotero_item_for(row)
            ckey = f"oscola:v{RENDER_VERSION}:" + fp + ":" + (f"z:{zitem['item_key']}:{zitem['version']}" if zitem and zitem["version"]
                                          else f"p:{row['doi'] or row['paper_id']}")
            cached = await asyncio.to_thread(_cache_get, ckey) if (not zitem or zitem["version"]) else None
            if cached:
                return {"paper_id": row["paper_id"], **cached}
            csl, source = await csl_for(row, zitem)
            try:
                plain, rich = await asyncio.to_thread(render_note, csl)
            except Exception as exc:
                logger.warning("OSCOLA rendering failed for %s: %s", row["paper_id"], exc)
                return {"paper_id": row["paper_id"], "text": "", "html": "", "source": source,
                        "error": "could not format this item"}
            value = {"text": plain, "html": rich, "source": source}
            if source != "ledger":
                await asyncio.to_thread(_cache_put, ckey, value)
            return {"paper_id": row["paper_id"], **value}

    entries = list(await asyncio.gather(*(one(r) for r in rows)))
    return {
        "schemaVersion": ledger.SCHEMA_VERSION,
        "style": csl_path().name,
        "entries": entries,
        "text": "\n\n".join(e["text"] for e in entries if e.get("text")),
        "html": "<br><br>".join(e["html"] for e in entries if e.get("html")),
    }


# ---------------------------------------------------------------------------
# BibLaTeX
# ---------------------------------------------------------------------------

_BIBLATEX_TYPES = {
    "article-journal": "article", "article-magazine": "article", "article-newspaper": "article",
    "book": "book", "chapter": "incollection", "paper-conference": "inproceedings",
    "report": "report", "thesis": "thesis", "legislation": "legislation", "legal_case": "jurisdiction",
    "webpage": "online", "post-weblog": "online", "dataset": "dataset",
}


def _bib_escape(value: str) -> str:
    return re.sub(r"([&%$#_{}])", r"\\\1", str(value))


def _bib_key(csl: dict, taken: set[str]) -> str:
    names = csl.get("author") or csl.get("editor") or [{}]
    surname = names[0].get("family") or names[0].get("literal") or "anon"
    surname = re.sub(r"[^A-Za-z]", "", surname.split()[-1] if surname.split() else surname).lower() or "anon"
    year = str(((csl.get("issued") or {}).get("date-parts") or [[""]])[0][0] or "nd")
    word = next((w.lower() for w in re.findall(r"[A-Za-z]{4,}", csl.get("title") or "")
                 if w.lower() not in {"with", "from", "that", "this", "into", "their", "about"}), "")
    base = key = f"{surname}{word.capitalize()}{year}"
    n = 0
    while key in taken:
        n += 1
        key = base + "abcdefghijklmnopqrstuvwxyz"[(n - 1) % 26]
    taken.add(key)
    return key


def _bib_names(names: list[dict]) -> str:
    out = []
    for n in names:
        if n.get("literal"):
            out.append("{" + _bib_escape(n["literal"]) + "}")
        else:
            out.append(_bib_escape(f"{n.get('family', '')}, {n.get('given', '')}".strip(", ")))
    return " and ".join(out)


def csl_to_biblatex(csl: dict, key: str) -> str:
    etype = _BIBLATEX_TYPES.get(csl.get("type", ""), "article" if csl.get("container-title") else "misc")
    fields: list[tuple[str, str]] = []
    if csl.get("author"):
        fields.append(("author", _bib_names(csl["author"])))
    if csl.get("editor"):
        fields.append(("editor", _bib_names(csl["editor"])))
    fields.append(("title", "{" + _bib_escape(csl.get("title") or "") + "}"))
    container = csl.get("container-title")
    if container:
        fields.append(({"article": "journaltitle", "incollection": "booktitle",
                        "inproceedings": "booktitle"}.get(etype, "journaltitle"), _bib_escape(container)))
    parts = ((csl.get("issued") or {}).get("date-parts") or [[]])[0]
    if parts and parts[0]:
        fields.append(("date", "-".join(f"{int(p):02d}" if i else str(p) for i, p in enumerate(parts) if p)))
    for src, dst in (("volume", "volume"), ("issue", "number"), ("page", "pages"),
                     ("publisher", "publisher"), ("publisher-place", "location"), ("DOI", "doi")):
        if csl.get(src):
            value = str(csl[src])
            fields.append((dst, value.replace("-", "--") if dst == "pages" else _bib_escape(value)))
    if csl.get("URL") and not csl.get("DOI"):
        fields.append(("url", csl["URL"]))
    body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields)
    return f"@{etype}{{{key},\n{body}\n}}"


async def cite_biblatex(owner: str, ledger_ids: list[str], paper_ids: list[str]) -> dict:
    rows = rows_for(owner, ledger_ids, paper_ids)
    taken: set[str] = set()
    sem = asyncio.Semaphore(6)

    async def one(row):
        async with sem:
            zitem = await _zotero_item_for(row)
            if zitem:
                r = await _web_api(_prefix_for(zitem["library"]), f"/items/{zitem['item_key']}",
                                   {"format": "biblatex"})
                text = r.text.strip() if r is not None else ""
                if text.startswith("@"):
                    if zitem["citation_key"]:
                        text = re.sub(r"^(@\w+\{)[^,\n]+,", lambda m: m.group(1) + zitem["citation_key"] + ",",
                                      text, count=1)
                        label = "Zotero BibLaTeX export, Better BibTeX citation key"
                    else:
                        label = "Zotero BibLaTeX export (no pinned Better BibTeX key; key may differ)"
                    return {"paper_id": row["paper_id"], "text": text, "source": "zotero", "label": label}
            csl, source = await csl_for(row, None)
            return {"paper_id": row["paper_id"], "text": csl_to_biblatex(csl, _bib_key(csl, taken)),
                    "source": source, "label": "approximate BibLaTeX (not Better BibTeX)"}

    entries = list(await asyncio.gather(*(one(r) for r in rows)))
    approx = sum(1 for e in entries if e["source"] != "zotero")
    header = (f"% {approx} of {len(entries)} entries are approximate BibLaTeX (not from Zotero/Better BibTeX)\n\n"
              if approx else "")
    return {
        "schemaVersion": ledger.SCHEMA_VERSION,
        "entries": entries,
        "approximate": approx,
        "text": header + "\n\n".join(e["text"] for e in entries),
    }


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

_RIS_TYPES = {"article-journal": "JOUR", "book": "BOOK", "chapter": "CHAP", "paper-conference": "CPAPER",
              "report": "RPRT", "thesis": "THES", "article": "GEN"}


def csl_to_ris(csl: dict) -> str:
    lines = [f"TY  - {_RIS_TYPES.get(csl.get('type', ''), 'JOUR')}"]
    if csl.get("title"):
        lines.append(f"TI  - {csl['title']}")
    for n in csl.get("author") or []:
        lines.append("AU  - " + (n.get("literal") or f"{n.get('family', '')}, {n.get('given', '')}".strip(", ")))
    parts = ((csl.get("issued") or {}).get("date-parts") or [[]])[0]
    if parts and parts[0]:
        lines.append(f"PY  - {parts[0]}")
    if csl.get("container-title"):
        lines.append(f"T2  - {csl['container-title']}")
    for src, tag in (("volume", "VL"), ("issue", "IS"), ("publisher", "PB"), ("DOI", "DO"), ("URL", "UR")):
        if csl.get(src):
            lines.append(f"{tag}  - {csl[src]}")
    if csl.get("page"):
        sp, _, ep = str(csl["page"]).partition("-")
        lines.append(f"SP  - {sp}")
        if ep:
            lines.append(f"EP  - {ep}")
    lines.append("ER  - ")
    return "\n".join(lines)


async def export_papers(owner: str, ledger_ids: list[str], paper_ids: list[str], fmt: str) -> dict:
    rows = rows_for(owner, ledger_ids, paper_ids)
    if fmt == "dois":
        dois = [r["doi"] for r in rows if r["doi"]]
        return {"schemaVersion": ledger.SCHEMA_VERSION, "format": "dois", "filename": "dois.txt",
                "mimeType": "text/plain", "text": "\n".join(dois), "count": len(dois),
                "without_doi": [r["paper_id"] for r in rows if not r["doi"]]}
    if fmt == "bib":
        bib = await cite_biblatex(owner, ledger_ids, paper_ids)
        return {"schemaVersion": ledger.SCHEMA_VERSION, "format": "bib", "filename": "academic-papers.bib",
                "mimeType": "application/x-bibtex", "text": bib["text"], "count": len(rows),
                "approximate": bib["approximate"]}
    if fmt == "ris":
        sem = asyncio.Semaphore(6)

        async def one(row):
            async with sem:
                csl, _ = await csl_for(row, None)
                return csl_to_ris(csl)

        records = await asyncio.gather(*(one(r) for r in rows))
        return {"schemaVersion": ledger.SCHEMA_VERSION, "format": "ris", "filename": "academic-papers.ris",
                "mimeType": "application/x-research-info-systems", "text": "\n\n".join(records) + "\n",
                "count": len(rows)}
    raise ActionError("format must be dois, ris or bib")
