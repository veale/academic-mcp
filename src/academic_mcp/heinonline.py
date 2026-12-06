"""HeinOnline over the institutional proxy: law-journal search and PDFs.

HeinOnline authenticates the institution by IP, so requests sent through
``GOST_PROXY_URL`` are signed in, and no browser is needed. Two small hurdles
stand in the way of plain HTTP, and both are followed here:

* a "Secure Request and Redirect" page whose script sends the browser to
  ``/HOL/mojo?…auth_token=…`` and then back to the page asked for, setting
  the session cookies on the way;
* the PDF request (``PrintRequest``) answers with a page that redirects by
  script to ``PDFsearchable?…``, which serves the PDF.

Measured December 2026 through the proxy: a 20-result search in ~7 s, a 68-page
article PDF in ~2 s. A headless browser was slower and hung on the PDF
(a navigation that becomes a download never finishes).

Search results carry COinS metadata (``<span class="Z3988" title=…>``),
which is parsed rather than the page layout: article title, journal, year,
volume, first page and authors. Article pages have no COinS; their metadata
comes from the volume's table of contents (each entry is marked
``section_marker_<div>``: title, authors, first page) and, when present,
the article summary header (journal, volume, issue, page range, citation).

Use is limited to what a reader would do by hand: one search page when a
law search asks for it, and one PDF when an article is read. HeinOnline's
licence forbids systematic downloading, so nothing here crawls or batches.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx

from .config import config

logger = logging.getLogger(__name__)

BASE = "https://access.heinonline.com/HOL/"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# 20 results took ~7 s and 100 took ~60 s; law searches stay near the low end.
_MAX_RESULTS = 15
_MAX_HOPS = 4
# A redirect page is tiny; a real page is not. Only follow script/meta
# redirects on short HTML so a page that merely contains such a script
# (analytics, a "back" link) is not mistaken for one.
_HOP_PAGE_MAX = 6000
_HOP = re.compile(
    r"""window\.location(?:\.href)?\s*=\s*["']([^"']+)["']"""
    r"""|http-equiv=["']?refresh["']?[^>]*content=["'][^"']*url=([^"'>]+)""",
    re.IGNORECASE,
)
_HOST = re.compile(r"(^|\.)heinonline\.(org|com)$", re.IGNORECASE)


class HeinOnlineError(RuntimeError):
    pass


def available() -> bool:
    return bool(config.gost_proxy_url) and config.heinonline_enabled


def is_hein_url(url: str | None) -> bool:
    return bool(url) and bool(_HOST.search(urlparse(url).hostname or ""))


def decode_amp(url: str) -> str:
    """Undo HTML-escaped ampersands only.

    html.unescape is wrong for URLs: it turns ``&section=`` into ``§ion=``
    (``&sect`` is a legacy entity that needs no semicolon), and HeinOnline's
    PDF links carry a ``section`` parameter.
    """
    return re.sub(r"&(?:amp|#38|#x26);", "&", url)


def _client() -> httpx.AsyncClient:
    # One client per operation: the redirect hops set session cookies that
    # the next request needs.
    return httpx.AsyncClient(
        proxy=config.gost_proxy_url, timeout=60, follow_redirects=True,
        headers={"User-Agent": _UA},
    )


async def _get(client: httpx.AsyncClient, url: str, params: dict | None = None) -> httpx.Response:
    resp = await client.get(url, params=params)
    for _ in range(_MAX_HOPS):
        ctype = resp.headers.get("content-type", "")
        if "html" not in ctype or len(resp.content) > _HOP_PAGE_MAX:
            break
        m = _HOP.search(resp.text)
        if not m:
            break
        resp = await client.get(urljoin(str(resp.url), decode_amp((m.group(1) or m.group(2)).strip("'\""))))
    resp.raise_for_status()
    return resp


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

