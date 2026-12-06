"""ProQuest over the institutional proxy: theses, Policy File and full text by DOI.

ProQuest's Federated Search ("XML") Gateway signs the institution in by IP,
so requests sent through ``GOST_PROXY_URL`` need no credentials (ProQuest
Federated Search Gateway User Guide, December 2024). Its MQL interface takes
ProQuest's own query language and returns MARCXML records:

* ``NOFT(...)`` searches everywhere except the full text (citation, abstract,
  indexing), which keeps keyword queries from matching a passing mention on
  page 200 of a dissertation;
* ``DOI("...")`` finds one record by DOI (the quotes are required: an
  unquoted slash is a parse error);
* ``AN(<id>)`` finds one record by ProQuest document id.

Three uses, measured December 2026 through the proxy:

* **Theses**: ProQuest Dissertations & Theses Global (``pqdtglobal1``). A
  20-record search takes ~1 s. Records give title, author, year, abstract,
  subjects and ISBN; university, degree, department, advisor and page count
  are only on the document's abstract page, read when a thesis is fetched or
  saved.
* **Policy File Index** (``policyfile``): think-tank, IGO and government
  reports, with a link to the full text on the publisher's site.
* **Full text by DOI**: ProQuest's aggregated journals often hold a
  publisher PDF (or HTML full text) of a paywalled article.

Full text sits behind ``www.proquest.com/docview/<id>/fulltextPDF``: that
page carries a signed ``media.proquest.com`` URL, valid for about an hour
and bound to the IP and User-Agent that asked, which serves the PDF. A
docview URL without a session first answers with an "intermediate redirect"
page whose script joins two strings into the real URL; that hop is followed
here. Both requests go through the same proxy with the same User-Agent.

Use is limited to what a reader would do by hand: one search when a search
asks for it, one document when one is read. ProQuest's licence forbids
systematic downloading, so nothing here crawls or batches, and requests to
the website are spaced out.
"""

from __future__ import annotations

import asyncio
import html as _html
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import config

logger = logging.getLogger(__name__)

GATEWAY = "https://fedsearch.proquest.com/search/mql"
SITE = "https://www.proquest.com"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
THESES_DB = "pqdtglobal1"
POLICY_DB = "policyfile"
_MAX_RECORDS = 25
_MARC = "{http://www.loc.gov/MARC21/slim}"
_HOST = re.compile(r"(^|\.)proquest\.com$", re.IGNORECASE)
_DOCVIEW = re.compile(r"/docview/(\d{6,})", re.IGNORECASE)

# Requests to the website (not the gateway), one at a time and spaced out.
_SITE_GAP = 1.0
_site_lock: asyncio.Lock | None = None
_site_last = 0.0


class ProQuestError(RuntimeError):
    pass


def available() -> bool:
    return bool(config.gost_proxy_url) and config.proquest_enabled


def is_proquest_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return bool(_HOST.search(parsed.hostname or "")) and bool(_DOCVIEW.search(parsed.path or ""))


def doc_id_from_url(url: str | None) -> str:
    m = _DOCVIEW.search(urlparse(url or "").path or "")
    return m.group(1) if m else ""


def canonical_url(doc_id: str) -> str:
    return f"{SITE}/docview/{doc_id}"


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

@dataclass
class ProQuestRecord:
    doc_id: str
    title: str
    authors: list[str] = field(default_factory=list)   # "Last, First" as ProQuest gives them
    year: str = ""
    date: str = ""            # as printed, e.g. "May 21, 2018" or "2025"
    abstract: str = ""
    subjects: list[str] = field(default_factory=list)
    isbn: str = ""
    doi: str = ""
    publisher: str = ""       # 260$b: the issuing body for Policy File reports
    venue: str = ""           # 773$t: journal or series
    venue_detail: str = ""    # 773$g: "vol. 38, no. 2 (Winter 2021), p. 111"
    doc_type: str = ""        # 513: "Dissertation/Thesis", "Report", "Journal Article"
    database: str = ""        # 786$t: "ProQuest Dissertations & Theses Global"
    has_pdf: bool = False
    has_html: bool = False
    external_url: str = ""    # "Full text outside of ProQuest"

    @property
    def is_thesis(self) -> bool:
        return "dissertation" in self.doc_type.lower() or "thesis" in self.doc_type.lower()

    @property
    def page_url(self) -> str:
        return canonical_url(self.doc_id)

    @property
    def has_fulltext(self) -> bool:
        return self.has_pdf or self.has_html

    def display_authors(self) -> list[str]:
        """Authors as "First Last", the form the other sources use."""
        return [_first_last(a) for a in self.authors if a.strip()]

    def as_dict(self) -> dict:
        return asdict(self)


