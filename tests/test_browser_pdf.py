"""Subscription PDFs through a proxied browser session, and Scrapling busy retries."""

from __future__ import annotations

import base64
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import pdf_fetcher, scrapling_client  # noqa: E402
from academic_mcp.config import config  # noqa: E402

PDF = b"%PDF-1.4 test"


def _res(payload=None, error: str = ""):
    text = error or json.dumps(payload or {})
    return SimpleNamespace(is_error=bool(error), content=[SimpleNamespace(text=text)], structured_content=None)


class FakeSession:
    """Scripted browser: maps (url, lean) loads to what the in-page fetch then sees."""

    def __init__(self, pages: dict, page_link: str | None = None):
        self.pages, self.page_link, self.calls, self.current = pages, page_link, [], None

    async def call_tool(self, name, args):
        self.calls.append((name, dict(args)))
        if name == "browser_fetch":
            self.current = (args["url"], args.get("disable_resources"))
            return _res({"status": 200})
        if name == "browser_evaluate":
            if "pdfft" in args["expression"]:
                return _res({"next": self.page_link})
            got = self.pages.get(self.current, {"status": 200, "type": "text/html", "pdf": False})
            return _res(got)
        return _res({})


def _pdf_result():
    return {"status": 200, "type": "application/pdf", "pdf": True, "b64": base64.b64encode(PDF).decode()}


@pytest.fixture
def browser(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "use_stealth_browser", True)
    monkeypatch.setattr(config, "scrapling_mcp_url", "http://scrapling.example/mcp")
    monkeypatch.setattr(config, "gost_proxy_url", "socks5://proxy.example:1080")
    monkeypatch.setattr(pdf_fetcher, "_save_bytes_to_cache", lambda url, raw: tmp_path / "x.pdf")
    holder = {}

    def install(session):
        holder["s"] = session

        @asynccontextmanager
        async def fake_session(**kw):
            yield session

        monkeypatch.setattr(scrapling_client, "scrapling_session", fake_session)
        return session

    return install


async def test_lean_load_gets_pdf_through_proxy(browser, tmp_path):
    url = "https://link.springer.com/content/pdf/x.pdf"
    s = browser(FakeSession({(url, True): _pdf_result()}))
    assert await pdf_fetcher.fetch_pdf_in_browser(url) == tmp_path / "x.pdf"
    opened = [a for n, a in s.calls if n == "open_session"][0]
    assert opened["proxy"] == "socks5://proxy.example:1080"
    assert ("close_session", {"session_id": opened["session_id"]}) in s.calls


async def test_challenge_is_retried_with_full_resources(browser, tmp_path):
    url = "https://www.tandfonline.com/doi/pdf/x"
    s = browser(FakeSession({(url, True): {"status": 403, "type": "text/html", "pdf": False},
                             (url, False): _pdf_result()}))
    assert await pdf_fetcher.fetch_pdf_in_browser(url) == tmp_path / "x.pdf"
    loads = [(a["url"], a["disable_resources"]) for n, a in s.calls if n == "browser_fetch"]
    assert loads == [(url, True), (url, False)]


async def test_article_page_pdf_link_is_followed(browser, tmp_path):
    url = "https://www.sciencedirect.com/science/article/pii/S1/pdfft?md5=old&pid=1"
    fresh = "https://www.sciencedirect.com/science/article/pii/S1/pdfft?md5=new&pid=1"
    s = browser(FakeSession({(fresh, True): _pdf_result()}, page_link=fresh))
    assert await pdf_fetcher.fetch_pdf_in_browser(url) == tmp_path / "x.pdf"
    loads = [a["url"] for n, a in s.calls if n == "browser_fetch"]
    assert loads == [url, fresh]


async def test_gives_up_after_three_loads(browser):
    url = "https://example.org/paper.pdf"
    s = browser(FakeSession({}, page_link="https://example.org/other.pdf"))
    assert await pdf_fetcher.fetch_pdf_in_browser(url) is None
    assert len([1 for n, _ in s.calls if n == "browser_fetch"]) == 3


async def test_fetch_pdf_url_order(monkeypatch, tmp_path):
    order = []

    async def direct(url):
        order.append("direct")

    async def proxied(url):
        order.append("proxied")

    async def browser(url, use_proxy=True):
        order.append(("browser", use_proxy))
        return tmp_path / "x.pdf"

    monkeypatch.setattr(pdf_fetcher, "fetch_direct", direct)
    monkeypatch.setattr(pdf_fetcher, "fetch_proxied", proxied)
    monkeypatch.setattr(pdf_fetcher, "fetch_pdf_in_browser", browser)
    assert await pdf_fetcher.fetch_pdf_url("https://x/y.pdf", use_proxy=True) == (tmp_path / "x.pdf", "browser")
    assert order == ["direct", "proxied", ("browser", True)]


def test_pdf_link_ampersands_are_decoded():
    html = '<a href="/science/article/pii/S1/pdfft?md5=abc&amp;pid=1-s2.0-S1-main.pdf">View PDF</a>'
    link = pdf_fetcher._extract_pdf_link_from_html(html, "https://www.sciencedirect.com/science/article/pii/S1")
    assert link == "https://www.sciencedirect.com/science/article/pii/S1/pdfft?md5=abc&pid=1-s2.0-S1-main.pdf"


async def test_busy_browser_is_retried(monkeypatch):
    monkeypatch.setattr(scrapling_client, "_BUSY_DELAYS", (0, 0))
    results = [_res(error="Scrapling is busy with another browser operation; retry this request shortly"),
               _res({"ok": True})]

    class S:
        async def call_tool(self, name, args):
            return results.pop(0)

    out = await scrapling_client.call_tool(S(), "browser_fetch_once", {})
    assert not out.is_error and not results
