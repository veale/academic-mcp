"""Overton API client — policy documents and the research they cite.

Overton (https://www.overton.io) indexes ~35M policy documents: government
publications, parliamentary papers, IGO reports (WHO, OECD, World Bank, UN
agencies), central banks and think tanks, in many languages. It text-mines
their reference lists, so it can answer two questions the scholarly indexes
cannot:

* which policy documents cite a given DOI, and on which page (policy uptake);
* which scholarly works a policy document relies on.

Two endpoints are used:

``documents.php``  policy documents — free-text ``query`` (quotes, AND/OR/NOT,
                   ``title:``), ``plain_dois_cited`` (documents citing a DOI),
                   ``policy_document_id`` (one document), and the filters
                   ``source_country``, ``source_type``, ``source``,
                   ``source_region``, ``language``, ``published_after`` and
                   ``published_before``.
``articles.php``   scholarly works cited by policy — ``query`` or ``dois`` (one
                   DOI), each with the policy documents citing it.

The API is limited to one call a second per key, and a key that keeps pushing
past that is blocked. Every call goes through one lock that spaces requests,
and answers are cached in memory, so repeated lookups (get_paper, then
get_citations, then search_policy for the same DOI) cost one call.

Overton does not return full text. Policy PDFs are read with fetch_document;
:func:`remember` keeps each document's metadata by URL so fetch_document can
title it properly and save it to Zotero as a report.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import config

logger = logging.getLogger(__name__)

OVERTON_BASE = "https://app.overton.io"

# The documented limit is one call a second; keep a margin.
_MIN_INTERVAL = 1.1
_CACHE_TTL = 6 * 3600
_CACHE_MAX = 512
_URL_MEMORY_MAX = 4000

_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None
_last_call = 0.0
_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_by_url: OrderedDict[str, "PolicyDocument"] = OrderedDict()


class OvertonError(Exception):
    """An Overton call failed in a way the caller should report."""


def available() -> bool:
    return bool(config.overton_api_key)


def redact(text: str) -> str:
    """Remove the API key from anything that might be shown or logged."""
    key = config.overton_api_key
    if key and text:
        text = text.replace(key, "***")
    return re.sub(r"(api_key=)[^&\s\"']+", r"\1***", text or "")


def normalize_doi(doi: str | None) -> str:
    d = (doi or "").strip()
    d = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", d, flags=re.IGNORECASE)
    return d.strip().lower()


def _get_lock() -> asyncio.Lock:
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


def _cache_get(key: str) -> dict | None:
    hit = _cache.get(key)
    if hit is None:
        return None
    expires, payload = hit
    if expires < time.time():
        _cache.pop(key, None)
        return None
    _cache.move_to_end(key)
    return payload


def _cache_set(key: str, payload: dict) -> None:
    _cache[key] = (time.time() + _CACHE_TTL, payload)
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)


async def _send(
    method: str, endpoint: str, params: dict[str, str], client: Any = None,
    form: dict[str, str] | None = None,
) -> dict:
    """One rate-limited request; every Overton call goes through here."""
    global _last_call
    if not available():
        raise OvertonError("Overton is not configured (set OVERTON_API_KEY).")
    if client is None:
        from .http_client import get_client
        client = get_client()
    query = {**params, "format": "json", "api_key": config.overton_api_key}
    url = f"{OVERTON_BASE}/{endpoint}"

    for attempt in range(2):
        async with _get_lock():
            wait = _MIN_INTERVAL - (time.monotonic() - _last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                if method == "POST":
                    resp = await client.post(url, params=query, data=form or {}, timeout=30)
                else:
                    resp = await client.get(url, params=query, timeout=30)
            except httpx.HTTPError as exc:
                raise OvertonError(f"Overton request failed: {redact(str(exc)) or type(exc).__name__}")
            finally:
                _last_call = time.monotonic()
        if resp.status_code == 429 and attempt == 0:
            # Back off once; pushing on against the limit gets the key blocked.
            await asyncio.sleep(5)
            continue
        break

    if resp.status_code == 429:
        raise OvertonError("Overton rate limit reached; try again in a minute.")
    if resp.status_code in (401, 403):
        raise OvertonError("Overton rejected the API key (it may have been rotated).")
    if resp.status_code != 200:
        raise OvertonError(f"Overton returned HTTP {resp.status_code}.")
    try:
        data = resp.json()
    except ValueError:
        raise OvertonError("Overton returned a non-JSON response.")
    if not isinstance(data, dict):
        raise OvertonError("Overton returned an unexpected response.")
    if data.get("error"):
        raise OvertonError(f"Overton: {redact(str(data['error']))}")
    return data


async def _get(endpoint: str, params: dict[str, Any], client: Any = None) -> dict:
    """A cached GET against an Overton endpoint."""
    clean = {k: str(v) for k, v in params.items() if v not in (None, "")}
    cache_key = endpoint + "?" + "&".join(f"{k}={clean[k]}" for k in sorted(clean))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    data = await _send("GET", endpoint, clean, client=client)
    _cache_set(cache_key, data)
    return data


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

@dataclass
class Mention:
    """A passage of a policy document: a search match, or where it cites a DOI."""
    text: str
    page: str | None = None
    pdf_url: str | None = None
    doi: str | None = None              # set when the passage is a reference
    contexts: list[tuple[str, str | None]] = field(default_factory=list)  # (sentence, page)


@dataclass
class ScholarlyRef:
    doi: str
    title: str | None = None
    journal: str | None = None
    publisher: str | None = None


@dataclass
class PolicyDocument:
    policy_document_id: str
    title: str
    translated_title: str = ""
    source_id: str = ""
    source_title: str = ""
    country: str = ""
    state: str = ""
    source_type: str = ""
    subtype: str = ""
    published_on: str = ""
    authors: list[str] = field(default_factory=list)
    authors_are_organizations: bool = False
    document_url: str = ""
    pdf_url: str = ""
    overton_url: str = ""
    series: str = ""
    description: str = ""               # Overton's machine-generated summary
    languages: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    citation_count: int = 0             # times cited by other policy documents
    mentions: list[Mention] = field(default_factory=list)
    scholarly_refs: list[ScholarlyRef] = field(default_factory=list)
    policy_refs: list[dict] = field(default_factory=list)
    pdf_count: int = 1

    @property
    def year(self) -> str:
        return (self.published_on or "")[:4]

    @property
    def read_url(self) -> str:
        return self.pdf_url or self.document_url

    def zotero_fields(self) -> dict:
        """Metadata for a Zotero 'report' item."""
        return {
            "title": self.title,
            "institution": self.source_title,
            "date": self.published_on,
            "reportType": self.series if self.series and self.series != "Publication" else "",
            "place": ", ".join(p for p in (self.state, self.country) if p),
            "authors": self.authors,
            "authors_are_organizations": self.authors_are_organizations,
            "url": self.document_url or self.pdf_url,
            "language": ", ".join(self.languages),
            "extra": f"Overton: {self.policy_document_id}",
        }


@dataclass
class CitingDocument:
    """A policy document that cites a scholarly article (articles.php)."""
    policy_document_id: str
    title: str
    source_title: str = ""
    country: str = ""
    source_type: str = ""
    published_on: str = ""
    document_url: str = ""
    pdf_url: str = ""
    pages: list[int] = field(default_factory=list)


@dataclass
class PolicyArticle:
    doi: str
    title: str
    journal: str = ""
    published_on: str = ""
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    policy_citations: int = 0
    cited_by: list[CitingDocument] = field(default_factory=list)
    last_cited: str = ""

    @property
    def year(self) -> str:
        return (self.published_on or "")[:4]


@dataclass
class SearchPage:
    total: int = 0
    pages: int = 0
    page: int = 1
    description: str = ""
    documents: list[PolicyDocument] = field(default_factory=list)
    articles: list[PolicyArticle] = field(default_factory=list)


def _s(v: Any) -> str:
    return str(v).strip() if v not in (None, False) else ""


def _date(v: Any) -> str:
    """YYYY-MM-DD (or a prefix of it); anything else Overton sends becomes ''."""
    m = re.match(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", _s(v))
    return m.group(0) if m else ""


def _parse_document(r: dict) -> PolicyDocument:
    src = r.get("source") if isinstance(r.get("source"), dict) else {}
    mentions: list[Mention] = []
    for h in r.get("highlights") or []:
        if not isinstance(h, dict):
            continue
        contexts = [
            (_s(c.get("text")), _s(c.get("page")) or None)
            for c in (h.get("context") or []) if isinstance(c, dict) and _s(c.get("text"))
        ]
        mentions.append(Mention(
            text=re.sub(r"\s+", " ", _s(h.get("text"))),
            page=_s(h.get("page")) or None,
            pdf_url=_s(h.get("pdf_url")) or None,
            doi=_s(h.get("doi")) or None if h.get("type") == "references" else None,
            contexts=contexts,
        ))
    cites = r.get("cites") if isinstance(r.get("cites"), dict) else {}
    refs = [
        ScholarlyRef(doi=_s(c.get("doi")), title=_s(c.get("title")) or None,
                     journal=_s(c.get("journal")) or None, publisher=_s(c.get("publisher")) or None)
        for c in (cites.get("scholarly") or []) if isinstance(c, dict) and _s(c.get("doi"))
    ]
    pdf_url = _s(r.get("pdf_url"))
    if _s(r.get("dont_show_pdf")).lower() == "true":
        pdf_url = ""
    return PolicyDocument(
        policy_document_id=_s(r.get("policy_document_id")),
        title=_s(r.get("title")) or "Untitled",
        translated_title=_s(r.get("translated_title")),
        source_id=_s(src.get("source_id")),
        source_title=_s(src.get("title")),
        country=_s(src.get("country")),
        state=_s(src.get("state")),
        source_type=_s(src.get("type")),
        subtype=_s(src.get("subtype")),
        published_on=_date(r.get("published_on")),
        authors=[_s(a) for a in (r.get("authors") or []) if _s(a)],
        authors_are_organizations=bool(r.get("authors_are_organizations")),
        document_url=_s(r.get("document_url")),
        pdf_url=pdf_url,
        overton_url=_s(r.get("overton_url")).replace("http://", "https://", 1),
        series=_s(r.get("overton_policy_document_series")),
        description=_s(r.get("llm_document_description")),
        languages=[_s(x) for x in (r.get("languages") or []) if _s(x)],
        topics=[_s(x) for x in (r.get("topics") or []) if _s(x)],
        citation_count=int(r.get("citation_count") or 0),
        mentions=mentions,
        scholarly_refs=refs,
        policy_refs=[c for c in (cites.get("policy") or []) if isinstance(c, dict)],
        pdf_count=int(r.get("grouped_pdf_ids_in_result_count") or 1),
    )


def _parse_article(a: dict) -> PolicyArticle:
    cited_by: list[CitingDocument] = []
    for c in a.get("cited_by_documents") or []:
        if not isinstance(c, dict):
            continue
        pdf_url, pages = "", []
        for pdf in (c.get("cited_by_child_pdfs") or {}).values():
            if isinstance(pdf, dict):
                pdf_url = pdf_url or _s(pdf.get("pdf_url"))
                pages.extend(int(p) for p in (pdf.get("on_pages") or []) if str(p).isdigit())
        cited_by.append(CitingDocument(
            policy_document_id=_s(c.get("policy_document_id")),
            title=_s(c.get("document_title")) or "Untitled",
            source_title=_s(c.get("source_title")),
            country=_s(c.get("country")),
            source_type=_s(c.get("type")),
            published_on=_date(c.get("published_on")),
            document_url=_s(c.get("document_url")),
            pdf_url=pdf_url,
            pages=sorted(set(pages)),
        ))
    cited_by.sort(key=lambda d: d.published_on, reverse=True)
    return PolicyArticle(
        doi=_s(a.get("doi")),
        title=_s(a.get("title")) or "Untitled",
        journal=_s(a.get("journal") or a.get("container")),
        published_on=_date(a.get("published_on")),
        authors=[_s(x) for x in (a.get("authors") or []) if _s(x)],
        abstract=_s(a.get("abstract")),
        policy_citations=int(a.get("citations") or len(cited_by)),
        cited_by=cited_by,
        last_cited=_date(a.get("last_cited")),
    )


def _page_info(data: dict) -> SearchPage:
    q = data.get("query") if isinstance(data.get("query"), dict) else {}
    return SearchPage(
        total=int(q.get("total_results") or 0),
        pages=int(q.get("pages") or 0),
        page=int(q.get("current_page") or 1),
        description=_s(q.get("description")),
    )


# ---------------------------------------------------------------------------
# URL memory (for fetch_document → Zotero)
# ---------------------------------------------------------------------------

def _url_key(url: str) -> str:
    return re.sub(r"^https?://", "", (url or "").strip()).rstrip("/").lower()


def remember(docs: list[PolicyDocument]) -> None:
    for d in docs:
        for u in (d.pdf_url, d.document_url):
            if u:
                _by_url[_url_key(u)] = d
                _by_url.move_to_end(_url_key(u))
        for m in d.mentions:
            if m.pdf_url and _url_key(m.pdf_url) not in _by_url:
                _by_url[_url_key(m.pdf_url)] = d
    while len(_by_url) > _URL_MEMORY_MAX:
        _by_url.popitem(last=False)


def lookup_url(url: str) -> PolicyDocument | None:
    return _by_url.get(_url_key(url))


# ---------------------------------------------------------------------------
# Public calls
# ---------------------------------------------------------------------------

async def search_documents(
    query: str | None = None,
    *,
    cites_doi: str | None = None,
    policy_document_id: str | None = None,
    country: str | None = None,
    source_type: str | None = None,
    source: str | None = None,
    region: str | None = None,
    language: str | None = None,
    start_year: int | None = None,
    end_year: int | None = None,
    sort: str | None = None,
    page: int = 1,
    client: Any = None,
) -> SearchPage:
    """Search Overton's policy documents (50 a page)."""
    params: dict[str, Any] = {
        "query": (query or "").strip() or None,
        "plain_dois_cited": normalize_doi(cites_doi) or None,
        "policy_document_id": (policy_document_id or "").strip() or None,
        "source_country": country,
        "source_type": source_type,
        "source": source,
        "source_region": region,
        "language": language,
        "published_after": f"{int(start_year)}-01-01" if start_year else None,
        "published_before": f"{int(end_year) + 1}-01-01" if end_year else None,
        "sort": sort,
        "page": page if page and page > 1 else None,
    }
    if not (params["query"] or params["plain_dois_cited"] or params["policy_document_id"]):
        raise OvertonError("Give a query, cites_doi or policy_document_id.")
    data = await _get("documents.php", params, client=client)
    out = _page_info(data)
    out.documents = [_parse_document(r) for r in (data.get("results") or []) if isinstance(r, dict)]
    remember(out.documents)
    return out