def _first_last(name: str) -> str:
    last, sep, first = name.partition(",")
    return f"{first.strip()} {last.strip()}".strip() if sep and first.strip() else name.strip()


def _clean(text: str | None) -> str:
    """Field text: entities decoded, inline markup (``<i>``) dropped, spaces collapsed."""
    text = _html.unescape(text or "")
    text = re.sub(r"<[^>]+>", "", text)
    return " ".join(text.split()).strip(" /:;,")


def _rejoin(text: str) -> str:
    """Restore the space ProQuest drops between paragraphs ("ecosystems.The study").

    Only after a lower-case letter, digit or closing bracket, so initials and
    abbreviations ("U.S.A.") are left alone.
    """
    return re.sub(r"(?<=[a-z0-9)\]][.?!])(?=[A-Z][a-z])", " ", text)


def _subfields(df: ET.Element) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for sf in df.findall(f"{_MARC}subfield"):
        out.setdefault(sf.get("code") or "", []).append(sf.text or "")
    return out


def _parse_record(rec: ET.Element) -> ProQuestRecord | None:
    doc_id = ""
    for cf in rec.findall(f"{_MARC}controlfield"):
        if cf.get("tag") == "001":
            doc_id = (cf.text or "").strip()
    fields: dict[str, list[dict[str, list[str]]]] = {}
    for df in rec.findall(f"{_MARC}datafield"):
        fields.setdefault(df.get("tag") or "", []).append(_subfields(df))

    def first(tag: str, code: str) -> str:
        for f in fields.get(tag, []):
            if f.get(code):
                return f[code][0]
        return ""

    title = _clean(first("245", "a"))
    if not doc_id or not title:
        return None
    authors = [_clean(first("100", "a"))] if first("100", "a") else []
    authors += [_clean(f["a"][0]) for f in fields.get("700", []) if f.get("a")]
    if not authors and first("110", "a"):
        authors = [_clean(first("110", "a"))]
    date = _clean(first("260", "c"))
    year = ""
    for f in fields.get("045", []):
        for b in f.get("b", []):
            m = re.match(r"d(\d{4})", b or "")
            if m:
                year = m.group(1)
                break
        if year:
            break
    if not year:
        m = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", date)
        year = m.group(1) if m else ""
    doi = ""
    for f in fields.get("024", []):
        if (f.get("2") or [""])[0].lower() == "doi" and f.get("a"):
            doi = f["a"][0].strip()
    rec_out = ProQuestRecord(
        doc_id=doc_id,
        title=title,
        authors=[a for a in authors if a],
        year=year,
        date=date,
        abstract=_rejoin(_clean(" ".join(f["a"][0] for f in fields.get("520", []) if f.get("a")))),
        subjects=[_clean(f["a"][0]) for f in fields.get("653", []) if f.get("a")],
        isbn=_clean(first("020", "a")),
        doi=doi,
        publisher=_clean(first("260", "b")),
        venue=_clean(first("773", "t")),
        venue_detail=_clean(first("773", "g")),
        doc_type=_clean(first("513", "a")),
        database=_clean(first("786", "t")),
    )
    for f in fields.get("856", []):
        kind = ((f.get("3") or [""])[0]).lower()
        url = (f.get("u") or [""])[0]
        if "outside of proquest" in kind:
            rec_out.external_url = url
        elif "pdf" in kind:
            rec_out.has_pdf = True
        elif kind.startswith("full text"):
            rec_out.has_html = True
    return rec_out


