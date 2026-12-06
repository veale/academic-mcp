"""Google Books: parsing volumes, the book search, ISBN metadata in the fetch
pipeline, and the search_books tool's output."""

from unittest.mock import AsyncMock

import pytest

from academic_mcp import fallback_service, google_books, text_cache, zotero_sqlite
from academic_mcp.core import fetch

DSA = {
    "id": "CD0nEgAAQBAJ",
    "volumeInfo": {
        "title": "The Digital Services Act and the Digital Markets Act",
        "subtitle": "Regulating Platforms in Europe",
        "authors": ["Sara Migliorini"], "publisher": "Taylor & Francis", "publishedDate": "2026-12-01",
        "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9781040719336"},
                                {"type": "ISBN_10", "identifier": "1040719333"}],
        "pageCount": 292, "categories": ["Law"], "language": "en",
        "infoLink": "https://play.google.com/store/books/details?id=CD0nEgAAQBAJ",
    },
    "accessInfo": {"viewability": "PARTIAL", "publicDomain": False,
                   "pdf": {"isAvailable": True, "acsTokenLink": "http://books.google/sample.acsm"}},
    "searchInfo": {"textSnippet": "A <b>practical</b> guide"},
}
DARWIN = {
    "id": "jTZbAAAAQAAJ",
    "volumeInfo": {"title": "On the Origin of Species by Means of Natural Selection",
                   "authors": ["Charles Darwin"], "publishedDate": "1859",
                   "industryIdentifiers": [{"type": "OTHER", "identifier": "OXFORD:301043408"}]},
    "accessInfo": {"publicDomain": True,
                   "pdf": {"isAvailable": True, "downloadLink": "http://books.google/darwin.pdf"},
                   "epub": {"isAvailable": False, "downloadLink": "http://books.google/darwin.epub"}},
}


def test_parse_volume():
    rec = google_books.parse_volume(DSA)
    assert rec["title"] == "The Digital Services Act and the Digital Markets Act: Regulating Platforms in Europe"
    assert rec["isbns"] == ["9781040719336"]  # ISBN-10 folds into the same ISBN-13
    assert rec["year"] == 2026 and rec["snippet"] == "A practical guide"
    assert rec["downloads"] == {}  # a DRM sample is never offered
    darwin = google_books.parse_volume(DARWIN)
    assert darwin["isbns"] == [] and darwin["public_domain"]
    assert darwin["downloads"] == {"pdf": "http://books.google/darwin.pdf"}


def test_build_query():
    q = google_books.build_query("platform regulation", title="Digital Services", author="Migliorini",
                                 isbn="978-1-04-071933-6")
    assert q == 'platform regulation intitle:"Digital Services" inauthor:Migliorini isbn:9781040719336'


async def test_search_merges_editions_and_filters_years(monkeypatch):
    reprint = {**DSA, "id": "other", "volumeInfo": {**DSA["volumeInfo"], "industryIdentifiers": [
        {"type": "ISBN_13", "identifier": "9781040719336"}, {"type": "ISBN_13", "identifier": "9781032976884"}]}}
    get = AsyncMock(return_value={"totalItems": 3, "items": [DSA, reprint, DARWIN]})
    monkeypatch.setattr(google_books, "_get", get)
    monkeypatch.setattr(google_books.config, "search_cache_ttl", 0)
    page = await google_books.search("platforms", limit=10, start_year=2000)
    assert [r["id"] for r in page["results"]] == ["CD0nEgAAQBAJ"]
    assert page["results"][0]["isbns"] == ["9781040719336", "9781032976884"]
    assert get.await_args.args[0]["printType"] == "books"


async def test_by_isbn_requires_matching_isbn(monkeypatch):
    monkeypatch.setattr(google_books.config, "search_cache_ttl", 0)
    monkeypatch.setattr(google_books, "_get", AsyncMock(return_value={"items": [DSA]}))
    assert (await google_books.by_isbn("1040719333"))["id"] == "CD0nEgAAQBAJ"
    assert await google_books.by_isbn("9781787355774") is None


async def test_isbn_fetch_takes_expected_record_from_google_books(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(text_cache.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(fallback_service.config, "fallback_db_path", "")
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(return_value=None))
    monkeypatch.setattr(fetch.apis, "crossref_isbn_record", AsyncMock(return_value=None))
    monkeypatch.setattr(google_books.config, "google_books_enabled", True)
    monkeypatch.setattr(google_books, "by_isbn", AsyncMock(return_value=google_books.parse_volume(DSA)))
    token = fetch._ctx.set(fetch._FetchContext())
    try:
        result = await fetch._fetch_by_isbn("9781040719336", "sections", None, None, None, None, False)
        expected = dict(fetch._current_ctx().expected)
    finally:
        fetch._ctx.reset(token)
    assert result.error and "Digital Services Act" in result.error
    assert expected["authors"] == ["Sara Migliorini"]


async def test_search_books_tool_output(monkeypatch):
    from academic_mcp import server
    monkeypatch.setattr(google_books, "search", AsyncMock(return_value={
        "total": 2, "results": [google_books.parse_volume(DSA), google_books.parse_volume(DARWIN)]}))
    item = type("Item", (), {"key": "ZZZZ9999"})()
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(
        side_effect=lambda isbn: item if isbn == "9781040719336" else None))
    monkeypatch.setattr(fallback_service.config, "fallback_db_path", "")
    out = (await server._handle_search_books({"query": "platforms"}))[0].text
    assert "★ IN ZOTERO" in out and 'fetch_fulltext(zotero_key="ZZZZ9999")' in out
    assert "PUBLIC DOMAIN" in out and 'fetch_fulltext(url="http://books.google/darwin.pdf")' in out
    assert "ISBN: 9781040719336" in out


async def test_search_books_needs_terms():
    from academic_mcp import server
    out = (await server._handle_search_books({}))[0].text
    assert "needs a query" in out


def test_google_key_is_redacted_from_httpx_logs():
    import logging
    record = logging.LogRecord("httpx", logging.INFO, "", 0, "HTTP Request: %s %s", (
        "GET", "https://www.googleapis.com/books/v1/volumes?q=x&key=AIzaFAKEKEY"), None)
    fallback_service._RedactKey().filter(record)
    assert "AIzaFAKEKEY" not in record.getMessage()
