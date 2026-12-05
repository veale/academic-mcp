"""Hand an unavailable article to the user, who saves it with Zotero Connector.

The server cannot drive the assistant's browser, and the user's own browser
already holds their institutional sign-in and the Connector. So the server
hands over a link and steps, the user saves the article into their library,
and Zotero sync makes it visible on their desktop at once. Called again, the
handoff reads the PDF back from the synced library through the Web API.

The user's save is the only library write: the server never creates a parent
item here, so no duplicate is made. The PDF still passes the identity check
before its text is cached under the DOI.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from . import zotero
from .config import config
from .zotero import zot_config

logger = logging.getLogger(__name__)

SOURCE = "zotero_handoff_pdf"


def _links(doi: str, url: str | None) -> dict:
    article = url or f"https://doi.org/{doi}"
    links = {"article": article}
    # An EZproxy-style prefix such as https://libproxy.example.ac.uk/login?
    prefix = os.getenv("LIBRARY_PROXY_URL", "").strip()
    if prefix:
        # EZproxy takes url= literally, as everything to the end of the link;
        # a percent-encoded value there is not decoded (that is qurl=), so
        # EZproxy sees no valid address and shows its database menu instead.
        if not prefix.endswith(("?", "&")):
            prefix += "&" if "?" in prefix else "?"
        links["via_library_proxy"] = f"{prefix}url={article}"
    return links


def _library_label() -> str:
    if zot_config.library_type == "group" and zot_config.group_id:
        return f"the group library {zot_config.group_id}"
    return "My Library"


def _select_link(key: str) -> str:
    if zot_config.library_type == "group" and zot_config.group_id:
        return f"zotero://select/groups/{zot_config.group_id}/items/{key}"
    return f"zotero://select/library/items/{key}"


async def _matching_items(doi: str) -> list[dict]:
    """Every top-level item in the target library carrying *doi*, read live.

    The Web API quick search ignores DOI fields. Seed from the synced mirror,
    then scan items changed since that snapshot, which includes a save made
    minutes ago. Without a mirror this is a full paginated scan.
    """
    from .zotero_import import _mirror_doi_state

    key, version = await asyncio.to_thread(_mirror_doi_state, doi)
    found: dict[str, dict] = {}

    def keep(data: dict):
        if not data.get("deleted") and zotero._normalize_doi(data.get("DOI", "")) == doi:
            found[data["key"]] = data

    if key:
        response = await zotero._web_api_get(f"/items/{key}", {"format": "json"})
        if response is not None:
            keep(response.json().get("data") or {})
    start = 0
    while True:
        response = await zotero._web_api_get("/items/top", {
            "since": str(version), "start": str(start), "limit": "100", "format": "json",
        })
        if response is None:
            raise RuntimeError("Could not read the Zotero library through the Web API")
        items = response.json()
        for item in items:
            keep(item.get("data") or {})
        if len(items) < 100:
            return sorted(found.values(), key=lambda d: d.get("dateAdded", ""), reverse=True)
        start += len(items)


async def _pdf_attachments(item_key: str) -> list[dict]:
    response = await zotero._web_api_get(f"/items/{item_key}/children", {"format": "json"})
    if response is None:
        return []
    attachments = [
        child.get("data") or {} for child in response.json()
        if (child.get("data") or {}).get("contentType") == "application/pdf"
        and not (child.get("data") or {}).get("deleted")
        and (child.get("data") or {}).get("linkMode") in ("imported_file", "imported_url")
    ]
    return sorted(attachments, key=lambda d: d.get("dateAdded", ""), reverse=True)


async def _download(attachment: dict) -> Path | None:
    """The attachment's file, or None while Zotero is still uploading it."""
    from . import zotero_webdav

    key = attachment["key"]
    if zotero_webdav.enabled():
        if not await zotero_webdav.has_file(key, attachment):
            return None
        return await zotero.get_pdf_from_webdav(key)
    if not attachment.get("md5"):
        return None
    return await zotero.get_pdf_from_web_api(key, zot_config.library_prefix)