@dataclass
class HeinHit:
    title: str
    journal: str = ""
    year: str = ""
    volume: str = ""
    start_page: str = ""
    authors: list[str] = field(default_factory=list)
    cite: str = ""            # Bluebook-style, e.g. "40 Indus. L.J. 405 (2011)"
    handle: str = ""          # e.g. "hein.journals/indlj40"
    div: str = ""
    page_url: str = ""        # the article's HeinOnline page
    issue: str = ""
    end_page: str = ""
    date: str = ""            # e.g. "September 2011"
    page_id: str = ""         # HeinOnline's internal page sequence number

    def surnames(self) -> list[str]:
        return [a.split(",")[0].strip() for a in self.authors if a.split(",")[0].strip()]

    def as_dict(self) -> dict:
        from dataclasses import asdict
        return asdict(self)

    def zotero_item(self) -> dict:
        """A Zotero journalArticle for this article (no attachment)."""
        creators = []
        for name in self.authors[:20]:
            last, _, first = name.partition(",")
            if first.strip():
                creators.append({"creatorType": "author", "lastName": last.strip(),
                                 "firstName": first.strip()})
            else:
                creators.append({"creatorType": "author", "name": name.strip()})
        pages = self.start_page
        if self.start_page and self.end_page and self.end_page != self.start_page:
            pages = f"{self.start_page}-{self.end_page}"
        abbr = ""
        m = re.match(r"\d+\s+(.+?)\s+\d+\s+\(\d{4}(?:-\d{2,4})?\)$", self.cite or "")
        if m:
            abbr = m.group(1)
        item = {
            "itemType": "journalArticle",
            "title": self.title[:500],
            "publicationTitle": self.journal,
            "journalAbbreviation": abbr,
            "volume": self.volume,
            "issue": self.issue,
            "pages": pages,
            "date": self.date or self.year,
            "url": self.page_url,
            "libraryCatalog": "HeinOnline",
            "extra": f"Citation: {self.cite}" if self.cite else "",
            "creators": creators,
        }
        return {k: v for k, v in item.items() if v}


_COINS = re.compile(r'<span class="Z3988" title="([^"]+)"', re.IGNORECASE)
_RESULT = re.compile(r"lucene_search_result_b")
_CITE_LINE = re.compile(r'search_result_line">\s*(\d+\s+[^<]{2,80}?\s+\d+\s+\(\d{4}(?:-\d{2,4})?\))\s*<br', re.IGNORECASE)
_PAGE_LINK = re.compile(r"""href=['"]((?:/HOL/)?Page\?[^'"]+)['"]""", re.IGNORECASE)


def _clean_title(title: str) -> str:
    return re.sub(r"\s*\[(?:article|comments?|notes?|essay|book review|comment|note)\]\s*$", "",
                  title.strip(), flags=re.IGNORECASE)


def parse_results(html: str) -> list[HeinHit]:
    """Search hits from a LuceneSearch results page, in order."""
    starts = [m.start() for m in _RESULT.finditer(html)]
    hits: list[HeinHit] = []
    for i, start in enumerate(starts):
        block = html[start: starts[i + 1] if i + 1 < len(starts) else start + 20000]
        coins = _COINS.search(block)
        if not coins:
            continue
        q = parse_qs(decode_amp(coins.group(1)))
        title = (q.get("rft.atitle") or q.get("rft.btitle") or [""])[0]
        if not title:
            continue
        link = _PAGE_LINK.search(block)
        page_url = urljoin(BASE, decode_amp(link.group(1))) if link else ""
        lq = parse_qs(urlparse(page_url).query) if page_url else {}
        cite = _CITE_LINE.search(block)
        hits.append(HeinHit(
            title=_clean_title(title),
            journal=(q.get("rft.title") or q.get("rft.jtitle") or [""])[0].strip(),
            year=(q.get("rft.date") or [""])[0][:4],
            volume=(q.get("rft.volume") or [""])[0],
            start_page=(q.get("rft.spage") or [""])[0],
            authors=[a.strip() for a in q.get("rft.au", []) if a.strip()],
            cite=" ".join(cite.group(1).split()) if cite else "",
            handle=(lq.get("handle") or [""])[0],
            div=(lq.get("div") or [""])[0],
            page_url=page_url,
        ))
    return hits


