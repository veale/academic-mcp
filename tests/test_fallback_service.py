"""Last-resort retrieval by DOI or ISBN through the fallback service: the
Mapping DB lookup, choosing a copy, Fallback URL failover, file verification,
and the fetch pipeline's use of it (ISBN requests, chapter → volume)."""

import hashlib
import json
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest

from academic_mcp import apis, fallback_service, identity, text_cache, zotero_import, zotero_sqlite
from academic_mcp.core import fetch, refs
from academic_mcp.core.search import add_isbns
from academic_mcp.core.types import ArticleId, SearchHit

BOOK = "The Governance of Algorithmic Systems in Europe"
BODY = " ".join(["Regulation of automated decision systems is examined in depth here."] * 400)


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _make_db(path, rows):
    """rows: (kind, identifier, md5_hex, format, size, title, author, problems)"""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE files (
            file_id INTEGER PRIMARY KEY, md5 BLOB NOT NULL UNIQUE CHECK(length(md5) = 16),
            format TEXT NOT NULL, size_bytes INTEGER, title TEXT NOT NULL, author TEXT NOT NULL,
            language_json TEXT NOT NULL, year TEXT NOT NULL, content_type TEXT NOT NULL,
            collections_json TEXT NOT NULL, has_aa_downloads INTEGER NOT NULL,
            has_scidb INTEGER NOT NULL, has_meaningful_problems INTEGER NOT NULL);
        CREATE TABLE identifiers (
            kind TEXT NOT NULL CHECK(kind IN ('doi', 'isbn')), identifier TEXT NOT NULL,
            file_id INTEGER NOT NULL REFERENCES files(file_id),
            PRIMARY KEY (kind, identifier, file_id)) WITHOUT ROWID;
        CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
        INSERT INTO metadata VALUES ('built', '2026-12-01');
    """)
    for i, (kind, ident, md5, fmt, size, title, author, problems) in enumerate(rows, 1):
        conn.execute("INSERT OR IGNORE INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            i, bytes.fromhex(md5), fmt, size, title, author, json.dumps(["en"]), "2021",
            "book_nonfiction", json.dumps(["lib"]), 1, 0, problems))
        file_id = conn.execute("SELECT file_id FROM files WHERE md5 = ?", (bytes.fromhex(md5),)).fetchone()[0]
        conn.execute("INSERT INTO identifiers VALUES (?,?,?)", (kind, ident, file_id))
    conn.commit()
    conn.close()


@pytest.fixture
def fb(tmp_path, monkeypatch):
    """Fallback service configured against a temp DB and fake Fallback URLs."""
    monkeypatch.setattr(fetch.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(text_cache.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(fetch.config, "use_pymupdf4llm", True)
    db = tmp_path / "mapping.sqlite"
    monkeypatch.setattr(fallback_service.config, "fallback_db_path", str(db))
    monkeypatch.setattr(fallback_service.config, "fallback_urls", ["https://one.test", "https://two.test"])
    monkeypatch.setattr(fallback_service.config, "fallback_api_key", "SECRETKEY123")
    monkeypatch.setattr(fallback_service.config, "fallback_formats", ["epub", "pdf"])
    monkeypatch.setattr(fallback_service.config, "fallback_max_downloads", 2)
    fallback_service._mirror_state.update(base=None, checked=0.0)
    return db


def _transport(monkeypatch, handler):
    def client(timeout: float = 30.0):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    monkeypatch.setattr(fallback_service, "_client", client)


# ---------------------------------------------------------------------------
# Identifiers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("10.1016/C2019-0-00499-2", "10.1016/c2019-0-00499-2"),
    ("doi:10.1016/c2019-0-00499-2", "10.1016/c2019-0-00499-2"),
    ("https://doi.org/10.1002/%28SICI%291097", "10.1002/(sici)1097"),
    ("  https://dx.doi.org/10.1000/ABC.  ", "10.1000/abc."),
    ("not a doi", None),
])
def test_normalize_doi(raw, expected):
    assert fallback_service.normalize_doi(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("978-0-19-881874-8", "9780198818748"),
    ("ISBN 0-19-881874-2", "9780198818748"),  # ISBN-10 → ISBN-13
    ("ISBN-10: 080442957X", "9780804429573"),
    ("978-0-19-881874-9", None),  # bad checksum
    ("12345", None),
])
def test_normalize_isbn(raw, expected):
    assert fallback_service.normalize_isbn(raw) == expected


def test_isbns_in_zotero_field_with_several():
    field = "978-0-19-881874-8 (hbk) 0198818742; 9781787355774"
    assert fallback_service.isbns_in(field) == ["9780198818748", "9781787355774"]


@pytest.mark.parametrize("ref,expected", [
    ("ISBN 978-0-19-881874-8", ("isbn", "9780198818748")),
    ("9781787355774", ("isbn", "9781787355774")),
    ("0198818742", ("isbn", "9780198818748")),
    ("2501.01234", ("doi", "10.48550/arxiv.2501.01234")),  # still arXiv
    ("ABCD2345", ("zotero", "ABCD2345")),
])
def test_refs_classify_isbn(ref, expected):
    assert refs.classify(ref) == expected


async def test_refs_resolve_isbn_to_isbn_key():
    resolved = await refs.resolve("ISBN 978-1-78735-577-4")
    assert resolved.doi == "isbn:9781787355774" and resolved.via == "isbn"


# ---------------------------------------------------------------------------
# Mapping DB lookup and choice
# ---------------------------------------------------------------------------

M_PDF, M_EPUB, M_BAD, M_OTHER = "a" * 32, "b" * 32, "c" * 32, "d" * 32


async def test_lookup_returns_all_candidates_decoded(fb):
    _make_db(fb, [
        ("isbn", "9780198818748", M_PDF, "pdf", 5_000_000, BOOK, "Smith, Jane", 0),
        ("isbn", "9780198818748", M_EPUB, "epub", 900_000, BOOK, "Smith, Jane", 0),
        ("doi", "10.1000/xyz", M_PDF, "pdf", 5_000_000, BOOK, "Smith, Jane", 0),
    ])
    found = await fallback_service.lookup("0-19-881874-2")
    assert found.kind == "isbn" and found.normalized_identifier == "9780198818748"
    assert found.candidate_count == 2
    first = found.files[0]
    assert len(first["md5"]) == 32 and first["languages"] == ["en"] and first["collections"] == ["lib"]
    assert first["listed_for_download"] is True and first["has_problems"] is False
    assert (await fallback_service.lookup("ISBN 9780198818748", format="epub")).files[0]["md5"] == M_EPUB
    assert (await fallback_service.lookup("doi:10.1000/XYZ")).candidate_count == 1


async def test_lookup_reports_bad_identifier_and_missing_db(fb):
    assert "not a valid" in (await fallback_service.lookup("978-0-19-881874-9", "isbn")).error
    assert "not configured" in (await fallback_service.lookup("10.1000/x")).error


def test_rank_prefers_matching_title_then_clean_machine_readable_format():
    def f(md5, fmt, title, problems=False, size=1_000_000):
        return {"md5": md5, "format": fmt, "title": title, "has_problems": problems,
                "listed_for_download": True, "listed_as_paper": False, "size_bytes": size}
    files = [
        f("1", "pdf", BOOK),
        f("2", "epub", "A completely different book about cooking"),
        f("3", "epub", BOOK, problems=True),
        f("4", "epub", BOOK + ": A Comparative Study"),
        f("5", "djvu", BOOK),
        f("6", "pdf", BOOK, size=2000),
    ]
    order = [x["md5"] for x in fallback_service.rank(files, BOOK, ["epub", "pdf"])]
    assert order == ["4", "1", "3", "2"]  # djvu and a 2 KB stub are never tried


# ---------------------------------------------------------------------------
# Fallback URLs
# ---------------------------------------------------------------------------

async def test_request_link_fails_over_to_next_url(fb, monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "one.test":
            raise httpx.ConnectError("down")
        assert request.url.path == "/dyn/api/fast_download.json"
        assert request.url.params["key"] == "SECRETKEY123"
        return httpx.Response(200, json={"download_url": "https://files.test/x", "error": None})

    _transport(monkeypatch, handler)
    link, reason = await fallback_service.request_link(M_PDF)
    assert link == "https://files.test/x" and reason == ""
    assert seen == ["one.test", "two.test"]
    # The working URL is remembered and asked first next time.
    seen.clear()
    await fallback_service.request_link(M_PDF)
    assert seen == ["two.test"]


async def test_json_refusal_is_final_and_key_never_leaks(fb, monkeypatch):
    def handler(request):
        return httpx.Response(403, json={"download_url": None,
                                         "error": "Invalid key SECRETKEY123 for this account"})

    _transport(monkeypatch, handler)
    link, reason = await fallback_service.request_link(M_PDF)
    assert link is None and "Invalid key" in reason and "SECRETKEY123" not in reason
    assert fetch._fallback_stop(reason)


def test_httpx_log_lines_are_redacted(fb):
    import logging
    record = logging.LogRecord("httpx", logging.INFO, "", 0, 'HTTP Request: %s %s', (
        "GET", "https://one.test/dyn/api/fast_download.json?md5=aa&key=SECRETKEY123"), None)
    fallback_service._RedactKey().filter(record)
    assert "SECRETKEY123" not in record.getMessage()


async def test_download_verifies_md5_and_reuses_file(fb, monkeypatch):
    good = b"%PDF-1.4 " + b"x" * 20000
    md5 = _md5(good)
    payload = {"body": good}

    def handler(request):
        if request.url.host in ("one.test", "two.test"):
            return httpx.Response(200, json={"download_url": "https://files.test/f"})
        return httpx.Response(200, content=payload["body"])

    _transport(monkeypatch, handler)
    path, kind, _ = await fallback_service.download(md5)
    assert kind == "pdf" and path.name == f"fallback-{md5}.pdf" and path.read_bytes() == good
    calls = []
    _transport(monkeypatch, lambda r: calls.append(r) or httpx.Response(500))
    assert (await fallback_service.download(md5))[2] == "already downloaded" and not calls

    # A file that does not hash to what was asked for is discarded.
    payload["body"] = b"%PDF-1.4 tampered" + b"y" * 20000
    _transport(monkeypatch, handler)
    path, kind, detail = await fallback_service.download("e" * 32)
    assert path is None and "MD5" in detail
    assert not list(fb.parent.glob("fallback-eeee*"))


# ---------------------------------------------------------------------------
# Fetch pipeline
# ---------------------------------------------------------------------------

def _book_text(title=BOOK, author="Jane Smith"):
    return f"{title}\n{author}\nOxford University Press\n\nContents\n1 Introduction\n{BODY}"


def _fake_download(cache_dir, by_md5):
    async def download(md5):
        if md5 not in by_md5:
            return None, None, "Fallback URL 1: Invalid md5"
        path = cache_dir / f"fallback-{md5}.pdf"
        path.write_bytes(b"%PDF-1.4 " + md5.encode())
        return path, "pdf", "PDF (20 KB)"
    return download


def _extract_by_file(texts):
    async def extract(path, *args, **kwargs):
        md5 = path.stem.removeprefix("fallback-")
        return {"text": texts[md5], "sections": [], "section_detection": "text_heuristic",
                "metadata": {"title": "", "pages": 300}, "pages": 300}
    return extract


async def test_isbn_fetch_uses_library_first(fb, monkeypatch):
    item = type("Item", (), {"key": "ABCD2345", "title": BOOK, "creators": []})()
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(return_value=item))
    inner = AsyncMock(return_value=fetch.FetchedArticle(doi="zotero:ABCD2345", text="book", source="zotero_local"))
    monkeypatch.setattr(fetch, "_fetch_article", inner)
    result = await fetch._fetch_by_isbn("9780198818748", "sections", None, None, None, None, False)
    assert result.source == "zotero_local" and result.metadata["isbn"] == "9780198818748"
    assert inner.call_args.args[0].zotero_key == "ABCD2345"


async def test_isbn_with_book_doi_tries_open_copies_first(fb, monkeypatch):
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(return_value=None))
    monkeypatch.setattr(apis, "crossref_isbn_record", AsyncMock(return_value={
        "title": BOOK, "authors": ["Smith"], "doi": "10.14324/111.9781787355774"}))
    inner = AsyncMock(return_value=fetch.FetchedArticle(doi="10.14324/111.9781787355774", text="t",
                                                        source="openalex (direct)"))
    monkeypatch.setattr(fetch, "_fetch_article", inner)
    result = await fetch._fetch_by_isbn("9781787355774", "sections", None, None, None, None, False)
    assert inner.call_args.args[0].doi == "10.14324/111.9781787355774"
    assert result.metadata["resolved_via"] == "isbn → doi"


async def test_isbn_fetch_downloads_best_copy_and_gates_it(fb, monkeypatch):
    _make_db(fb, [
        ("isbn", "9780198818748", M_OTHER, "pdf", 4_000_000, "Cooking for Beginners", "Chef", 0),
        ("isbn", "9780198818748", M_PDF, "pdf", 5_000_000, BOOK, "Smith, Jane", 0),
    ])
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(return_value=None))
    monkeypatch.setattr(apis, "crossref_isbn_record", AsyncMock(return_value={
        "title": BOOK, "authors": ["Smith"], "doi": ""}))
    monkeypatch.setattr(fallback_service, "download", _fake_download(fb.parent, {M_PDF: 1, M_OTHER: 1}))
    monkeypatch.setattr(fetch.pdf_work, "extract", _extract_by_file({
        M_PDF: _book_text(), M_OTHER: _book_text("Cooking for Beginners", "Chef")}))
    enqueue = AsyncMock()
    monkeypatch.setattr(fetch.zotero_import, "enqueue_zotero_import", enqueue)
    result = await fetch.fetch_article(ArticleId(isbn="978-0-19-881874-8"))
    assert not result.error, result.error
    assert result.doi == "isbn:9780198818748" and result.source == "fallback (pdf)"
    cached = text_cache.get_cached("isbn:9780198818748")
    assert cached.metadata["fallback_md5"] == M_PDF
    assert cached.metadata["identity"]["status"] == identity.PASS
    # The second call is served from the cache under the ISBN key.
    monkeypatch.setattr(fallback_service, "download", AsyncMock(side_effect=AssertionError))
    again = await fetch.fetch_article(ArticleId(doi="isbn:9780198818748"))
    assert again.source == "fallback (pdf)"


async def test_wrong_file_is_rejected_and_next_tried(fb, monkeypatch):
    _make_db(fb, [
        ("isbn", "9780198818748", M_OTHER, "pdf", 4_000_000, BOOK, "Smith, Jane", 0),
        ("isbn", "9780198818748", M_PDF, "pdf", 5_000_000, BOOK, "Smith, Jane", 0),
    ])
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(return_value=None))
    monkeypatch.setattr(apis, "crossref_isbn_record", AsyncMock(return_value={
        "title": BOOK, "authors": ["Smith"], "doi": ""}))
    monkeypatch.setattr(fallback_service, "download", _fake_download(fb.parent, {M_PDF: 1, M_OTHER: 1}))
    monkeypatch.setattr(fetch.pdf_work, "extract", _extract_by_file({
        M_OTHER: _book_text("Cooking for Beginners", "Chef"), M_PDF: _book_text()}))
    result = await fetch.fetch_article(ArticleId(isbn="9780198818748"))
    assert not result.error
    assert result.metadata["fallback_md5"] == M_PDF
    assert result.rejected_sources and "Cooking" in result.rejected_sources[0]["found_title"]
    assert not (fb.parent / f"fallback-{M_OTHER}.pdf").exists()


async def test_key_refusal_stops_further_downloads(fb, monkeypatch):
    _make_db(fb, [
        ("isbn", "9780198818748", M_OTHER, "pdf", 4_000_000, BOOK, "Smith", 0),
        ("isbn", "9780198818748", M_PDF, "pdf", 5_000_000, BOOK, "Smith", 0),
    ])
    monkeypatch.setattr(zotero_sqlite, "search_by_isbn", AsyncMock(return_value=None))
    monkeypatch.setattr(apis, "crossref_isbn_record", AsyncMock(return_value=None))
    download = AsyncMock(return_value=(None, None, "Fallback URL 1: No downloads left for this key"))
    monkeypatch.setattr(fallback_service, "download", download)
    result = await fetch.fetch_article(ArticleId(isbn="9780198818748"))
    assert result.error and "No downloads left" in result.error
    assert download.await_count == 1
    assert result.browser_acquisition is None


async def test_chapter_doi_falls_back_to_whole_volume(fb, monkeypatch):
    _make_db(fb, [("isbn", "9780198818748", M_PDF, "pdf", 5_000_000, BOOK, "Smith, Jane", 0)])
    monkeypatch.setattr(apis, "crossref_work", AsyncMock(return_value={
        "type": "book-chapter", "ISBN": ["978-0-19-881874-8"], "title": ["Chapter Three: Audits"],
        "container-title": [BOOK]}))
    monkeypatch.setattr(apis, "crossref_isbn_record", AsyncMock(return_value={
        "title": BOOK, "authors": ["Smith"], "doi": "10.1093/oso/9780198818748.001.0001"}))
    monkeypatch.setattr(fallback_service, "download", _fake_download(fb.parent, {M_PDF: 1}))
    # The book's copyright page declares the book's DOI, not the chapter's.
    text = _book_text().replace("Contents", "DOI: 10.1093/oso/9780198818748.001.0001\nContents")
    monkeypatch.setattr(fetch.pdf_work, "extract", _extract_by_file({M_PDF: text}))
    token = fetch._ctx.set(fetch._FetchContext())
    try:
        fetch._set_expected({"title": "Chapter Three: Audits", "authors": ["Jones"]})
        cands = await fetch._fallback_candidates("10.1093/oso/9780198818748.003.0003", {})
        result = await fetch._fallback_tier(cands, "10.1093/oso/9780198818748.003.0003",
                                            None, "sections", None, None, None)
        outer_title = fetch._current_ctx().expected["title"]
    finally:
        fetch._ctx.reset(token)
    assert result is not None and result.doi == "isbn:9780198818748"
    assert any(w.startswith("whole_volume") for w in result.content_warnings)
    assert result.metadata["part_doi"] == "10.1093/oso/9780198818748.003.0003"
    assert outer_title == "Chapter Three: Audits"  # the request's own record is restored
    assert text_cache.get_cached("10.1093/oso/9780198818748.003.0003") is None


def test_expected_to_fail_rule(monkeypatch):
    monkeypatch.setattr(fetch.config, "fallback_early", True)
    monkeypatch.setattr(fetch.config, "gost_proxy_url", "http://proxy:8080")
    assert fetch._fallback_expected_to_fail("10.1/x", [], True, "book")
    assert not fetch._fallback_expected_to_fail("10.1/x", [], True, "journal-article")
    assert fetch._fallback_expected_to_fail("10.1/x", [], False, "journal-article")
    assert not fetch._fallback_expected_to_fail("10.1/x", [{"url": "u"}], False, "book")  # open copy first
    assert not fetch._fallback_expected_to_fail("10.2139/ssrn.1", [], False, None)
    monkeypatch.setattr(fetch.config, "fallback_early", False)
    assert not fetch._fallback_expected_to_fail("10.1/x", [], False, "book")


def test_fallback_files_are_not_auto_imported(monkeypatch):
    monkeypatch.setattr(zotero_import.config, "auto_import_to_zotero", True)
    monkeypatch.setattr(zotero_import.config, "fallback_auto_import", False)
    recorded = []
    monkeypatch.setattr(zotero_import, "_record_attempt", lambda *a, **k: recorded.append(a))
    article = text_cache.CachedArticle(doi="10.1000/x", text="t", source="fallback (pdf)", sections=[],
                                       metadata={"identity": {"status": "pass"}})
    zotero_import.enqueue_zotero_import("10.1000/x", None, article)
    assert not recorded


# ---------------------------------------------------------------------------
# ISBNs in search results
# ---------------------------------------------------------------------------

def test_primo_isbns_and_types():
    assert apis._primo_isbns({"isbn": ["9780198818748", "0198818742"], "eisbn": ["9781787355774"]}) == [
        "9780198818748", "9781787355774"]
    assert apis._PRIMO_TYPES["book_chapter"] == "book-chapter"


async def test_add_isbns_fills_book_like_hits_only(monkeypatch):
    monkeypatch.setattr(apis, "crossref_work", AsyncMock(return_value={
        "type": "book-chapter", "ISBN": ["978-0-19-881874-8"], "container-title": [BOOK]}))
    chapter = SearchHit(title="Ch", doi="10.1/ch", work_type="book-chapter")
    article = SearchHit(title="Art", doi="10.1/art", work_type="journal-article")
    await add_isbns([chapter, article])
    assert chapter.isbns == ["9780198818748"] and chapter.container_title == BOOK
    assert article.isbns == []