async def search_articles(
    query: str | None = None,
    *,
    doi: str | None = None,
    id_set: str | None = None,
    sort: str | None = None,
    page: int = 1,
    client: Any = None,
) -> SearchPage:
    """Search scholarly works that policy documents cite (articles.php)."""
    params = {
        "query": (query or "").strip() or None,
        "dois": id_set or normalize_doi(doi) or None,
        "sort": sort,
        "page": page if page and page > 1 else None,
    }
    if not (params["query"] or params["dois"]):
        raise OvertonError("Give a query or a DOI.")
    data = await _get("articles.php", params, client=client)
    out = _page_info(data)
    results = data.get("results")
    if isinstance(results, dict):
        results = results.get("results")
    out.articles = [_parse_article(a) for a in (results or []) if isinstance(a, dict)]
    return out


# Per-DOI answers, from single lookups and batches alike. None means Overton
# knows of no policy document citing the DOI.
_uptake: OrderedDict[str, tuple[float, "PolicyArticle | None"]] = OrderedDict()
_UPTAKE_MAX = 5000
_BATCH_SIZE = 50  # one articles.php page


def _uptake_get(doi: str) -> tuple[bool, "PolicyArticle | None"]:
    hit = _uptake.get(doi)
    if hit is None or hit[0] < time.time():
        _uptake.pop(doi, None)
        return False, None
    return True, hit[1]