def parse_response(xml_text: str) -> tuple[int, list[ProQuestRecord]]:
    """(total hits, records) from an SRU searchRetrieve response."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ProQuestError(f"ProQuest returned malformed XML: {exc}") from exc
    if root.tag.endswith("diagnostics") or root.find(".//{http://www.loc.gov/zing/srw/diagnostic/}message") is not None:
        msg = root.find(".//{http://www.loc.gov/zing/srw/diagnostic/}message")
        text = (msg.text if msg is not None else "") or "unknown error"
        if "Authentication failed" in text:
            raise ProQuestError("ProQuest refused the request: this IP is not registered to the institution")
        raise ProQuestError(f"ProQuest: {text[:200]}")
    total_el = root.find("{http://www.loc.gov/zing/srw/}numberOfRecords")
    total = int(total_el.text) if total_el is not None and (total_el.text or "").isdigit() else 0
    records = [r for r in (_parse_record(el) for el in root.iter(f"{_MARC}record")) if r]
    return total, records


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

_AUTHOR = re.compile(r"\bauthor:(\"[^\"]+\"|\S+)", re.IGNORECASE)
_BOOL = {"AND", "OR", "NOT"}


def _terms(text: str) -> list[str]:
    """Words and "quoted phrases", with characters MQL would misread removed."""
    text = re.sub(r"[()\[\]{}<>=]", " ", text)
    if text.count('"') % 2:
        text = text.replace('"', " ")
    return [t for t in re.findall(r'"[^"]+"|\S+', text) if t.strip('"').strip()]


def build_query(
    query: str, start_year: int | None = None, end_year: int | None = None,
    any_term: bool = False,
) -> str:
    """An MQL query for *query* (keywords, "phrases", AND/OR/NOT, author:Name).

    Keywords search everything but the full text, all of them required unless
    *any_term* is set (a fallback for keyword lists too long to all match).
    """
    authors = [m.group(1).strip('"') for m in _AUTHOR.finditer(query)]
    rest = _AUTHOR.sub(" ", query)
    terms = _terms(rest)
    has_bool = any(t in _BOOL for t in terms)
    words = [t for t in terms if t not in _BOOL] if (any_term and not has_bool) else terms
    while words and words[0] in _BOOL:
        words = words[1:]
    while words and words[-1] in _BOOL:
        words = words[:-1]
    parts: list[str] = []
    if words:
        joiner = " OR " if (any_term and not has_bool) else " "
        parts.append(f"NOFT({joiner.join(words)})")
    for name in authors:
        name = re.sub(r"[()\"]", " ", name).strip()
        if name:
            parts.append(f"AU({name})")
    if start_year:
        parts.append(f"YR(>={int(start_year)})")
    if end_year:
        parts.append(f"YR(<={int(end_year)})")
    return " AND ".join(parts)


def _gateway_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(proxy=config.gost_proxy_url, timeout=45, headers={"User-Agent": _UA})


async def _gateway(mql: str, databases: str | None, limit: int, sort: str | None = None) -> tuple[int, list[ProQuestRecord]]:
    params = {
        "operation": "searchRetrieve", "version": "1.2", "query": mql,
        "maximumRecords": str(max(1, min(limit, _MAX_RECORDS))),
    }
    if databases:
        params["x-databases"] = databases
    if sort:
        params["x-sort"] = sort
    async with _gateway_client() as client:
        resp = await client.get(GATEWAY, params=params)
    resp.raise_for_status()
    return parse_response(resp.text)


async def search(
    query: str, databases: str = THESES_DB, limit: int = 10,
    start_year: int | None = None, end_year: int | None = None, sort: str | None = None,
) -> tuple[int, list[ProQuestRecord]]:
    """Search ProQuest databases (default: theses); returns (total, records).

    All terms are required first; a long keyword list that matches nothing is
    retried with any term allowed, ProQuest's relevance order putting records
    that match more of them first.
    """
    if not available():
        return 0, []
    mql = build_query(query, start_year, end_year)
    if not mql:
        return 0, []
    total, records = await _gateway(mql, databases, limit, sort)
    if not records and len(_terms(_AUTHOR.sub(" ", query))) >= 3:
        loose = build_query(query, start_year, end_year, any_term=True)
        if loose != mql:
            total, records = await _gateway(loose, databases, limit, sort)
    return total, records


async def search_theses(query: str, limit: int = 10, start_year: int | None = None,
                        end_year: int | None = None) -> list[ProQuestRecord]:
    _, records = await search(query, THESES_DB, limit, start_year, end_year)
    return [r for r in records if r.is_thesis]


async def search_policy(query: str, limit: int = 10, start_year: int | None = None,
                        end_year: int | None = None) -> tuple[int, list[ProQuestRecord]]:
    return await search(query, POLICY_DB, limit, start_year, end_year)


def _norm_doi(doi: str) -> str:
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", (doi or "").strip().lower())


async def lookup_doi(doi: str) -> ProQuestRecord | None:
    """The record with this DOI, preferring one that carries full text."""
    if not available() or not doi:
        return None
    want = _norm_doi(doi)
    safe = want.replace('"', "")
    _, records = await _gateway(f'DOI("{safe}")', None, 5)
    matches = [r for r in records if _norm_doi(r.doi) == want]
    matches.sort(key=lambda r: (r.has_pdf, r.has_html), reverse=True)
    return matches[0] if matches else None


async def lookup_id(doc_id: str) -> ProQuestRecord | None:
    if not available() or not doc_id.isdigit():
        return None
    _, records = await _gateway(f"AN({doc_id})", None, 1)
    return next((r for r in records if r.doc_id == doc_id), None)


# ---------------------------------------------------------------------------
# The website: details, PDFs and HTML full text
# ---------------------------------------------------------------------------

def _site_client() -> httpx.AsyncClient:
    # One client per document: the redirect hop sets the session cookies the
    # next request needs, and the signed media URL is bound to this UA.
    return httpx.AsyncClient(
        proxy=config.gost_proxy_url, timeout=90, follow_redirects=True,
        headers={"User-Agent": _UA, "Accept-Language": "en-GB,en;q=0.9"},
    )


_HOP = re.compile(r'"part1":"([^"]*)","part2":"([^"]*)"')


async def _site_get(client: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
    global _site_lock, _site_last
    if _site_lock is None:
        _site_lock = asyncio.Lock()
    async with _site_lock:
        wait = _SITE_GAP - (time.monotonic() - _site_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            resp = await client.get(url, **kw)
            for _ in range(3):
                if "intermediateredirect" not in str(resp.url).lower():
                    break
                m = _HOP.search(resp.text)
                if not m:
                    break
                resp = await client.get(m.group(1) + m.group(2), **kw)
        finally:
            _site_last = time.monotonic()
    resp.raise_for_status()
    if "intermediateredirect" in str(resp.url).lower():
        raise ProQuestError("ProQuest did not let the session through its redirect page")
    return resp


_DETAIL = re.compile(
    r'display_record_indexing_fieldname">(.*?)</div>\s*<div class="display_record_indexing_data">(.*?)</div>',
    re.S,
)


def parse_details(page: str) -> dict[str, str]:
    """The "Details" table of a docview abstract page, as {field name: text}."""
    out: dict[str, str] = {}
    for m in _DETAIL.finditer(page):
        # Some names carry a nested label on a second line ("Business
        # indexing term" / "Subject:"); the last line is the field.
        lines = [ln for ln in re.split(r"<br\s*/?>|\n", m.group(1)) if ln.strip()]
        name = " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", lines[-1] if lines else "")).split())
        name = name.rstrip(":").strip()
        value = " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split())
        if name and value and name not in out:
            out[name] = value
    return out


async def fetch_details(doc_id: str) -> dict[str, str]:
    """University, degree, advisor, pages and the rest, from the abstract page."""
    if not available():
        return {}
    async with _site_client() as client:
        resp = await _site_get(client, f"{SITE}/docview/{doc_id}/abstract")
    details = parse_details(resp.text)
    if not details:
        logger.warning("ProQuest: no details table on the abstract page of %s", doc_id)
    return details


_MEDIA = re.compile(r"https://media\.proquest\.com/media/hms/PFT/[^\"'#\s<>]+")


async def fetch_pdf(doc_id: str) -> Path | None:
    """Download a document's PDF; returns the cached path or None."""
    if not available():
        return None
    from .pdf_fetcher import _save_bytes_to_cache

    async with _site_client() as client:
        page = await _site_get(client, f"{SITE}/docview/{doc_id}/fulltextPDF")
        urls = [_html.unescape(u) for u in _MEDIA.findall(page.text)]
        if not urls:
            logger.info("ProQuest: no PDF link on the full-text page of %s", doc_id)
            return None
        resp = await _site_get(client, urls[0], headers={"Referer": f"{SITE}/"})
    if resp.content[:5] != b"%PDF-":
        logger.warning("ProQuest: no PDF for %s (got %s, %d bytes)",
                       doc_id, resp.headers.get("content-type"), len(resp.content))
        return None
    path = _save_bytes_to_cache(f"proquest:{doc_id}", resp.content)
    if path:
        logger.info("ProQuest: downloaded %s (%d bytes)", doc_id, len(resp.content))
    return path


