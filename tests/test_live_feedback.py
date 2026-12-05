"""Regressions from the Asahi feedback inbox reviewed on 2026-12-05."""
from unittest.mock import AsyncMock

import httpx
import pytest

from academic_mcp import identity, pdf_work, pdf_extractor, text_cache, zotero_import, zotero
from academic_mcp.core import fetch, zotero_save
from academic_mcp.core.types import ArticleId


@pytest.mark.parametrize("kwargs", [{"pdf_title": "Current Legal Problems 1952"}, {}])
def test_different_review_doi_overrules_shared_title(kwargs):
    text = ("Current Legal Problems 1952\nThe Cambridge Law Journal\n" +
            "A discussion of the reviewed book. " * 50 +
            "\nhttps://doi.org/10.1017/S0008197300006632 Published online by Cambridge University Press")
    check = identity.check_identity(text, "Current Legal Problems 1952",
                                    expected_doi="10.2307/837500", **kwargs)
    assert check.status == identity.MISMATCH
    assert "different DOI" in check.reason


def test_reference_doi_does_not_overrule_title():
    text = "Current Legal Problems 1952\n" + "The review discusses legal research. " * 20
    text += "\nReferences\nhttps://doi.org/10.1017/S0008197300006632"
    assert identity.check_identity(text, "Current Legal Problems 1952",
                                   expected_doi="10.2307/837500").status == identity.PASS


def test_declared_page_doi_overrules_title():
    assert identity.check_identity("Body text " * 20, "Current Legal Problems 1952",
                                   page_title="Current Legal Problems 1952",
                                   page_doi="10.1017/wrong", expected_doi="10.2307/837500").rejected


async def test_previously_verified_wrong_review_cache_is_rechecked(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch.config, "pdf_cache_dir", tmp_path)
    doi = "10.2307/837500"
    title = "Current Legal Problems 1952"
    cached = text_cache.put_cached(doi, title + "\nhttps://doi.org/10.1017/S0008197300006632 Published online by Cambridge University Press",
                                  "web_search (brave)", sections=[], metadata={
                                      "pdf_title": title, "identity": {"status": "pass"}})
    monkeypatch.setattr(fetch, "_expected_for", AsyncMock(return_value={"title": title}))
    monkeypatch.setattr(fetch, "_published_titles", AsyncMock(return_value=[]))
    assert await fetch._revalidate_cached(cached, doi, None) is None
    assert text_cache.get_cached(doi) is None


@pytest.mark.parametrize("work_type,venue_field", [
    ("conferencePaper", "proceedingsTitle"), ("journalArticle", "publicationTitle"),
    ("proceedings-article", "proceedingsTitle"), ("article", "publicationTitle"),
])
async def test_save_no_doi_preserves_type_and_venue(work_type, venue_field, monkeypatch):
    create = AsyncMock(return_value=("ABCD1234", "", 200))
    monkeypatch.setattr(zotero_import, "_create_zotero_item", create)
    result = await zotero_save._save_one({"title": "Dark Patterns in Games", "venue": "FDG", "work_type": work_type})
    assert result.status == "saved"
    payload = create.call_args.args[0]
    assert payload[venue_field] == "FDG"
    assert "DOI" not in payload
    assert payload["itemType"] != "document"


def test_document_venue_uses_extra_instead_of_invalid_fields():
    item = zotero_import._build_zotero_item("", "document", None, {"title": "Paper", "venue": "Archive"})
    assert item["extra"] == "Published in: Archive"
    assert "publicationTitle" not in item
    assert "publisher" not in item
    assert not item.get("url")  # not a bare "https://doi.org/"