def _uptake_set(doi: str, art: "PolicyArticle | None") -> None:
    _uptake[doi] = (time.time() + _CACHE_TTL, art)
    _uptake.move_to_end(doi)
    while len(_uptake) > _UPTAKE_MAX:
        _uptake.popitem(last=False)


async def policy_uptake(doi: str, client: Any = None) -> PolicyArticle | None:
    """The policy documents citing *doi*, or None when Overton has none."""
    want = normalize_doi(doi)
    if not want:
        return None
    known, art = _uptake_get(want)
    if known:
        return art
    found = await search_articles(doi=want, client=client)
    art = next((a for a in found.articles if normalize_doi(a.doi) == want), None)
    _uptake_set(want, art)
    return art


async def _id_set(dois: list[str], client: Any = None) -> str:
    """Register *dois* with Overton as one set id (generate_id_set.php)."""
    data = await _send("POST", "generate_id_set.php", {}, client=client,
                       form={"dois": "\n".join(dois)})
    set_id = _s(data.get("set"))
    if not set_id.startswith("set:"):
        raise OvertonError("Overton did not return an id set.")
    return set_id


async def batch_uptake(dois: list[str], client: Any = None) -> dict[str, PolicyArticle | None]:
    """Policy uptake for many DOIs: two calls per 50 DOIs not already cached.

    Keys are normalised DOIs; a value of None means no policy citations. DOIs
    Overton does not return from a set are recorded as None, so a later
    get_paper on them costs nothing.
    """
    wanted = list(dict.fromkeys(d for d in (normalize_doi(x) for x in dois) if d.startswith("10.")))
    out: dict[str, PolicyArticle | None] = {}
    missing: list[str] = []
    for d in wanted:
        known, art = _uptake_get(d)
        if known:
            out[d] = art
        else:
            missing.append(d)
    for i in range(0, len(missing), _BATCH_SIZE):
        chunk = missing[i:i + _BATCH_SIZE]
        set_id = await _id_set(chunk, client=client)
        found: dict[str, PolicyArticle] = {}
        page, pages = 1, 1
        while page <= pages:
            res = await search_articles(doi=None, id_set=set_id, page=page, client=client)
            found.update({normalize_doi(a.doi): a for a in res.articles})
            pages = res.pages
            page += 1
        for d in chunk:
            _uptake_set(d, found.get(d))
            out[d] = found.get(d)
    return out