_TEXT_BLOCK = re.compile(r'<text[^>]*htmlcontent="true"[^>]*>(.*?)</text>', re.S | re.IGNORECASE)


async def fetch_fulltext_html(doc_id: str) -> str:
    """The HTML full text of a document (no PDF), as an HTML fragment, or ""."""
    if not available():
        return ""
    async with _site_client() as client:
        page = await _site_get(client, f"{SITE}/docview/{doc_id}/fulltext")
    m = _TEXT_BLOCK.search(page.text)
    return normalize_fulltext_html(m.group(1)) if m else ""


# Publisher full text arrives with JATS XML mixed into the HTML (<sec>,
# <title>, <xref>, <ref>...). HTML extractors drop or truncate text at tags
# they do not know (a paragraph ends at its first <xref> citation), and a
# <title> in the body is moved to <head>. Block-level JATS becomes HTML;
# every other unknown tag is unwrapped, keeping its text.
_HTML_KEEP = frozenset({
    "a", "b", "blockquote", "br", "caption", "col", "colgroup", "div", "em", "h1", "h2", "h3",
    "h4", "h5", "h6", "i", "li", "ol", "p", "section", "span", "strong", "sub", "sup", "table",
    "tbody", "td", "tfoot", "th", "thead", "tr", "u", "ul",
})
_JATS_BLOCK = {"sec": "section", "title": "h3", "ref": "p", "fn": "p", "list": "ul",
               "list-item": "li", "disp-quote": "blockquote", "label": "span"}