async def test_arxiv_doi_save_falls_back_to_datacite(monkeypatch):
    urls = []
    def respond(request):
        urls.append(str(request.url))
        if request.url.host == "api.crossref.org":
            return httpx.Response(404)
        return httpx.Response(200, json={"data": {"attributes": {
            "titles": [{"title": "The Paper"}], "publicationYear": 2017,
            "creators": [{"givenName": "A", "familyName": "Researcher"}],
            "types": {"resourceTypeGeneral": "Text"}, "url": "https://arxiv.org/abs/1702.06820"}}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        from academic_mcp import http_client
        monkeypatch.setattr(http_client, "get_client", lambda: client)
        monkeypatch.setattr(zotero_import, "_doi_exists_in_zotero", AsyncMock(return_value=None))
        create = AsyncMock(return_value=("ABCD1234", "", 200))
        monkeypatch.setattr(zotero_import, "_create_zotero_item", create)
        result = await zotero_save._save_one({"doi": "10.48550/arXiv.1702.06820"})
    assert result.status == "saved"
    payload = create.call_args.args[0]
    assert payload["itemType"] == "preprint"
    assert payload["title"] == "The Paper"
    assert payload["repository"] == "arXiv"
    assert payload["creators"][0]["lastName"] == "Researcher"
    assert len(urls) == 2


async def test_save_accepts_web_api_without_desktop(monkeypatch):
    monkeypatch.setattr(zotero.zot_config, "local_enabled", False)
    monkeypatch.setattr(zotero.zot_config, "api_key", "test")
    monkeypatch.setattr(zotero.zot_config, "user_id", "123")
    monkeypatch.setattr(zotero_import, "_create_zotero_item", AsyncMock(return_value=("ABCD1234", "", 200)))
    monkeypatch.setattr(zotero, "invalidate_doi_index", lambda: None)
    result = await zotero_save.save_items([{"title": "A Paper"}])
    assert result.saved == 1


def test_jstor_cover_sheet_triggers_ocr_even_for_short_pdf():
    text = "JSTOR is a not-for-profit service. " + "Cover sheet text. " * 65
    assert 200 <= len(text.split()) < 400
    assert pdf_work.needs_ocr({"text": text, "pages": 3})


async def test_page_range_can_use_ocr(monkeypatch, tmp_path):
    # Call production orchestration; conftest substitutes extract for other tests.
    from tests.test_pdf_work import process_extract
    run = AsyncMock(side_effect=[{"text": "JSTOR footer"}, {
        "text": "Recognised review text " * 100, "ocr": True, "ocr_pages": 2}])
    monkeypatch.setattr(pdf_work, "_run", run)
    monkeypatch.setattr(pdf_extractor, "ocr_available", lambda: True)
    result = await process_extract(tmp_path / "scan.pdf", False, "2-3")
    assert result["ocr"]
    assert run.call_args.args[2:4] == ("2-3", "ocr")


async def test_cached_path_backfill_queues_pdf_for_import(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(fetch.config, "use_pymupdf4llm", False)
    doi = "10.1234/cached"
    pdf = tmp_path / "cached.pdf"
    pdf.write_bytes(b"%PDF-test")
    text_cache.put_cached(doi, "Paper text " * 100, "unpaywall", sections=[],
                          metadata={"identity_version": 2, "identity": {"status": "pass"}})
    monkeypatch.setattr(fetch, "_backfill_zotero_pdf_path", AsyncMock(return_value=str(pdf)))
    # Production enqueue is synchronous.
    from unittest.mock import Mock
    enqueue = Mock()
    monkeypatch.setattr(zotero_import, "enqueue_zotero_import", enqueue)
    await fetch._fetch_article(ArticleId(doi=doi), mode="preview")
    assert enqueue.call_args.args[1] == pdf


async def test_zotero_cover_sheet_uses_pdf_pipeline_on_first_fetch(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from academic_mcp.core.types import FetchedArticle
    monkeypatch.setattr(fetch.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(fetch.config, "use_pymupdf4llm", False)
    doi = "10.2307/40198000"
    path = tmp_path / "zotero.pdf"
    path.write_bytes(b"%PDF-test")
    cover = "JSTOR is a not-for-profit service. " + "Cover sheet text. " * 65
    monkeypatch.setattr(zotero, "get_paper_from_zotero", AsyncMock(return_value={
        "found": True, "text": cover, "source": "zotero_webdav_pdf", "pdf_path": path,
        "metadata": {"title": "Review of Current Legal Problems, 1953"}}))
    parse = AsyncMock(return_value=FetchedArticle(doi=doi, text="OCR body", source="zotero_webdav_pdf"))
    monkeypatch.setattr(fetch, "_cache_pdf_and_return", parse)
    monkeypatch.setattr(zotero_import, "enqueue_zotero_import", Mock())
    result = await fetch._fetch_article(ArticleId(doi=doi), mode="preview")
    assert result.text == "OCR body"
    parse.assert_awaited_once()


async def test_page_request_on_cached_pdf_uses_range_ocr(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch.config, "pdf_cache_dir", tmp_path)
    doi = "10.1234/cached-scan"
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-test")
    text_cache.put_cached(doi, "JSTOR cover", "zotero_webdav_pdf", sections=[], pdf_path=str(pdf),
                          metadata={"identity_version": 2, "identity": {"status": "pass"}})
    parse = AsyncMock(return_value={"text": "Recognised page body", "ocr": True})
    monkeypatch.setattr(pdf_work, "extract", parse)
    result = await fetch._fetch_article(ArticleId(doi=doi), mode="full", pages="2-3")
    assert result.text == "Recognised page body"
    assert parse.call_args.args[2] == "2-3"
    assert any(w.startswith("ocr_text") for w in result.content_warnings)
    # A page subset must never replace the complete cached document.
    assert text_cache.get_cached(doi).text == "JSTOR cover"


def test_taylor_francis_cover_page_doi_is_read():
    """T&F covers give the article DOI as "To link to this article:" and after a trailing "DOI:"."""
    title = "Netflix recommends: algorithms, film choice, and the history of the taste"
    cover = (
        "Information, Communication & Society\n" + title + "\n"
        "To cite this article: A. Reviewer (2024) " + title + ", Information, Communication & Society, 27:6, 1268-1271, DOI:\n"
        "10.1080/1369118X.2023.2252485\n"
        "To link to this article:  https://doi.org/10.1080/1369118X.2023.2252485\n"
        "https://doi.org/10.1080/1369118X.2023.2252480\n"
        + "Review text about recommendation. " * 40
    )
    check = identity.check_identity(cover, title, expected_doi="10.1080/1369118x.2023.2252485")
    assert check.status == identity.PASS, check.reason