async def search(
    query: str, limit: int = 20,
    start_year: int | None = None, end_year: int | None = None,
) -> list[HeinHit]:
    """Search HeinOnline's Law Journal Library (one results page)."""
    if not available():
        return []
    params = {
        "terms": query, "collection": "journals", "searchtype": "advanced",
        "typea": "text", "tabfrom": "", "submit": "Go", "sendit": "", "all": "true",
        "infinite_scroll": "off", "maxresults": str(max(5, min(limit, _MAX_RESULTS))),
    }
    async with _client() as client:
        resp = await _get(client, BASE + "LuceneSearch", params)
    hits = parse_results(resp.text)
    if not hits and "lucene_search_result_b" not in resp.text:
        # A page with no result blocks at all is not "no matches": it is a
        # login, error or changed layout, and should show up as a failure.
        raise HeinOnlineError("HeinOnline returned a page with no search results block")
    if start_year or end_year:
        hits = [h for h in hits if not h.year.isdigit() or (
            (not start_year or int(h.year) >= start_year) and (not end_year or int(h.year) <= end_year))]
    return hits[:limit]


# ---------------------------------------------------------------------------
# Article pages
# ---------------------------------------------------------------------------

_TAGS = re.compile(r"<[^>]+>")


def _text(fragment: str) -> str:
    import html as _html
    return " ".join(_html.unescape(_TAGS.sub(" ", fragment)).split())


def _toc_entry(html: str, div: str) -> str:
    m = re.search(rf'id="section_marker_{re.escape(div)}"', html)
    if not m:
        return ""
    end = html.find('id="section_marker_', m.end())
    return html[m.end(): end if end != -1 else m.end() + 8000]


def _div_for_page(html: str, page_id: str) -> str:
    """The TOC entry whose first-page link is page *page_id*."""
    for m in re.finditer(r'id="section_marker_(\d+)"', html):
        block = _toc_entry(html, m.group(1))
        first = re.search(r'class="page_line">\s*<a href="Page\?[^"]*?[?&]id=(\d+)', block)
        if first and first.group(1) == page_id:
            return m.group(1)
    return ""


def parse_article_page(html: str, handle: str, div: str = "", page_id: str = "",
                       page_url: str = "") -> HeinHit | None:
    """Metadata for one article from its HeinOnline Page view."""
    if not div and page_id:
        div = _div_for_page(html, page_id)
    if not div:
        return None
    block = _toc_entry(html, div)
    if not block:
        return None
    # The entry is "title [<i>issue note</i>] <br> authors"; a title may
    # itself italicise a case name, so only a trailing <i> group is dropped.
    head = re.split(r"<br\s*/?>|<div", block.split("</span>", 1)[-1], maxsplit=1)[0]
    head = re.sub(r"<i>(?:(?!<i>).)*?</i>\s*$", "", head.strip(), flags=re.S)
    title = _clean_title(_text(head))
    named = re.search(rf'data-id="{re.escape(handle)}\.{re.escape(div)}"[^>]*?data-title="([^"]+)"', html)
    if named:
        title = _clean_title(_text(named.group(1))) or title
    if not title:
        return None
    toc_part = block.split('class="page_line"', 1)
    authors = [_text(a) for a in re.findall(r'class="[^"]*author-link[^"]*"[^>]*>(.*?)</a>', toc_part[0], re.S)]
    first = re.search(r'class="page_line">\s*<a href="Page\?[^"]*?[?&]id=(\d+)[^"]*".*?class="p_([^"]+)"',
                      block, re.S)
    hit = HeinHit(title=title, authors=[a for a in authors if a], handle=handle, div=div,
                  page_id=first.group(1) if first else page_id,
                  start_page=first.group(2) if first else "")

    sub = re.search(rf'data-id="{re.escape(handle)}\.{re.escape(div)}"\s+class="d-none summary_subheader">(.*?)</span>',
                    html, re.S)
    if sub:
        parts = re.split(r"<br\s*/?>", sub.group(1))
        lead = _text(parts[0])
        jm = re.match(r"(.+?), Vol\. (\w+)(?:, Issue ([^ (]+))?(?: \(([^)]*)\))?(?:, pp?\. ([\w]+)(?:-([\w]+))?)?", lead)
        if jm:
            hit.journal, hit.volume = jm.group(1).strip(), jm.group(2)
            hit.issue, hit.date = jm.group(3) or "", jm.group(4) or ""
            hit.start_page = jm.group(5) or hit.start_page
            hit.end_page = jm.group(6) or ""
        if len(parts) > 1:
            last = _text(parts[-1])
            if re.match(r"\d+\s+.+\(\d{4}(?:-\d{2,4})?\)$", last):
                hit.cite = last
    crumb = re.search(rf"""href=['"]Contents\?handle={re.escape(handle)}[^'"]*['"]>(.*?)</a>""", html, re.S)
    if crumb:
        cm = re.match(r"(.+?)\s+(\d+)\s+(.+?)\s+\((\d{4})(?:-\d{2,4})?\)$", _text(crumb.group(1)))
        if cm:
            hit.journal = hit.journal or cm.group(1).strip()
            hit.volume = hit.volume or cm.group(2)
            hit.year = cm.group(4)
            if not hit.cite and hit.start_page:
                hit.cite = f"{cm.group(2)} {cm.group(3)} {hit.start_page} ({cm.group(4)})"
    if not hit.year:
        ym = re.search(r"\((\d{4})(?:-\d{2,4})?\)$", hit.cite) or re.search(r"(\d{4})", hit.date)
        hit.year = ym.group(1) if ym else ""
    params = f"handle={quote(handle, safe='/')}&div={quote(div)}&collection=journals"
    if hit.page_id:
        params = f"handle={quote(handle, safe='/')}&div={quote(div)}&id={hit.page_id}&collection=journals"
    hit.page_url = page_url or f"{BASE}Page?{params}"
    return hit