async def batch_counts(dois: list[str], timeout: float = 6.0) -> dict[str, int]:
    """Policy-citation counts for decorating result lists; {} on any trouble.

    The lookup is shielded, so when it outlasts *timeout* it still finishes in
    the background and fills the cache for the next call.
    """
    if not available() or not dois:
        return {}
    task = asyncio.ensure_future(batch_uptake(dois))
    try:
        res = await asyncio.wait_for(asyncio.shield(task), timeout)
    except asyncio.TimeoutError:
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return {}
    except Exception as exc:
        logger.debug("Overton batch uptake failed: %s", redact(str(exc)))
        return {}
    return {d: (a.policy_citations if a else 0) for d, a in res.items()}


async def get_document(policy_document_id: str, client: Any = None) -> PolicyDocument | None:
    found = await search_documents(policy_document_id=policy_document_id, client=client)
    return found.documents[0] if found.documents else None


def uptake_line(art: PolicyArticle | None, doi: str, examples: int = 3) -> str:
    """A short 'policy uptake' summary for get_paper / get_citations."""
    if art is None or art.policy_citations <= 0:
        return f"Policy uptake (Overton): no policy documents found citing {doi}."
    countries: dict[str, int] = {}
    for d in art.cited_by:
        if d.country:
            countries[d.country] = countries.get(d.country, 0) + 1
    top = sorted(countries.items(), key=lambda kv: -kv[1])[:4]
    lines = [
        f"Policy uptake (Overton): cited by {art.policy_citations} policy document"
        f"{'s' if art.policy_citations != 1 else ''}"
        + (f" — mostly {', '.join(f'{c} ({n})' for c, n in top)}" if top else "")
        + (f"; most recent {art.last_cited or art.cited_by[0].published_on}" if art.cited_by else "")
        + "."
    ]
    for d in art.cited_by[:examples]:
        where = f", p. {', '.join(map(str, d.pages[:3]))}" if d.pages else ""
        lines.append(
            f"  • {d.title[:110]} — {d.source_title or '?'} ({d.country or '?'}, "
            f"{(d.published_on or '?')[:4]}{where})"
        )
    lines.append(
        f"  → search_policy(cites_doi=\"{doi}\") for every citing document with the citing passage."
    )
    return "\n".join(lines)


async def uptake_line_or_none(doi: str | None, timeout: float = 6.0) -> str | None:
    """uptake_line for *doi*, or None when Overton is off, slow or failing.

    Used to decorate other tools' output, so it never raises.
    """
    if not doi or not available() or not normalize_doi(doi).startswith("10."):
        return None
    try:
        art = await asyncio.wait_for(policy_uptake(doi), timeout)
    except Exception as exc:
        logger.debug("Overton uptake lookup for %s failed: %s", doi, redact(str(exc)))
        return None
    return uptake_line(art, doi)
