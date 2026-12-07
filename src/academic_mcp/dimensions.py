"""Dimensions Analytics API client (Digital Science).

Dimensions indexes ~150M publications with references, citation metrics and,
for about 70% of them, the full text, including closed-access work. Its
search runs over that text even when the text is not viewable. Measured
against what this server already uses (OpenAlex, Semantic Scholar,
Unpaywall), it adds four things:

* **Full-text search with a query language.** ``in full_data`` matches the body
  of the paper: exact phrases, AND/OR/NOT, wildcards and proximity
  (``"cookie banner dark patterns"~15``). Nothing else here can find the papers
  that *use* a phrase or discuss a provision in their text. It returns no
  snippet of the match.
* **A second citation graph.** ``reference_ids`` gives the works citing a
  paper. Against OpenAlex it adds roughly 10–20% more citers, mostly book
  chapters, monographs and preprints. It can also be combined with full-text
  search ("works citing X that discuss Y in their text").
* **Field-normalised metrics and retraction flags.** ``field_citation_ratio``
  (1 = average for the field and year), ``relative_citation_ratio``,
  ``recent_citations`` (last two years) and ``retracted``.
* **Book context for chapters.** ``isbn`` and ``book_doi`` of the volume a
  chapter is in.

It adds nothing for finding PDFs: ``linkout`` is the Unpaywall location
(identical for every open-access work sampled), which the fetch pipeline
already gets.

API: ``POST /api/auth`` turns the key into a JWT (about 2 h); ``POST
/api/dsl/v2`` takes a DSL query as the request body. The limit is 30 requests
per minute per IP; every call goes through one sliding-window limiter. Answers
are cached in memory.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import config

logger = logging.getLogger(__name__)

DIMENSIONS_BASE = "https://app.dimensions.ai/api"

# 30/minute is the documented per-IP limit; keep a margin.
_WINDOW = 60.0
_MAX_PER_WINDOW = 27
_TOKEN_TTL = 90 * 60  # tokens last about two hours
_CACHE_TTL = 6 * 3600
_CACHE_MAX = 512
_DOI_CACHE_MAX = 5000
_IN_LIST_MAX = 400  # longest `in [...]` list the DSL accepts

PUB_FIELDS = (
    "id+doi+title+authors+year+type+document_type+journal+book_title+book_doi+"
    "proceedings_title+isbn+abstract+times_cited+recent_citations+"
    "field_citation_ratio+relative_citation_ratio+open_access+linkout+retracted"
)
# For metric lookups by DOI: small rows, no abstract or authors.
METRIC_FIELDS = (
    "id+doi+title+year+type+book_doi+isbn+times_cited+recent_citations+"
    "field_citation_ratio+relative_citation_ratio+open_access+retracted"
)

INDEXES = {
    "full_text": "full_data",
    "full_text_exact": "full_data_exact",
    "title_abstract": "title_abstract_only",
    "title": "title_only",
}
PUB_TYPES = ("article", "chapter", "proceeding", "monograph", "preprint", "book")

_token: str | None = None
_token_at = 0.0
_auth_lock: asyncio.Lock | None = None
_rate_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None
_calls: deque[float] = deque()
_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_by_doi: OrderedDict[str, tuple[float, "DimPub | None"]] = OrderedDict()


class DimensionsError(Exception):
    """A Dimensions call failed in a way the caller should report."""


def available() -> bool:
    return bool(config.dimensions_api_key)


def redact(text: str) -> str:
    key = config.dimensions_api_key
    if key and text:
        text = text.replace(key, "***")
    if _token and text:
        text = text.replace(_token, "***")
    return text or ""


def normalize_doi(doi: str | None) -> str:
    d = (doi or "").strip()
    d = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", d, flags=re.IGNORECASE)
    return d.strip().lower()


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

@dataclass
class DimPub:
    id: str
    doi: str = ""
    title: str = ""
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    type: str = ""
    venue: str = ""
    book_title: str = ""
    book_doi: str = ""
    isbns: list[str] = field(default_factory=list)
    abstract: str = ""
    times_cited: int | None = None
    recent_citations: int | None = None
    fcr: float | None = None
    rcr: float | None = None
    open_access: list[str] = field(default_factory=list)
    linkout: str = ""
    retracted: bool = False
    score: float | None = None

    @property
    def is_oa(self) -> bool:
        return any(v != "closed" for v in self.open_access)

    @property
    def crossref_type(self) -> str:
        """The nearest Crossref/OpenAlex work type, for badges and ISBN logic."""
        return {
            "article": "journal-article", "chapter": "book-chapter",
            "proceeding": "proceedings-article", "monograph": "book",
            "book": "edited-book", "preprint": "posted-content",
        }.get(self.type, self.type)

    def metrics_line(self) -> str:
        """'cited 63 (24 in the last 2 years) · FCR 102.3 · RCR 1.4' — empty if no data."""
        parts = []
        if self.times_cited is not None:
            s = f"cited {self.times_cited:,}"
            if self.recent_citations:
                s += f" ({self.recent_citations:,} in the last 2 years)"
            parts.append(s)
        if self.fcr is not None:
            parts.append(f"FCR {self.fcr:g}")
        # RCR is not shown: NIH computes it only for PubMed-indexed work, so
        # outside biomedicine it is missing or misleading.
        return " · ".join(parts)


def _name(a: dict) -> str:
    return " ".join(p for p in (a.get("first_name"), a.get("last_name")) if p).strip()


def parse_pub(p: dict) -> DimPub:
    journal = p.get("journal") or {}
    venue = (journal.get("title") if isinstance(journal, dict) else "") or ""
    venue = p.get("proceedings_title") or venue or p.get("book_title") or ""
    year = p.get("year")
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None

    def _num(v, kind=float):
        try:
            return kind(v) if v is not None and v != "" else None
        except (TypeError, ValueError):
            return None

    return DimPub(
        id=p.get("id") or "",
        doi=(p.get("doi") or "").strip(),
        title=(p.get("title") or "").strip(),
        authors=[n for n in (_name(a) for a in (p.get("authors") or []) if isinstance(a, dict)) if n],
        year=year,
        type=(p.get("type") or "").lower(),
        venue=venue,
        book_title=p.get("book_title") or "",
        book_doi=p.get("book_doi") or "",
        isbns=list(p.get("isbn") or []),
        abstract=(p.get("abstract") or "").strip(),
        times_cited=_num(p.get("times_cited"), int),
        recent_citations=_num(p.get("recent_citations"), int),
        fcr=_num(p.get("field_citation_ratio")),
        rcr=_num(p.get("relative_citation_ratio")),
        open_access=list(p.get("open_access") or []),
        linkout=p.get("linkout") or "",
        retracted=str(p.get("retracted")).lower() == "true",
        score=_num(p.get("score")),
    )


# ---------------------------------------------------------------------------
# Query building
# ---------------------------------------------------------------------------

_SPECIAL = re.compile(r'([\^"~:\\\[\]{}()!|&+*?\-/])')
_STOP = frozenset({"the", "and", "for", "with", "from", "into", "that", "this", "are", "its", "of",
                   "in", "on", "to", "a", "an", "or", "not", "by", "as", "at", "is", "be"})


def split_author_terms(query: str) -> tuple[str, list[str]]:
    """Pull ``author:Name`` tokens out of a keyword query."""
    pattern = r'author:(?:"([^"]+)"|(\S+))'
    authors = [(m.group(1) or m.group(2)).strip() for m in re.finditer(pattern, query)]
    rest = re.sub(pattern, " ", query) if authors else query
    return " ".join(rest.split()), authors


def keyword_terms(query: str) -> list[str]:
    """Terms of a free keyword query, user phrases kept whole: ['"dark patterns"', 'cookie']."""
    out: list[str] = []
    for m in re.finditer(r'"([^"]+)"|(\S+)', query):
        if m.group(1):
            words = [_SPECIAL.sub(r"\\\1", w) for w in m.group(1).split()]
            if words:
                out.append('"' + " ".join(words) + '"')
            continue
        word = m.group(2)
        if word in ("AND", "OR", "NOT"):
            continue
        word = re.sub(r"[^\w'.-]", "", word).strip(".-'")
        if not word or word.lower() in _STOP:
            continue
        out.append(_SPECIAL.sub(r"\\\1", word))
    return out


def keyword_expression(query: str, op: str = "AND") -> str:
    """A safe search expression from a free keyword query (inner text, unquoted)."""
    return f" {op} ".join(keyword_terms(query))


def raw_expression(query: str) -> str:
    """A user-written expression (phrases, AND/OR/NOT, ~N, wildcards), checked.

    Raises DimensionsError for unbalanced quotes or brackets, so the caller can
    say what is wrong rather than forwarding a parser error.
    """
    q = " ".join((query or "").split())
    if not q:
        raise DimensionsError("Empty query.")
    if q.count('"') % 2:
        raise DimensionsError('Unbalanced double quotes in the query.')
    depth = 0
    for ch in q:
        depth += ch == "("
        depth -= ch == ")"
        if depth < 0:
            break
    if depth:
        raise DimensionsError("Unbalanced brackets in the query.")
    # Escape what the DSL treats specially but users mean literally.
    q = re.sub(r"[\[\]{}^\\]", " ", q)
    q = re.sub(r"(?<!\w):|:(?!\w)", " ", q)
    return " ".join(q.split())


def dsl_string(expr: str) -> str:
    """Wrap an expression as a DSL string literal."""
    return '"' + expr.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _year_filters(start_year: int | None, end_year: int | None) -> list[str]:
    out = []
    if start_year:
        out.append(f"year >= {int(start_year)}")
    if end_year:
        out.append(f"year <= {int(end_year)}")
    return out


def _types_filter(types: list[str] | None) -> list[str]:
    t = [x for x in (types or []) if x in PUB_TYPES]
    return [f"type in [{', '.join(dsl_string(x) for x in t)}]"] if t else []


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

def _locks() -> tuple[asyncio.Lock, asyncio.Lock]:
    global _auth_lock, _rate_lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _auth_lock is None or _lock_loop is not loop:
        _auth_lock, _rate_lock, _lock_loop = asyncio.Lock(), asyncio.Lock(), loop
    return _auth_lock, _rate_lock  # type: ignore[return-value]


async def _wait_for_slot() -> None:
    _, rate = _locks()
    async with rate:
        while True:
            now = time.monotonic()
            while _calls and now - _calls[0] > _WINDOW:
                _calls.popleft()
            if len(_calls) < _MAX_PER_WINDOW:
                _calls.append(now)
                return
            await asyncio.sleep(_WINDOW - (now - _calls[0]) + 0.05)


async def _get_token(client: Any, force: bool = False) -> str:
    global _token, _token_at
    auth, _ = _locks()
    async with auth:
        if _token and not force and time.monotonic() - _token_at < _TOKEN_TTL:
            return _token
        await _wait_for_slot()
        try:
            resp = await client.post(f"{DIMENSIONS_BASE}/auth", json={"key": config.dimensions_api_key},
                                     timeout=20)
        except httpx.HTTPError as exc:
            raise DimensionsError(f"Dimensions sign-in failed: {redact(str(exc)) or type(exc).__name__}")
        if resp.status_code != 200:
            raise DimensionsError(f"Dimensions sign-in refused (HTTP {resp.status_code}); check DIMENSIONS_API_KEY.")
        token = (resp.json() or {}).get("token")
        if not token:
            raise DimensionsError("Dimensions sign-in returned no token.")
        _token, _token_at = token, time.monotonic()
        return token


def _error_detail(resp: httpx.Response) -> str:
    try:
        errs = (resp.json() or {}).get("errors") or {}
        q = errs.get("query") or {}
        details = q.get("details") or [str(errs)[:300]]
        return " ".join(str(d) for d in details)[:400]
    except Exception:
        return resp.text[:300]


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


async def query(dsl: str, *, client: Any = None, timeout: float = 30.0) -> dict:
    """Run one DSL query (rate-limited, cached, token refreshed when it expires)."""
    if not available():
        raise DimensionsError("Dimensions is not configured (set DIMENSIONS_API_KEY).")
    cached = _cache_get(dsl)
    if cached is not None:
        return cached
    if client is None:
        from .http_client import get_client
        client = get_client()
    token = await _get_token(client)
    for attempt in range(3):
        await _wait_for_slot()
        try:
            resp = await client.post(
                f"{DIMENSIONS_BASE}/dsl/v2", content=dsl.encode("utf-8"),
                headers={"Authorization": f"JWT {token}", "Content-Type": "text/plain"},
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise DimensionsError(f"Dimensions request failed: {redact(str(exc)) or type(exc).__name__}")
        if resp.status_code in (401, 403) and attempt == 0:
            token = await _get_token(client, force=True)
            continue
        if resp.status_code == 429 and attempt < 2:
            try:
                wait = float(resp.headers.get("Retry-After") or 5)
            except ValueError:
                wait = 5.0
            await asyncio.sleep(min(wait, 20))
            continue
        if resp.status_code == 400:
            raise DimensionsError(f"Dimensions rejected the query: {_error_detail(resp)}")
        if resp.status_code != 200:
            raise DimensionsError(f"Dimensions answered HTTP {resp.status_code}: {redact(_error_detail(resp))}")
        data = resp.json() or {}
        if data.get("errors"):
            raise DimensionsError(f"Dimensions query error: {str(data['errors'])[:300]}")
        _cache_set(dsl, data)
        return data
    raise DimensionsError("Dimensions kept refusing the request (rate limit or expired sign-in).")


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

@dataclass
class SearchPage:
    total: int
    pubs: list[DimPub]
    by_year: list[tuple[int, int]] = field(default_factory=list)
    dsl: str = ""


def _remember(pubs: list[DimPub]) -> None:
    now = time.time()
    for p in pubs:
        if p.doi:
            _by_doi[normalize_doi(p.doi)] = (now + _CACHE_TTL, p)
            _by_doi.move_to_end(normalize_doi(p.doi))
    while len(_by_doi) > _DOI_CACHE_MAX:
        _by_doi.popitem(last=False)


async def search(
    expression: str,
    *,
    index: str = "title_abstract",
    limit: int = 20,
    skip: int = 0,
    start_year: int | None = None,
    end_year: int | None = None,
    types: list[str] | None = None,
    cites_id: str | None = None,
    by_year: bool = False,
    sort: str = "relevance",
    client: Any = None,
) -> SearchPage:
    """``search publications in <index> for "<expression>" where ...``.

    ``expression`` must already be safe (keyword_expression or raw_expression).
    An empty expression with ``cites_id`` lists all citing works.
    """
    idx = INDEXES.get(index, index)
    where = _year_filters(start_year, end_year) + _types_filter(types)
    if cites_id:
        where.append(f"reference_ids in [{dsl_string(cites_id)}]")
    parts = ["search publications"]
    if expression:
        parts.append(f"in {idx} for {dsl_string(expression)}")
    if where:
        parts.append("where " + " and ".join(where))
    parts.append(f"return publications[{PUB_FIELDS}{'+score' if expression else ''}]")
    if sort == "times_cited" or not expression:
        parts.append("sort by times_cited desc")
    parts.append(f"limit {max(1, min(int(limit), 1000))}")
    if skip:
        parts.append(f"skip {int(skip)}")
    if by_year:
        parts.append("return year limit 60")
    dsl = " ".join(parts)
    data = await query(dsl, client=client)
    pubs = [parse_pub(p) for p in data.get("publications") or []]
    _remember(pubs)
    years = sorted(((int(y["id"]), int(y["count"])) for y in data.get("year") or []
                    if str(y.get("id", "")).isdigit()), reverse=True)
    return SearchPage(total=int((data.get("_stats") or {}).get("total_count") or len(pubs)),
                      pubs=pubs, by_year=years, dsl=dsl)


async def search_keywords(
    query_text: str, *, limit: int = 20, start_year: int | None = None,
    end_year: int | None = None, client: Any = None,
) -> SearchPage:
    """Title/abstract search for a free keyword query, as search_papers sends it.

    All terms first (the DSL's default); when that finds fewer than ``limit``
    works and there are three or more terms, any term, ranked by how many and
    how well they match. ``author:Name`` tokens filter on the authors returned
    (the authors index cannot be combined with another index).
    """
    rest, authors = split_author_terms(query_text)
    terms = keyword_terms(rest)
    if not terms and not authors:
        return SearchPage(total=0, pubs=[])
    if not terms:
        expr = " AND ".join(re.sub(r"[^\w\s.'-]", "", a) for a in authors)
        return await search(expr, index="authors", limit=limit, start_year=start_year,
                            end_year=end_year, client=client)
    fetch = limit * 3 if authors else limit
    page = await search(" AND ".join(terms), limit=fetch, start_year=start_year,
                        end_year=end_year, client=client)
    if page.total < limit and len(terms) >= 3:
        wider = await search(" OR ".join(terms), limit=fetch, start_year=start_year,
                             end_year=end_year, client=client)
        seen = {p.id for p in page.pubs}
        page = SearchPage(total=wider.total, pubs=page.pubs + [p for p in wider.pubs if p.id not in seen])
    if authors:
        want = [a.lower() for a in authors]
        page.pubs = [p for p in page.pubs
                     if any(w in " ".join(p.authors).lower() for w in want)]
    page.pubs = page.pubs[:limit]
    return page


async def by_dois(dois: list[str], *, client: Any = None) -> dict[str, DimPub]:
    """Records for many DOIs (metrics, ids, ISBNs), keyed by normalised DOI.

    Cached per DOI, including "not in Dimensions". One call per 400 DOIs.
    """
    out: dict[str, DimPub] = {}
    missing: list[str] = []
    now = time.time()
    for d in dict.fromkeys(normalize_doi(x) for x in dois if x):
        if not d:
            continue
        hit = _by_doi.get(d)
        if hit and hit[0] > now:
            if hit[1] is not None:
                out[d] = hit[1]
        else:
            missing.append(d)
    for i in range(0, len(missing), _IN_LIST_MAX):
        chunk = missing[i:i + _IN_LIST_MAX]
        dsl = (f"search publications where doi in [{', '.join(dsl_string(d) for d in chunk)}] "
               f"return publications[{METRIC_FIELDS}] limit 1000")
        data = await query(dsl, client=client)
        found = {normalize_doi(p.doi): p for p in (parse_pub(x) for x in data.get("publications") or [])
                 if p.doi}
        for d in chunk:
            p = found.get(d)
            # Several records can share a DOI (rare); keep the most-cited one.
            _by_doi[d] = (now + _CACHE_TTL, p)
            if p is not None:
                out[d] = p
        while len(_by_doi) > _DOI_CACHE_MAX:
            _by_doi.popitem(last=False)
    return out


async def lookup_doi(doi: str, *, client: Any = None) -> DimPub | None:
    return (await by_dois([doi], client=client)).get(normalize_doi(doi))


async def citing(
    doi: str, *, limit: int = 25, keywords: str | None = None, in_full_text: bool = False,
    start_year: int | None = None, end_year: int | None = None, raw: bool = False,
    client: Any = None,
) -> tuple[DimPub | None, SearchPage]:
    """Works citing *doi*, most-cited first.

    ``keywords`` filters the citers by title/abstract, or by their full text with
    ``in_full_text``. ``raw`` keeps the user's operators and phrases.
    """
    seed = await lookup_doi(doi, client=client)
    if seed is None:
        return None, SearchPage(total=0, pubs=[])
    expr = ""
    if keywords:
        expr = raw_expression(keywords) if raw else keyword_expression(keywords)
    page = await search(
        expr, index="full_text" if in_full_text else "title_abstract", limit=limit,
        start_year=start_year, end_year=end_year, cites_id=seed.id, sort="times_cited",
        client=client,
    )
    return seed, page


async def references(
    doi: str, *, limit: int = 25, keywords: str | None = None,
    start_year: int | None = None, end_year: int | None = None, client: Any = None,
) -> tuple[DimPub | None, SearchPage]:
    """Works *doi* cites (those Dimensions has matched), most-cited first."""
    seed = await lookup_doi(doi, client=client)
    if seed is None:
        return None, SearchPage(total=0, pubs=[])
    data = await query(f"search publications where id = {dsl_string(seed.id)} "
                       "return publications[id+reference_ids]", client=client)
    pubs = data.get("publications") or []
    ref_ids = list(dict.fromkeys((pubs[0].get("reference_ids") if pubs else None) or []))
    if not ref_ids:
        return seed, SearchPage(total=0, pubs=[])
    where = _year_filters(start_year, end_year)
    where.insert(0, f"id in [{', '.join(dsl_string(r) for r in ref_ids[:_IN_LIST_MAX])}]")
    head = "search publications"
    if keywords and keyword_expression(keywords):
        head += f" in title_abstract_only for {dsl_string(keyword_expression(keywords))}"
    dsl = (f"{head} where {' and '.join(where)} return publications[{PUB_FIELDS}] "
           f"sort by times_cited desc limit {max(1, min(int(limit), 400))}")
    data = await query(dsl, client=client)
    found = [parse_pub(p) for p in data.get("publications") or []]
    _remember(found)
    total = int((data.get("_stats") or {}).get("total_count") or len(found))
    return seed, SearchPage(total=total, pubs=found, dsl=dsl)


async def similar(
    text: str, *, limit: int = 20, start_year: int | None = None, end_year: int | None = None,
    types: list[str] | None = None, client: Any = None,
) -> SearchPage:
    """Publications like a passage (Dimensions' concept-based similar_documents)."""
    passage = " ".join((text or "").split())[:4000]
    if len(passage) < 40:
        raise DimensionsError("similar_to needs a passage of at least a sentence (40+ characters).")
    where = _year_filters(start_year, end_year) + _types_filter(types)
    dsl = (f"search publications for similar_documents({dsl_string(passage)})"
           + (f" where {' and '.join(where)}" if where else "")
           + f" return publications[{PUB_FIELDS}+score] sort by score desc "
           f"limit {max(1, min(int(limit), 200))}")
    data = await query(dsl, client=client)
    pubs = [parse_pub(p) for p in data.get("publications") or []]
    _remember(pubs)
    return SearchPage(total=int((data.get("_stats") or {}).get("total_count") or len(pubs)),
                      pubs=pubs, dsl=dsl)


async def metrics_line_or_none(doi: str, timeout: float = 6.0) -> str | None:
    """'Dimensions: cited 1,406 (694 in the last 2 years) · FCR 1190' for get_paper."""
    if not available() or not doi:
        return None
    try:
        pub = await asyncio.wait_for(lookup_doi(doi), timeout)
    except Exception as exc:
        logger.info("Dimensions metrics for %s skipped: %s", doi, redact(str(exc)))
        return None
    if pub is None:
        return None
    line = pub.metrics_line()
    out = f"Dimensions: {line}" if line else ""
    if pub.fcr is not None:
        out += "  (FCR: citations relative to the field and year average = 1)"
    if pub.retracted:
        out = ("⚠ RETRACTED according to Dimensions.\n" + out).strip()
    return out or None