_TAG = re.compile(r"<(/?)([a-zA-Z][\w:.-]*)([^>]*)>")


def normalize_fulltext_html(fragment: str) -> str:
    def swap(m: re.Match) -> str:
        close, name, rest = m.group(1), m.group(2).lower(), m.group(3)
        if name in _JATS_BLOCK:
            return f"<{close}{_JATS_BLOCK[name]}>"
        if name in _HTML_KEEP:
            return m.group(0)
        return ""
    fragment = re.sub(r"<(head|meta)[^>]*>.*?</\1>|<meta[^>]*>", "", fragment, flags=re.S | re.I)
    return _TAG.sub(swap, fragment)


# ---------------------------------------------------------------------------
# Zotero
# ---------------------------------------------------------------------------

def _split_people(value: str) -> list[str]:
    return [p.strip() for p in re.split(r"\s*;\s*", value or "") if p.strip()]


def _creator(name: str, kind: str) -> dict:
    last, sep, first = name.partition(",")
    if sep and first.strip():
        return {"creatorType": kind, "lastName": last.strip(), "firstName": first.strip()}
    return {"creatorType": kind, "name": name.strip()}


def _place(location: str) -> str:
    """ "United States -- California" → "California, United States"."""
    parts = [p.strip() for p in (location or "").split("--") if p.strip()]
    return ", ".join(reversed(parts))


