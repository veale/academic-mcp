"""Google Books: a book search of its own, ISBN metadata, public-domain files.

Google Books ranks by its own notion of relevance over every edition,
reprint and sales listing it knows, which does not mix with the ranked,
de-duplicated article results of ``search_papers``. So it is an opt-in
search (the ``search_books`` tool), designed for books: fielded queries
(``intitle:``, ``inauthor:``, ``subject:``, ``inpublisher:``, ``isbn:``),
editions grouped by ISBN, and each hit handed on to the ISBN fetch pipeline
(``fetch_fulltext(isbn=...)``: library copy, open copies, fallback service).

It also supplies the expected record for an ISBN Crossref does not know
(used by the identity gate) and, for public-domain volumes, Google's own
PDF/EPUB download link.

Key: ``GOOGLE_BOOKS_API_KEY`` (works without one, at a much lower quota).
"""

from __future__ import annotations

import html
import logging
import re

from .cache import ttl_cached
from .config import config
from . import fallback_service  # installs the API-key log filter

logger = logging.getLogger(__name__)

BASE = "https://www.googleapis.com/books/v1/volumes"
_MAX_PER_PAGE = 40


def available() -> bool:
    return config.google_books_enabled


def _params(extra: dict) -> dict:
    params = dict(extra)
    if config.google_books_api_key:
        params["key"] = config.google_books_api_key
    return params


def _year(date: str | None) -> int | None:
    m = re.match(r"(\d{4})", date or "")
    return int(m.group(1)) if m else None


def _plain(text: str | None) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def parse_volume(item: dict) -> dict:
    """One Google Books volume as a flat record."""
    info = item.get("volumeInfo") or {}
    access = item.get("accessInfo") or {}
    title = (info.get("title") or "").strip()
    subtitle = (info.get("subtitle") or "").strip()
    if subtitle and subtitle.lower() not in title.lower():
        title = f"{title}: {subtitle}"
    isbns: list[str] = []
    other_ids: list[str] = []
    for ident in info.get("industryIdentifiers") or []:
        value = str(ident.get("identifier") or "")
        if ident.get("type") in ("ISBN_13", "ISBN_10"):
            isbn = fallback_service.normalize_isbn(value)
            if isbn and isbn not in isbns:
                isbns.append(isbn)
        elif value:
            other_ids.append(value)
    public_domain = bool(access.get("publicDomain"))
    downloads = {}
    for fmt in ("pdf", "epub"):
        entry = access.get(fmt) or {}
        # Only public-domain files are downloadable without a purchase;
        # 'acsTokenLink' is a DRM sample and never used.
        if public_domain and entry.get("isAvailable") and entry.get("downloadLink"):
            downloads[fmt] = entry["downloadLink"]
    return {
        "id": item.get("id") or "",
        "title": title or "Untitled",
        "authors": [a for a in info.get("authors") or [] if a],
        "publisher": info.get("publisher") or "",
        "published": info.get("publishedDate") or "",
        "year": _year(info.get("publishedDate")),
        "isbns": isbns,
        "other_ids": other_ids,
        "pages": info.get("pageCount") or None,
        "categories": info.get("categories") or [],
        "language": info.get("language") or "",
        "description": _plain(info.get("description")),
        "snippet": _plain((item.get("searchInfo") or {}).get("textSnippet")),
        "viewability": access.get("viewability") or "",
        "public_domain": public_domain,
        "downloads": downloads,
        "info_link": info.get("infoLink") or info.get("canonicalVolumeLink") or "",
        "print_type": info.get("printType") or "",
    }


def build_query(
    query: str = "", *, title: str = "", author: str = "", subject: str = "",
    publisher: str = "", isbn: str = "",
) -> str:
    """Google Books query syntax: free text plus fielded terms."""
    parts = [query.strip()] if query and query.strip() else []
    for field, value in (("intitle", title), ("inauthor", author), ("subject", subject),
                         ("inpublisher", publisher)):
        value = (value or "").strip()
        if value:
            parts.append(f'{field}:"{value}"' if " " in value else f"{field}:{value}")
    if isbn:
        norm = fallback_service.normalize_isbn(isbn) or re.sub(r"[^\dXx]", "", isbn)
        parts.append(f"isbn:{norm}")
    return " ".join(parts)


async def _get(params: dict) -> dict:
    from .apis import _client, _request_with_retry
    resp = await _request_with_retry(_client(), "GET", BASE, params=_params(params))
    if resp.status_code == 429:
        raise RuntimeError("Google Books quota exhausted for today (HTTP 429)")
    if resp.status_code == 403:
        try:
            reason = resp.json().get("error", {}).get("message", "")
        except ValueError:
            reason = ""
        raise RuntimeError(f"Google Books refused the request (HTTP 403){': ' + reason if reason else ''}")
    resp.raise_for_status()
    return resp.json()


def _edition_key(rec: dict) -> str:
    if rec["isbns"]:
        return "isbn:" + rec["isbns"][0]
    return "t:" + re.sub(r"\W+", " ", rec["title"].lower()).strip() + "|" + ",".join(rec["authors"][:1]).lower()


@ttl_cached("google_books_search")
async def search(
    q: str, limit: int = 20, start_year: int | None = None, end_year: int | None = None,
    language: str | None = None, free_only: bool = False, order: str = "relevance",
) -> dict:
    """``{"total": n, "results": [record, ...]}`` for a Google Books query string.

    Editions sharing an ISBN are merged; magazines are excluded. A year range
    is applied after the fact (the API has none), so more is fetched.
    """
    if not q.strip():
        return {"total": 0, "results": []}
    want = max(1, min(limit, 40))
    pages = 2 if (start_year or end_year) else 1
    results: list[dict] = []
    seen: dict[str, dict] = {}
    total = 0
    for page in range(pages):
        params = {
            "q": q, "maxResults": _MAX_PER_PAGE if pages > 1 else min(_MAX_PER_PAGE, want + 5),
            "startIndex": page * _MAX_PER_PAGE, "printType": "books",
            "orderBy": "newest" if order == "newest" else "relevance",
        }
        if language:
            params["langRestrict"] = language
        if free_only:
            params["filter"] = "free-ebooks"
        data = await _get(params)
        total = data.get("totalItems") or total
        items = data.get("items") or []
        for item in items:
            rec = parse_volume(item)
            if rec["year"] and ((start_year and rec["year"] < start_year)
                                or (end_year and rec["year"] > end_year)):
                continue
            key = _edition_key(rec)
            if key in seen:
                prior = seen[key]
                prior["isbns"] = list(dict.fromkeys(prior["isbns"] + rec["isbns"]))
                continue
            seen[key] = rec
            results.append(rec)
        if len(results) >= want or len(items) < params["maxResults"]:
            break
    return {"total": total, "results": results[:want]}


@ttl_cached("google_books_isbn")
async def by_isbn(isbn: str) -> dict | None:
    """The volume an ISBN identifies, or None."""
    norm = fallback_service.normalize_isbn(isbn)
    if not norm:
        return None
    data = await _get({"q": f"isbn:{norm}", "maxResults": 5})
    for item in data.get("items") or []:
        rec = parse_volume(item)
        if norm in rec["isbns"]:
            return rec
    return None
