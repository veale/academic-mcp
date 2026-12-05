"""Handing an article to the user's Zotero Connector and reading it back."""
from unittest.mock import AsyncMock

import pytest

from academic_mcp import desktop_handoff, identity, pdf_work, text_cache, zotero, zotero_import
from academic_mcp.core import fetch

DOI = "10.1234/handoff"
TITLE = "Algorithmic Accountability in Public Administration"
TEXT = TITLE + "\nJane Doe\n" + "The body of the article discusses accountability. " * 80


class Response:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A Web API library whose items and children tests can fill in."""
    monkeypatch.setattr(desktop_handoff.config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(zotero.zot_config, "api_key", "key")
    monkeypatch.setattr(zotero.zot_config, "user_id", "1")
    monkeypatch.setattr(zotero.zot_config, "library_type", "user")
    monkeypatch.setattr(zotero.zot_config, "webdav_url", "")
    monkeypatch.setattr(zotero_import, "_mirror_doi_state", lambda doi: (None, 7))
    state = {"top": [], "children": {}}

    async def web_get(path, params=None):
        if path == "/items/top":
            assert params["since"] == "7"
            return Response([{"data": d} for d in state["top"]])
        if path.endswith("/children"):
            return Response([{"data": d} for d in state["children"].get(path.split("/")[2], [])])
        return None

    monkeypatch.setattr(zotero, "_web_api_get", web_get)
    pdf = tmp_path / "saved.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(zotero, "get_pdf_from_web_api", AsyncMock(return_value=pdf))
    monkeypatch.setattr(fetch, "_expected_for", AsyncMock(return_value={"title": TITLE, "authors": ["Doe"]}))
    monkeypatch.setattr(pdf_work, "extract", AsyncMock(return_value={"text": TEXT, "pages": 3}))
    return state


def parent(key="PARENT01"):
    return {"key": key, "DOI": DOI, "title": TITLE, "dateAdded": "2026-12-05T10:00:00Z"}


def pdf_attachment(key="ATTACH01", md5="abc"):
    return {"key": key, "contentType": "application/pdf", "linkMode": "imported_url", "md5": md5}


async def test_unsaved_work_asks_user_to_save_with_connector(library, monkeypatch):
    monkeypatch.setenv("LIBRARY_PROXY_URL", "https://libproxy.example.ac.uk/login?")
    result = await desktop_handoff.handoff(DOI)
    assert result["state"] == "waiting"
    assert result["links"]["via_library_proxy"].startswith("https://libproxy.example.ac.uk/login?url=https%3A")
    assert any("Connector" in step for step in result["user_steps"])
    assert "handoff" in result["next"]


async def test_saved_pdf_is_read_back_and_cached_as_library_copy(library):
    library["top"].append(parent())
    library["children"]["PARENT01"] = [pdf_attachment()]
    result = await desktop_handoff.handoff("https://doi.org/" + DOI)
    assert result["state"] == "ready"
    assert result["zotero_link"] == "zotero://select/library/items/PARENT01"
    cached = text_cache.get_cached(DOI)
    assert cached.source == desktop_handoff.SOURCE
    assert cached.metadata["identity"]["status"] == identity.PASS
    assert cached.metadata["attachment_key"] == "ATTACH01"
    # A library copy is never re-imported by the auto-import queue.
    assert not zotero_import._is_web_fetched(cached.source)


async def test_existing_item_without_pdf_avoids_a_duplicate_parent(library):
    library["top"].append(parent())
    result = await desktop_handoff.handoff(DOI)
    assert result["state"] == "waiting"
    assert result["zotero_item"] == "PARENT01"
    assert any("duplicate" in step for step in result["user_steps"])


async def test_unsynced_file_reports_syncing(library):
    library["top"].append(parent())
    library["children"]["PARENT01"] = [pdf_attachment(md5=None)]
    result = await desktop_handoff.handoff(DOI)
    assert result["state"] == "syncing"
    assert text_cache.get_cached(DOI) is None


async def test_wrong_pdf_is_not_cached(library, monkeypatch):
    library["top"].append(parent())
    library["children"]["PARENT01"] = [pdf_attachment()]
    monkeypatch.setattr(pdf_work, "extract", AsyncMock(return_value={
        "text": "A Different Paper Entirely\nSomeone Else\n" + "Unrelated words here. " * 80, "pages": 3}))
    result = await desktop_handoff.handoff(DOI)
    assert result["state"] == "mismatch"
    assert "not used" in result["problems"][0]
    assert text_cache.get_cached(DOI) is None


async def test_handoff_requires_a_doi(library):
    with pytest.raises(ValueError, match="DOI"):
        await desktop_handoff.handoff("not a doi")


@pytest.mark.parametrize("declared", ["10.31219/osf.io/abcd", "10.2139/ssrn.123", "10.5281/zenodo.9"])
def test_preprint_with_own_doi_is_another_version_not_a_mismatch(declared):
    text = f"{TITLE}\nJane Doe\nDOI: {declared}\n" + "Body text of the preprint. " * 80
    check = identity.check_identity(text, TITLE, ["Doe"], expected_doi=DOI)
    assert check.status == identity.UNCERTAIN
    assert "another version" in check.reason


def test_preprint_doi_on_a_different_work_is_still_a_mismatch():
    text = "Some Other Preprint\nA Person\nDOI: 10.31219/osf.io/zzzz\n" + "Body text. " * 80
    assert identity.check_identity(text, TITLE, ["Doe"], expected_doi=DOI).rejected


def test_non_preprint_conflicting_doi_is_still_a_mismatch():
    text = f"Reply\ndoi: 10.1000/other.99\n{TITLE}\nJane Doe\n" + "Body text. " * 80
    assert identity.check_identity(text, TITLE, ["Doe"], expected_doi=DOI).rejected
