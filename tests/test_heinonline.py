"""HeinOnline over the institutional proxy: parsing, redirect hops, PDFs."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import heinonline  # noqa: E402
from academic_mcp.config import config  # noqa: E402

# Trimmed from a real results page (December 2026).
RESULT = """
<div class='lucene_search_result_b lucenesearchresult col-md-10 col-xs-10'>
  <div class="search_result_line"><div class='lucene_search_result_url_b'>
    <h2 class="search-result-heading"><a href='Page?public=true&handle=hein.journals/indlj40&div=36&start_page=405&collection=journals&set_as_cursor=0&men_tab=srchresults' class='primary-link'>The Public Sector Equality Duty [article]</a></h2>
  </div>
  <span class="Z3988" title="ctx_ver=Z39.88-2004&amp;rft.genre=article&amp;rft.atitle=The Public Sector Equality Duty&amp;rft.title=Industrial Law Journal&amp;rft.date=2011&amp;rft.volume=40&amp;rft.spage=405&amp;rft.au=Fredman, Sandra&amp;rft_id=https://access.heinonline.com/HOL/Page?public%3Dtrue">
  </span></div>
  <div class="search_result_line"><i>Industrial Law Journal</i>,  Vol. 40, Issue 4 (December 2011), pp. 405-427<br/></div>
  <div class="search_result_line">40 Indus. L.J. 405 (2011)<br/></div>
</div>
<div class='lucene_search_result_b lucenesearchresult col-md-10 col-xs-10'>
  <h2><a href='Page?public=true&amp;handle=hein.journals/judire16&amp;div=3&amp;start_page=1&amp;collection=journals'>Second [article]</a></h2>
  <span class="Z3988" title="rft.atitle=The Public Sector Equality Duty&amp;rft.title=Judicial Review&amp;rft.date=2011&amp;rft.volume=16&amp;rft.spage=1&amp;rft.au=Sales, Justice&amp;rft.au=Other, A."></span>
  <div class="search_result_line">16 Jud. Rev. 1 (2011)<br/></div>
</div>
"""


@pytest.fixture(autouse=True)
def proxy(monkeypatch):
    monkeypatch.setattr(config, "gost_proxy_url", "socks5://proxy.example:1080")
    monkeypatch.setattr(config, "heinonline_enabled", True)


def test_decode_amp_leaves_sect_alone():
    assert heinonline.decode_amp("PDFsearchable?a=1&amp;section=3&#38;id=") == "PDFsearchable?a=1&section=3&id="
    assert heinonline.decode_amp("x?a=1&section=3") == "x?a=1&section=3"  # html.unescape would give "§ion"


def test_parse_results_uses_coins():
    hits = heinonline.parse_results(RESULT)
    assert len(hits) == 2
    h = hits[0]
    assert (h.title, h.journal, h.year, h.volume, h.start_page) == (
        "The Public Sector Equality Duty", "Industrial Law Journal", "2011", "40", "405")
    assert h.authors == ["Fredman, Sandra"]
    assert h.cite == "40 Indus. L.J. 405 (2011)"
    assert (h.handle, h.div) == ("hein.journals/indlj40", "36")
    assert h.page_url.startswith("https://access.heinonline.com/HOL/Page?public=true&handle=hein.journals/indlj40")
    assert hits[1].authors == ["Sales, Justice", "Other, A."] and hits[1].handle == "hein.journals/judire16"


def test_is_hein_url_and_locator():
    assert heinonline.is_hein_url("https://access.heinonline.com/HOL/Page?handle=x&div=1")
    assert heinonline.is_hein_url("https://heinonline.org/HOL/Page?handle=x")
    assert not heinonline.is_hein_url("https://notheinonline.org.evil.com/x")
    assert heinonline._locator(
        "https://heinonline.org/HOL/Page?public=true&amp;handle=hein.journals/dltr16&amp;div=3&amp;start_page=18"
    ) == ("hein.journals/dltr16", "3", "18")
    assert heinonline._locator("https://heinonline.org/HOL/Welcome") is None


def _serve(monkeypatch, handler):
    def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    monkeypatch.setattr(heinonline, "_client", client)


async def test_search_follows_secure_redirect(monkeypatch):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path.endswith("/LuceneSearch") and len(seen) == 1:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                '<title>Secure Request and Redirect</title><script>window.location.href='
                '"https://access.heinonline.com/HOL/mojo?timestamp=1&auth_token=abc&url=%2FHOL%2FLuceneSearch";</script>'))
        if req.url.path.endswith("/mojo"):
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  text='<script>window.location.href="/HOL/LuceneSearch?terms=x";</script>')
        return httpx.Response(200, headers={"content-type": "text/html"}, text=RESULT + " " * 7000)

    _serve(monkeypatch, handler)
    hits = await heinonline.search("public sector equality duty", limit=20, start_year=2011, end_year=2011)
    assert seen == ["/HOL/LuceneSearch", "/HOL/mojo", "/HOL/LuceneSearch"]
    assert [h.journal for h in hits] == ["Industrial Law Journal", "Judicial Review"]


async def test_search_without_results_block_is_an_error(monkeypatch):
    _serve(monkeypatch, lambda req: httpx.Response(200, headers={"content-type": "text/html"},
                                                    text="<html>Please sign in" + " " * 7000 + "</html>"))
    with pytest.raises(heinonline.HeinOnlineError):
        await heinonline.search("anything")


async def test_fetch_pdf_follows_print_redirect(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "pdf_cache_dir", tmp_path)
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.path.endswith("/PrintRequest"):
            return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                '<title>Redirecting...</title><script type="text/javascript">window.location='
                '"PDFsearchable?handle=hein.journals/dltr16&collection=journals&section=3&id=&print=section";</script>'))
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.7 fake")

    _serve(monkeypatch, handler)
    path = await heinonline.fetch_pdf("hein.journals/dltr16", "3", "18")
    assert path is not None and path.read_bytes().startswith(b"%PDF-")
    assert "section=3" in seen[1] and "§" not in seen[1]
    assert "PrintRequest" in seen[0] and "div=3" in seen[0] and "id=18" in seen[0]


async def test_unavailable_without_proxy(monkeypatch):
    monkeypatch.setattr(config, "gost_proxy_url", "")
    assert not heinonline.available()
    assert await heinonline.search("x") == []
    assert await heinonline.fetch_pdf("h", "1") is None