def thesis_type(degree: str) -> str:
    """A thesis type for citation from ProQuest's degree field."""
    d = (degree or "").strip()
    low = re.sub(r"[.\s]", "", d.lower())
    if low in ("phd", "dphil"):
        return "PhD thesis"
    if low.startswith(("ma", "ms", "mphil", "mres", "llm", "mba", "mfa", "med")) and len(low) <= 6:
        return f"{d} thesis"
    if low in ("edd", "dba", "psyd", "jsd", "sjd", "dsc", "dmus", "dnp", "drph"):
        return f"{d} dissertation"
    if low.startswith("dr"):
        return "Doctoral thesis"
    return d


def zotero_item(record: ProQuestRecord, details: dict[str, str] | None = None) -> dict:
    """A Zotero item for a ProQuest record: a thesis, report or article."""
    d = details or {}
    extra: list[str] = []
    doc_url = record.page_url
    if record.is_thesis:
        creators = [_creator(a, "author") for a in record.authors[:5]]
        creators += [_creator(a, "contributor") for a in _split_people(d.get("Advisor", ""))]
        item = {
            "itemType": "thesis",
            "title": record.title[:500],
            "creators": creators,
            "abstractNote": record.abstract,
            "thesisType": thesis_type(d.get("Degree", "")),
            "university": d.get("University/institution", ""),
            "place": _place(d.get("University location", "")),
            "date": d.get("Degree date") or record.year,
            "numPages": d.get("Number of pages", ""),
            "language": d.get("Language", ""),
            "url": doc_url,
            "archive": record.database or "ProQuest Dissertations & Theses Global",
            "archiveLocation": d.get("Dissertation/thesis number", ""),
            "libraryCatalog": "ProQuest",
        }
        if d.get("Department"):
            extra.append(f"Department: {d['Department']}")
        if d.get("Advisor"):
            extra.append(f"Advisor: {d['Advisor']}")
        if d.get("Committee member"):
            extra.append(f"Committee: {d['Committee member']}")
        if record.isbn or d.get("ISBN"):
            extra.append(f"ISBN: {d.get('ISBN') or record.isbn}")
    elif "report" in record.doc_type.lower() or record.database == "Policy File Index":
        item = {
            "itemType": "report",
            "title": record.title[:500],
            "creators": [_creator(a, "author") for a in record.authors[:10]],
            "abstractNote": record.abstract,
            "institution": record.publisher,
            "date": record.date or record.year,
            "url": record.external_url or doc_url,
            "libraryCatalog": record.database or "ProQuest",
        }
    else:
        item = {
            "itemType": "journalArticle",
            "title": record.title[:500],
            "creators": [_creator(a, "author") for a in record.authors[:20]],
            "abstractNote": record.abstract,
            "publicationTitle": record.venue,
            "date": record.date or record.year,
            "DOI": record.doi,
            "url": doc_url,
            "libraryCatalog": record.database or "ProQuest",
        }
        m = re.search(r"vol\.\s*([\w-]+)", record.venue_detail)
        if m:
            item["volume"] = m.group(1)
        m = re.search(r"no\.\s*([\w-]+)", record.venue_detail)
        if m:
            item["issue"] = m.group(1)
        m = re.search(r"pp?\.\s*([\w-]+)", record.venue_detail)
        if m:
            item["pages"] = m.group(1)
    extra.append(f"ProQuest document ID: {record.doc_id}")
    item["extra"] = "\n".join(extra)
    return {k: v for k, v in item.items() if v not in ("", [], None)}