async def fetch_article_metadata(url: str) -> HeinHit | None:
    """Title, authors, journal and cite for the article at a HeinOnline URL."""
    if not available():
        return None
    q = parse_qs(urlparse(decode_amp(url)).query)
    handle = (q.get("handle") or [""])[0]
    div = (q.get("div") or q.get("section") or [""])[0]
    page_id = (q.get("id") or q.get("start_page") or [""])[0]
    if not handle or not (div or page_id):
        return None
    page = f"{BASE}Page?handle={quote(handle, safe='/')}&collection=journals"
    page += f"&div={quote(div)}" if div else ""
    page += f"&id={quote(page_id)}" if page_id else ""
    async with _client() as client:
        resp = await _get(client, page)
    hit = parse_article_page(resp.text, handle, div, page_id)
    if hit is None:
        logger.warning("HeinOnline: no table-of-contents entry for %s div %s id %s", handle, div, page_id)
    return hit


# ---------------------------------------------------------------------------
# PDFs
# ---------------------------------------------------------------------------

def _locator(url: str) -> tuple[str, str, str] | None:
    """(handle, div, start page) from a HeinOnline Page or PrintRequest URL."""
    q = parse_qs(urlparse(decode_amp(url)).query)
    handle = (q.get("handle") or [""])[0]
    div = (q.get("div") or q.get("section") or [""])[0]
    page = (q.get("start_page") or q.get("id") or [""])[0]
    return (handle, div, page) if handle and div else None


async def fetch_pdf(handle: str, div: str, start_page: str = "") -> Path | None:
    """Download one article's PDF; returns the cached path or None."""
    if not available():
        return None
    from .pdf_fetcher import _save_bytes_to_cache

    url = (
        f"{BASE}PrintRequest?collection=journals&handle={quote(handle, safe='/')}"
        f"&div={quote(div)}&id={quote(start_page)}&print=section&format=PDFsearchable"
        "&submit=Print%2FDownload"
    )
    async with _client() as client:
        resp = await _get(client, url)
    if resp.content[:5] != b"%PDF-":
        logger.warning("HeinOnline: no PDF for %s div %s (got %s, %d bytes)",
                       handle, div, resp.headers.get("content-type"), len(resp.content))
        return None
    path = _save_bytes_to_cache(f"heinonline:{handle}:{div}", resp.content)
    if path:
        logger.info("HeinOnline: downloaded %s div %s (%d bytes)", handle, div, len(resp.content))
    return path


async def fetch_pdf_for_url(url: str) -> Path | None:
    loc = _locator(url)
    if loc is None:
        return None
    return await fetch_pdf(*loc)


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


async def fetch_pdf_by_title(title: str) -> Path | None:
    """Find an article by title and download it, only on a close title match."""
    from difflib import SequenceMatcher

    want = _norm(title)
    if not want:
        return None
    for hit in await search(f'"{title}"' if len(want.split()) > 3 else title, limit=5):
        got = _norm(hit.title)
        if got and (got == want or SequenceMatcher(None, got, want).ratio() >= 0.9) and hit.handle and hit.div:
            return await fetch_pdf(hit.handle, hit.div, hit.start_page)
    logger.info("HeinOnline: no close title match for %r", title[:80])
    return None