async def _read(path: Path, doi: str, item: dict, attachment: dict) -> dict:
    """Extract, check identity, and cache the PDF's text under the DOI."""
    from . import content_extractor, identity, pdf_work, text_cache
    from .core.fetch import _expected_for

    result = await pdf_work.extract(path, config.use_pymupdf4llm)
    text = result.get("text") or ""
    if len(text.split()) < 30:
        return {"ok": False, "reason": "unreadable",
                "message": f"The PDF in Zotero item {item['key']} has no usable text"
                           + (f" (OCR failed: {result['ocr_error']})" if result.get("ocr_error") else "")}
    expected = await _expected_for(doi)
    title = expected.get("title") or item.get("title") or ""
    authors = expected.get("authors") or [
        c.get("lastName") or c.get("name") or "" for c in item.get("creators") or []]
    check = identity.check_identity(
        text, title, authors,
        pdf_title=str((result.get("metadata") or {}).get("title") or ""), expected_doi=doi,
    )
    if check.rejected:
        return {"ok": False, "reason": "mismatch",
                "message": f"The PDF in Zotero item {item['key']} (attachment {attachment['key']}) appears to be "
                           f"'{check.found_title or 'a different document'}', not '{title}' ({check.reason}). "
                           "It was not used. Ask the user to check that attachment."}
    warnings = identity.assess_content(text, pages=result.get("pages"))
    if result.get("ocr"):
        warnings.append(f"ocr_text: recognised {result.get('ocr_pages')} of {result.get('pages')} pages; "
                        "text may contain recognition errors")
    metadata = {
        **{k: v for k, v in expected.items() if v},
        "identity_version": 2, "identity": check.to_dict(), "content_warnings": warnings,
        "zotero_key": item["key"], "attachment_key": attachment["key"],
        "pages": result.get("pages"), "full_extraction": True,
        "ocr_checked": not result.get("ocr_error"), "ocr_version": 2, "desktop_handoff": True,
    }
    if result.get("ocr"):
        metadata["ocr"] = True
    cached = text_cache.put_cached(
        doi, text, SOURCE,
        result.get("sections") or content_extractor.detect_sections_from_text(text),
        section_detection=result.get("section_detection", "pdf_font_analysis"),
        metadata=metadata, pdf_path=str(path),
    )
    return {"ok": True, "word_count": cached.word_count, "identity": check.status,
            "identity_reason": check.reason, "content_warnings": warnings}


async def handoff(doi: str | None, url: str | None = None) -> dict:
    """Read the user's Zotero save back, or tell them how to make it."""
    doi = zotero._normalize_doi(doi or "")
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise ValueError("A handoff needs the work's DOI: it is how the saved item is found again")
    if not zot_config.web_api_available:
        return {"state": "unavailable", "doi": doi,
                "message": "Handoff needs the server's Zotero Web API key to read the saved item back."}
    links = _links(doi, url)
    open_link = links.get("via_library_proxy") or links["article"]
    again = (f"When the user says it is saved, call browser_acquisition(action='handoff', doi='{doi}') again. "
             "Zotero must sync first: the item usually within a minute of saving, the PDF file shortly after.")
    items = await _matching_items(doi)
    problems: list[str] = []
    mismatch = False
    waiting_for_file = False
    for item in items:
        for attachment in await _pdf_attachments(item["key"]):
            try:
                path = await _download(attachment)
            except Exception as exc:
                logger.warning("Handoff download of %s failed: %s", attachment.get("key"), exc)
                problems.append(f"Could not download attachment {attachment['key']}: {str(exc)[:200]}")
                continue
            if path is None:
                waiting_for_file = True
                problems.append(f"The PDF of Zotero item {item['key']} has not finished syncing")
                continue
            outcome = await _read(path, doi, item, attachment)
            if outcome.pop("ok"):
                result = {
                    "state": "ready", "doi": doi, "zotero_item": item["key"],
                    "zotero_link": _select_link(item["key"]), **outcome,
                    "message": "The PDF saved in the user's Zotero library is readable now: repeat fetch_fulltext.",
                }
                if len(items) > 1:
                    result["duplicates"] = [i["key"] for i in items]
                    result["message"] += (f" {len(items)} Zotero items share this DOI; "
                                          "the user may want to merge them in Zotero.")
                return result
            mismatch = mismatch or outcome["reason"] == "mismatch"
            problems.append(outcome["message"])

    result = {"doi": doi, "links": links, "problems": problems}
    if items:
        key = items[0]["key"]
        result["zotero_item"] = key
        result["zotero_link"] = _select_link(key)
    if waiting_for_file and not mismatch:
        result.update(state="syncing", message="The item is in Zotero but its PDF file has not synced yet.",
                      next=again)
        return result
    if items:
        # Connector would create a second parent: attach to the existing one.
        result.update(
            state="mismatch" if mismatch else "waiting",
            user_steps=[
                f"Open {open_link} in your own browser, signed in through your institution, and download the PDF.",
                f"In Zotero, select the existing item ({_select_link(key)}) and drag the PDF onto it, "
                "or right-click it and choose Find Full Text.",
                "Do not save it with Zotero Connector: the item already exists, and Connector would create a duplicate.",
            ],
            message=("The work is already in the user's Zotero library"
                     + (" but its PDF is not the work." if mismatch else " without a readable PDF.")),
        )
    else:
        result.update(
            state="waiting",
            user_steps=[
                f"Open {open_link} in your own browser, signed in through your institution.",
                "Click the Zotero Connector button in the toolbar (or press Cmd+Shift+S on a Mac, Ctrl+Shift+S "
                f"elsewhere) and save into {_library_label()}. Check the saved item has a PDF attached.",
                "Let Zotero sync (automatic if auto-sync is on).",
            ],
            message="The work is not yet in the user's Zotero library.",
        )
    result["next"] = again
    result["assistant_guidance"] = (
        "Show the user these steps and the link. If you control a browser that runs in the user's own signed-in "
        "browser profile with Zotero Connector installed, you may open the link there for them, but the Connector "
        "save is a toolbar action you may not be able to trigger: ask the user to click it. Do not use a cloud or "
        "sandboxed browser for this, and never enter credentials for the user."
    )
    return result
