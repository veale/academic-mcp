"""MCP Server — tool definitions and request handlers."""

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import jsonschema

from mcp.server import Server
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool
from mcp_types.methods import serialize_server_result

from . import mcp_tasks
from .core import fetch_jobs

try:
    from . import apis, content_extractor, core_api, dimensions, feedback, overton, pdf_fetcher, pdf_extractor, scite, text_cache, web_search, zotero, zotero_import, zotero_sqlite
    from .config import config
    from .reranker import rerank_results
except ImportError:
    from academic_mcp import apis, content_extractor, core_api, dimensions, feedback, overton, pdf_fetcher, pdf_extractor, scite, text_cache, web_search, zotero, zotero_import, zotero_sqlite
    from academic_mcp.config import config
    from academic_mcp.reranker import rerank_results

logger = logging.getLogger(__name__)

TASK_TOOLS = {
    "batch_search", "batch_sections", "fetch_fulltext", "fetch_document", "find_pdf_urls",
    "browser_acquisition", "get_citation_tree", "discover_related", "search_and_read",
    "zotero_save_items", "refresh_zotero_index", "semantic_index_rebuild",
}

INSTRUCTIONS = (
    "Academic literature search, full-text retrieval and citation tooling over Crossref, "
    "OpenAlex, Semantic Scholar, Unpaywall, CORE, scite and a local Zotero library.\n\n"
    "IF SOMETHING HERE IS WRONG OR IN YOUR WAY, SAY SO with submit_feedback(). It files "
    "into a durable queue that a maintainer or coding agent reads, actions and closes. "
    "You drive these tools directly against real research questions, many calls deep, so "
    "you see the failures nobody reading the finished answer ever will: a search whose "
    "shape cannot express the question, a DOI that resolves to the wrong record, a "
    "fetch_fulltext that quietly returns only an abstract, metadata that is confidently "
    "wrong, a result you could not tell was truncated. Report at the level of the system "
    "rather than the symptom, and include the call you made and what came back — a "
    "finding you only mention in your reply dies with the conversation. Batch several "
    "findings into one report if you have them.\n\n"
    "READING DOCUMENTS AT A URL (any topic, not only academic): HTML scrapers and web-fetch "
    "tools (e.g. scrapling) cannot read PDFs or Office files — they hand back raw bytes. "
    "Whenever a link points to a PDF, Word, PowerPoint or Excel file (government reports, "
    "consultation responses, judgments, slide decks, datasets, white papers), use "
    "fetch_document(url=...) instead. It downloads the file (getting past blocks with the "
    "stealth browser), converts it to Markdown, and returns it whole or as a navigable "
    "section map. It does not touch Zotero unless you pass save_to_zotero=true. For a "
    "scholarly article with a DOI, prefer fetch_fulltext.\n\n"
    "RESEARCH LEDGER: results end with 'ledger: L-…'. Pass the ledger_id you receive to every "
    "Academic call in this research task. At the end of the research, or when the user asks what "
    "was read, call show_research_report(ledger_ids=[...])."
)

server = Server("academic-research", instructions=INSTRUCTIONS, lifespan=mcp_tasks.lifespan)

_semantic_empty_hint_shown: bool = False

try:
    from .core.background import _ensure_semantic_background_sync
    from .core import background as _core_bg
except ImportError:
    from academic_mcp.core.background import _ensure_semantic_background_sync
    from academic_mcp.core import background as _core_bg


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

TOOLS = [
    Tool(
        name="search",
        description=(
            "Search academic literature and return citation-ready results. "
            "OpenAI-compatible read-only search tool; call fetch with a result id "
            "to retrieve its full text."
        ),
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        outputSchema={
            "type": "object",
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                            "url": {"type": "string"},
                        },
                        "required": ["id", "title", "url"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["results"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="fetch",
        description="Fetch the complete text and metadata for an id returned by search.",
        inputSchema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
        outputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "title": {"type": "string"},
                "text": {"type": "string"},
                "url": {"type": "string"},
                "metadata": {"type": "object"},
            },
            "required": ["id", "title", "text", "url"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="search_papers",
        description=(
            "Search for academic papers across Zotero, Semantic Scholar, OpenAlex and "
            "Dimensions. Returns metadata, abstracts, and retrieval options.\n\n"
            "DIMENSIONS (when configured) adds its title/abstract hits to the pool and, "
            "for every paper with a DOI, its field citation ratio (FCR: citations "
            "relative to the field-and-year average, 1 = average), recent citations and "
            "retraction flag. A high FCR gives a small ranking boost among near-equally "
            "relevant papers; retracted papers are marked and sink. To find papers by "
            "what their FULL TEXT says (a phrase, a provision, a concept used in the "
            "body), use search_publication_text instead.\n\n"
            "LEGAL RESEARCH: law reviews mostly have no DOI and rank poorly in general "
            "sources. Clearly legal queries (case names, '... Act 2010', 'judicial review', "
            "'tort', 'law review') switch on law mode automatically; pass domain_hint='law' "
            "to force it for any legal topic the wording does not give away, or "
            "domain_hint='general' to turn it off.\n\n"
            "RESULT LAYOUT: By default results come back as TWO parallel lists — "
            "'LOCAL RESULTS' already in your Zotero library, and 'EXTERNAL RESULTS' "
            "with any in-library DOIs removed (deduplicated). This keeps locally-held "
            "papers from crowding out material that only exists externally. Set "
            "exclude_local=true to skip the local library entirely and get an "
            "external-only list when you specifically need to find what you don't "
            "already have.\n\n"
            "QUERY TIPS: This tool runs TWO retrieval pipelines that reward different "
            "phrasings, so give each its own form via two parameters:\n"
            "• query — KEYWORDS for the lexical sources (Semantic Scholar, OpenAlex, "
            "Zotero, Primo). A few precise technical terms. Adding prose here only "
            "dilutes term matching. Example: 'magnetoreception honeybee navigation geomagnetic'.\n"
            "• semantic_query — the NATURAL-LANGUAGE question/intent for the local "
            "embedding index + cross-encoder reranker (which also reranks the whole "
            "merged pool). A full sentence works best here. Example: 'how do honeybees "
            "use the geomagnetic field to orient during navigation?'.\n"
            "semantic_query also accepts a LIST of paraphrases or sub-questions — the "
            "local index is fanned out across all of them and fused, which materially "
            "improves recall for broad or ambiguous topics (e.g. a literature review). "
            "Use 2–4 genuinely distinct angles, not trivial reworordings. "
            "If you omit semantic_query, query is used for both pipelines (still works, "
            "but keyword-soup scores relevance worse). "
            "Use author:LastName in query to search by author.\n\n"
            "NEXT STEP: Pass the DOIs from results to batch_sections to survey the "
            "structure of multiple papers at once, or fetch_fulltext(mode='sections') "
            "for a single paper. Results without a DOI show a url field — pass that "
            "to fetch_fulltext(url=...) to retrieve theses, reports, and working papers.\n\n"
            "FOUND A KEY PAPER? Use get_citations(doi) to find papers that build on it, "
            "or get_references(doi) to find its foundations. This is often more productive "
            "than running more keyword searches — ESPECIALLY when the paper is more than a "
            "year old, since any follow-on work will already cite it. Two strong patterns: "
            "(1) call get_citations(doi) with no keywords to see everything that built on it, "
            "or (2) call get_citations(doi, keywords='...') with BROADER/less-specific terms "
            "than your original query — this uses the seed paper as a topical scope and often "
            "surfaces adjacent work that keyword search missed.\n\n"
            "WIDENING A SEARCH: When the keyword results feel saturated, pick the most "
            "relevant seed(s) and call get_citations with exclude_dois=[all DOIs from this "
            "result set, plus the seed itself] so every returned paper is FRESH.\n\n"
            "BOOKS & CHAPTERS: Results tagged [BOOK] or [CHAPTER] support an extra "
            "navigation step — get_book_chapters(doi=...) drills down from a book to its "
            "chapters, or up from a chapter to its siblings. For book chapters, prefer this "
            "over fetching the book as a single PDF.\n\n"
            "LAW MODE adds four law-specific searches: OpenAlex restricted to its Law "
            "subfield, HeinOnline's Law Journal Library (through the institutional proxy), "
            "CORE's harvest of law-school repositories (Digital Commons, usually with an "
            "open PDF), and Primo constrained to law journals. Hits without a DOI show an "
            "OpenAlex id or URL to follow up with.\n\n"
            "THESES: ProQuest Dissertations & Theses Global is searched too (through the "
            "institutional proxy). Theses are tagged [THESIS] and limited to a few of the "
            "external results (1 in 5, 3 in 10) so they do not crowd out published work, "
            "unless the query mentions theses or dissertations or source='proquest'. "
            "Read one with fetch_fulltext(url=...) on its ProQuest URL; save_to_zotero=true "
            "saves it as a Zotero thesis (university, degree, pages, advisor) with the PDF.\n\n"
            "POLICY & GREY LITERATURE: these sources hold scholarly work only. For "
            "government, parliamentary, IGO (OECD, WHO, World Bank, UN) and think-tank "
            "publications use search_policy, or set include_policy=true here to add a "
            "separate list of matching policy documents from Overton. Papers shown are "
            "also marked with how many policy documents cite them (policy_counts)."
            "\n\nSlow searches may return a pending response while every source continues. Repeat the identical call to collect the complete results; a pending response is not an empty search."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "LEXICAL recall query — a few precise technical keywords sent to "
                        "the keyword/inverted-index sources (Semantic Scholar, OpenAlex, "
                        "Zotero, Primo). Keep it terse; prose dilutes term matching. "
                        "Example: 'magnetoreception honeybee navigation geomagnetic'. "
                        "When semantic_query is omitted, this string also drives the "
                        "semantic pipeline. Use author:LastName to search by author."
                    ),
                },
                "semantic_query": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": (
                        "NATURAL-LANGUAGE intent for the semantic pipeline (local "
                        "ChromaDB embeddings + cross-encoder reranker). A full question "
                        "or descriptive sentence scores far better here than keywords. "
                        "Example: 'how do honeybees use the geomagnetic field to orient "
                        "during navigation?'. "
                        "May be a LIST of 2–4 distinct paraphrases or sub-questions — the "
                        "local index is searched for each and the results are fused via "
                        "reciprocal-rank fusion, improving recall on broad topics. "
                        "External APIs still receive only the single keyword `query` (to "
                        "respect their rate limits). Optional; defaults to `query`."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results per source (default 5, max 20)",
                    "default": 5,
                },
                "source": {
                    "type": "string",
                    "enum": ["all", "semantic_scholar", "openalex", "dimensions", "zotero", "semantic_zotero", "primo", "proquest"],
                    "description": (
                        "Which sources to search. 'all' (default) searches Zotero "
                        "(lexical + semantic) + Semantic Scholar + OpenAlex + Primo "
                        "(if configured) + ProQuest theses (if the institutional proxy "
                        "is set) and deduplicates. 'zotero' searches your "
                        "library lexically; 'semantic_zotero' searches it via "
                        "embeddings + cross-encoder rerank. 'primo' searches your "
                        "institution's Ex Libris catalogue. 'proquest' searches only "
                        "ProQuest Dissertations & Theses, with no cap on theses. "
                        "'dimensions' searches only Dimensions' titles and abstracts "
                        "(it is part of 'all' when configured)."
                    ),
                    "default": "all",
                },
                "start_year": {
                    "type": "integer",
                    "description": (
                        "Filter results to papers published on or after this year "
                        "(e.g. 2020). Optional."
                    ),
                },
                "end_year": {
                    "type": "integer",
                    "description": (
                        "Filter results to papers published on or before this year "
                        "(e.g. 2024). Optional."
                    ),
                },
                "venue": {
                    "type": "string",
                    "description": (
                        "Filter results by publication venue name "
                        "(e.g. 'Nature', 'NeurIPS'). Applied consistently after merging "
                        "all sources. Unknown venues return no matches rather than widening the search."
                    ),
                },
                "domain_hint": {
                    "type": "string",
                    "enum": ["auto", "law", "general"],
                    "description": (
                        "'auto' (default) switches law mode on when the query is clearly "
                        "legal (a case name, an Act, 'judicial review', 'tort', 'law review' "
                        "...) and says so in the output. 'law' forces it: OpenAlex's Law "
                        "subfield, HeinOnline, CORE's law-school repositories and Primo "
                        "law journals are added. Use it for legal scholarship whose wording "
                        "does not look legal. 'general' turns law mode off."
                    ),
                    "default": "auto",
                },
                "include_scite": {
                    "type": "boolean",
                    "description": (
                        "When true, enrich results with Scite tallies and apply a small "
                        "ranking penalty for retraction/correction notices."
                    ),
                    "default": False,
                },
                "semantic": {
                    "type": "boolean",
                    "description": (
                        "Blend semantic search hits from your Zotero index "
                        "(ChromaDB + cross-encoder rerank) with the lexical sources. "
                        "Runs in parallel with the API calls. Default true; set "
                        "false to skip. Disable globally with SEMANTIC_DEFAULT_ON=false."
                    ),
                    "default": True,
                },
                "exclude_local": {
                    "type": "boolean",
                    "description": (
                        "Drop everything already in your Zotero library. The Zotero "
                        "lexical + semantic fetchers are skipped and any external hit "
                        "whose DOI is already in the library is removed, leaving an "
                        "external-only list. Use this when you specifically need to "
                        "discover material that is NOT in your collection. "
                        "Default false — which returns TWO parallel lists instead: "
                        "one of local (in-Zotero) results and one of external results "
                        "with the in-library DOIs removed, so locally-held papers can't "
                        "crowd out external-only material."
                    ),
                    "default": False,
                },
                "policy_counts": {
                    "type": "boolean",
                    "description": (
                        "Mark each paper shown with how many policy documents cite it "
                        "(Overton; one batched lookup, adds ~2-4 s). Default true when "
                        "Overton is configured; false skips it."
                    ),
                    "default": True,
                },
                "include_policy": {
                    "type": "boolean",
                    "description": (
                        "Also search Overton's policy-document index (government, "
                        "parliament, IGO and think-tank publications) and show the top "
                        "matches as a separate POLICY DOCUMENTS list after the papers. "
                        "They are not mixed into the paper ranking. Use when the "
                        "question concerns policy, regulation or how research is used "
                        "in practice. Default false; needs OVERTON_API_KEY."
                    ),
                    "default": False,
                },
                "diagnostics": {
                    "type": "boolean",
                    "description": (
                        "Append a footer showing per-source latency and hit counts. "
                        "Use when a search feels slow and you want to know which "
                        "source is responsible."
                    ),
                    "default": False,
                },
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="get_paper",
        description=(
            "Get detailed metadata for a single paper by DOI. Returns title, "
            "abstract, authors, citations, venue, Zotero status, and a preview "
            "snippet. Also tells you what retrieval options are available for "
            "getting the full text.\n\n"
            "To explore the citation network: get_citations(doi) for papers that cite "
            "this one, get_references(doi) for papers it cites.\n\n"
            "When Overton is configured the output ends with the paper's POLICY UPTAKE: "
            "how many policy documents cite it, from where, with a few examples."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "identifier": {
                    "type": "string",
                    "description": (
                        "DOI (e.g. '10.1234/example') or Semantic Scholar paper ID."
                    ),
                },
            },
            "required": ["identifier"],
        },
    ),
    Tool(
        name="get_citations",
        description=(
            "Find papers that CITE a given work (forward citations — its academic "
            "'children'). Use this to trace how a paper's ideas have been developed, "
            "applied, critiqued, or extended by later research.\n\n"
            "⭐ EXPANSION TOOL: When you find a highly relevant paper via search_papers "
            "or get_paper — especially one more than a year old — call this to discover "
            "the research that built on it. This is usually MORE productive than re-running "
            "keyword search, because citing papers are topically anchored to the seed.\n\n"
            "TIP: When filtering with keywords here, use BROADER/less-specific terms than "
            "your original search query. The seed paper already scopes the topic, so you "
            "want the filter to widen — not narrow — what you find (e.g. if the original "
            "search was 'transformer attention long-context retrieval', filter citations "
            "with just 'retrieval' or 'long context' to surface adjacent work).\n\n"
            "Combined with get_references, this lets you map the full citation "
            "neighbourhood of a key paper.\n\n"
            "Optional keyword filtering narrows large citation lists to a subtopic "
            "(e.g. only citations that discuss 'neural networks').\n\n"
            "Results include DOIs — pass them to batch_sections to survey structure, "
            "or fetch_fulltext to read specific papers.\n\n"
            "Sorted by citation count (most-cited first) to surface influential work.\n\n"
            "SOURCES: OpenAlex and, when configured, Dimensions — merged into one list "
            "and deduplicated (preprint and published versions are one row). Dimensions "
            "adds citers OpenAlex misses, mostly book chapters, monographs and preprints. "
            "Each row says which graph(s) list it.\n\n"
            "FULL-TEXT FILTER: keywords_in='full_text' keeps the citing works whose FULL "
            "TEXT matches the keywords (Dimensions only) — e.g. works citing a paper that "
            "also discuss \"Article 22\" in their body. keywords may then use \"exact "
            "phrases\", AND/OR/NOT and \"near words\"~10.\n\n"
            "Scholarly citers only. When Overton is configured, each listed paper is "
            "marked with how many policy documents cite it, and a footer summarises the "
            "seed paper's own policy citations; search_policy(cites_doi=...) lists them "
            "with the citing passage."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "DOI of the paper whose citations you want to find. Omit for works with no DOI (common for law reviews) and pass openalex_id instead.",
                },
                "keywords": {
                    "type": "string",
                    "description": (
                        "Optional keyword filter to narrow citations to a subtopic. "
                        "Example: 'machine learning' to find only ML-related citing papers. "
                        "Omit to get all citations."
                    ),
                },
                "keywords_in": {
                    "type": "string",
                    "enum": ["title_abstract", "full_text"],
                    "default": "title_abstract",
                    "description": (
                        "Where keywords must match: 'title_abstract' (default; OpenAlex "
                        "and Dimensions) or 'full_text' — the citing work's whole text "
                        "(Dimensions only)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 25, max 50). High-citation papers may have thousands of citers — use keywords to focus.",
                    "default": 25,
                },
                "start_year": {
                    "type": "integer",
                    "description": "Only include citations from this year onward (e.g. 2020).",
                },
                "end_year": {
                    "type": "integer",
                    "description": "Only include citations up to this year (e.g. 2024).",
                },
                "openalex_id": {
                    "type": "string",
                    "description": (
                        "Optional OpenAlex Work ID (e.g. 'W2741809807'). If provided, "
                        "skips the DOI-to-ID resolution step (faster). You can find this "
                        "in OpenAlex search results or prior citation tool output. "
                        "If omitted, the DOI is resolved automatically."
                    ),
                },
                "exclude_dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of DOIs to filter out of the results. Use this when "
                        "widening a search via citations — pass the DOIs you've already seen "
                        "(from your earlier search_papers results, and ideally the seed DOI "
                        "itself) so every result here is FRESH. Matching is case-insensitive "
                        "and tolerates 'https://doi.org/' prefixes."
                    ),
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="get_references",
        description=(
            "Find papers CITED BY a given work (backward references — its academic "
            "'parents'). Use this to understand the intellectual foundations and prior "
            "work that a paper builds upon.\n\n"
            "⭐ EXPANSION TOOL: When you find a highly relevant paper, call this to "
            "discover the foundational works in its reference list. This is especially "
            "useful for literature reviews, understanding theoretical lineage, and "
            "finding seminal papers.\n\n"
            "Optional keyword filtering narrows the reference list to a subtopic.\n\n"
            "Results include DOIs — pass them to batch_sections to survey structure, "
            "or fetch_fulltext to read specific papers.\n\n"
            "Sorted by citation count (most-cited first) to surface foundational work.\n\n"
            "SOURCES: OpenAlex and, when configured, Dimensions, merged and deduplicated."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "DOI of the paper whose references you want to find. Omit for works with no DOI (common for law reviews) and pass openalex_id instead.",
                },
                "keywords": {
                    "type": "string",
                    "description": (
                        "Optional keyword filter to narrow references to a subtopic. "
                        "Example: 'randomised controlled trial' to find only RCT references. "
                        "Omit to get all references."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 25, max 50).",
                    "default": 25,
                },
                "start_year": {
                    "type": "integer",
                    "description": "Only include references from this year onward.",
                },
                "end_year": {
                    "type": "integer",
                    "description": "Only include references up to this year.",
                },
                "openalex_id": {
                    "type": "string",
                    "description": (
                        "Optional OpenAlex Work ID (e.g. 'W2741809807'). If provided, "
                        "skips the DOI-to-ID resolution step (faster). If omitted, the "
                        "DOI is resolved automatically."
                    ),
                },
                "exclude_dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of DOIs to filter out of the results — useful for "
                        "skipping papers you've already seen when widening a search."
                    ),
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="get_citation_tree",
        description=(
            "Get BOTH forward citations AND backward references for a paper in one call. "
            "Fires both requests concurrently for speed. Use this when you want the full "
            "citation neighbourhood of a key paper.\n\n"
            "Supports keyword filtering (applied to both directions) and year ranges "
            "to keep results focused. Without keywords, highly-cited papers may return "
            "very broad results — use keywords to narrow to your subtopic.\n\n"
            "Returns two sections: papers that cite this work (children) and papers this "
            "work cites (parents). All results include DOIs for further exploration."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "DOI of the paper to explore. Omit for works with no DOI (common for law reviews) and pass openalex_id instead.",
                },
                "keywords": {
                    "type": "string",
                    "description": (
                        "Optional keyword filter applied to BOTH directions. "
                        "Narrows citations and references to a subtopic. "
                        "Example: 'regulatory compliance' to find only compliance-related neighbours."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results per direction (default 10, max 25).",
                    "default": 10,
                },
                "start_year": {
                    "type": "integer",
                    "description": "Only include papers from this year onward.",
                },
                "end_year": {
                    "type": "integer",
                    "description": "Only include papers up to this year.",
                },
                "openalex_id": {
                    "type": "string",
                    "description": (
                        "Optional OpenAlex Work ID. If provided, skips the DOI-to-ID "
                        "resolution — and since this tool makes two concurrent requests, "
                        "providing it avoids the resolution being done twice."
                    ),
                },
                "exclude_dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of DOIs to filter out of BOTH directions — useful for "
                        "skipping papers you've already seen when widening a search."
                    ),
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="get_book_chapters",
        description=(
            "List the chapters of an edited volume or monograph. Use this to DRILL DOWN "
            "from a book DOI into its individual chapters (each chapter usually has its "
            "own DOI and can be fetched independently — far more useful than trying to "
            "fetch the whole book PDF, which publishers often don't host). Equally, use "
            "it to DRILL UP from a chapter DOI to see its sibling chapters — a strong "
            "way to discover topically-related work that keyword search tends to miss.\n\n"
            "INPUT: pass either a `doi` (of the book OR any of its chapters) or an `isbn`. "
            "The tool resolves the DOI via Crossref, extracts the ISBN/container-title, "
            "and lists all sibling chapters.\n\n"
            "Optional `keywords` narrows to chapters matching those terms — useful for "
            "edited handbooks where only a subset of chapters is relevant.\n\n"
            "Results include chapter DOIs, authors, page ranges, and Zotero status. "
            "Pass DOIs to fetch_fulltext or batch_sections to read specific chapters.\n\n"
            "LIMITATION: Crossref chapter-of-book coverage is patchy — recent academic "
            "volumes (Springer, Routledge, OUP, CUP) usually have per-chapter DOIs; older "
            "monographs and trade books often don't. If no chapters come back, the book "
            "likely isn't registered at the chapter level."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": (
                        "DOI of either the book itself OR one of its chapters. "
                        "Either doi or isbn must be provided."
                    ),
                },
                "isbn": {
                    "type": "string",
                    "description": (
                        "ISBN of the book (dashes tolerated). Use when you have the ISBN "
                        "but no DOI, or to bypass DOI resolution."
                    ),
                },
                "keywords": {
                    "type": "string",
                    "description": (
                        "Optional keyword filter — narrows to chapters whose "
                        "bibliographic metadata matches these terms."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max chapters to return (default 50, max 100).",
                    "default": 50,
                },
            },
        },
    ),
    Tool(
        name="fetch_fulltext",
        description=(
            "Get the full text of a paper for analysis. Checks Zotero first, "
            "then tries open-access sources, stealth browser, and institutional proxy. "
            "After the first fetch, text is cached locally — subsequent calls are instant.\n\n"
            "Simplest: pass ref= with whatever you have (DOI, ISBN, Zotero key, citekey, URL, "
            "SSRN/arXiv id, or title + author). Also accepts any of: doi, isbn (a whole BOOK by "
            "ISBN-10 or ISBN-13 — search results show ISBNs for books and chapters), zotero_key "
            "(for Zotero-only items without a DOI), or url (for items visible on the web but "
            "without a DOI — typical for theses, reports, working papers, institutional documents). "
            "When multiple are provided, DOI wins. search_papers results now include a url "
            "field when no DOI is available.\n\n"
            "BOOKS: fetch_fulltext(isbn=...) reads the library copy first, then open-access "
            "copies of the book (via its DOI), then — if configured — a last-resort fallback "
            "service; the long text is navigable with sections/search_in_article like any "
            "article. A chapter (or proceedings paper) DOI that cannot be read on its own "
            "falls back to the WHOLE BOOK by its ISBN — library copy, the book's DOI through "
            "the open-access pipeline, Google Books, then the fallback service — returned "
            "flagged whole_volume with the chapter's title and printed pages, and cached as "
            "'isbn:<13 digits>' (never under the chapter DOI).\n\n"
            "DEFAULT WORKFLOW (mode='sections' — the default):\n"
            "1. Call with no mode argument — returns headings with TF-IDF keywords "
            "revealing what each section discusses.\n"
            "2. Call with mode='section' and the heading you need, OR use "
            "search_in_article to find specific terms.\n"
            "3. Use mode='range' with character offsets from sections or search results "
            "to read specific passages.\n\n"
            "Use mode='full' ONLY when you genuinely need the entire text (e.g. "
            "summarising a short paper end-to-end). For specific questions, "
            "sections → search → range is far more efficient.\n\n"
            "For multiple papers, use batch_sections instead — it fetches and surveys "
            "them all in parallel.\n\n"
            "WHEN SECTIONS ARE POOR: If mode='sections' returns very few sections "
            "(≤2) or the section keywords look uninformative, the cached source may be "
            "a poorly-structured PDF. Try source='html' to fetch a fresh copy of the "
            "publisher's article page via the stealth browser — HTML articles often have "
            "better section structure. The HTML result replaces the cache only if it has "
            ">1500 words and at least 3 parsed sections."
            "\n\nOn clients without MCP Tasks, slow retrieval may return a pending response. Acquisition continues through all configured sources; repeat the identical call to collect the result. The response wait never cancels retrieval."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ref": {
                    "type": "string",
                    "description": (
                        "Any identifier for the work, resolved against the Zotero library "
                        "first: a DOI (any case, doi: or doi.org form), Zotero item key, "
                        "zotero:// link, Better BibTeX citekey, URL, SSRN id ('SSRN 3867634'), "
                        "arXiv id ('2501.01234'), or a title, optionally with the first author's "
                        "surname and year ('Making Standards Stick Sandholtz 2012'), or an ISBN "
                        "('ISBN 978-0-19-881874-9'). When "
                        "several different library items match a title, they are listed with "
                        "their keys instead of guessing. Use this OR doi/zotero_key/url."
                    ),
                },
                "doi": {
                    "type": "string",
                    "description": "DOI of the paper (from search_papers results)",
                },
                "isbn": {
                    "type": "string",
                    "description": (
                        "ISBN-10 or ISBN-13 of a book (hyphens tolerated). Reads the whole book: "
                        "Zotero copy first, then open-access copies, then the fallback service."
                    ),
                },
                "fallback_file": {
                    "type": "string",
                    "description": (
                        "MD5 of a specific file listed by fallback_lookup, with doi or isbn: read "
                        "that copy instead of the automatically chosen one (another edition, "
                        "format or scan). Replaces the cached text for that identifier."
                    ),
                },
                "zotero_key": {
                    "type": "string",
                    "description": (
                        "Zotero item key — fallback for Zotero-only items that have no DOI. "
                        "Use this when search_papers returns a result with '★ IN ZOTERO' but no DOI."
                    ),
                },
                "url": {
                    "type": "string",
                    "description": (
                        "Direct URL to the article or its landing page. Use this when "
                        "the search result has no DOI but shows a URL field (common for "
                        "theses, institutional reports, working papers, OECD/ICO guidance). "
                        "The server will attempt a direct PDF download if the URL ends in "
                        ".pdf, then fall back to stealth-browser landing-page extraction. "
                        "Reuses the same HTML extraction pipeline as DOI landing pages."
                    ),
                },
                "use_proxy": {
                    "type": "boolean",
                    "description": "Route uncached fetches through institutional proxy",
                    "default": False,
                },
                "pages": {
                    "type": "string",
                    "description": "Optional page range for PDF sources, e.g. '1-5'. Default: all.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["full", "sections", "preview", "section", "range"],
                    "description": (
                        "What to return. "
                        "'sections' — CALL THIS FIRST (the default) — lists headings with TF-IDF keywords "
                        "showing what each section discusses; large gaps are automatically "
                        "filled with keyword-labelled navigation chunks. "
                        "'section' — returns a specific section by name (fuzzy-matched). "
                        "'preview' — abstract + first paragraph of each section. "
                        "'range' — character slice using range_start/range_end from the "
                        "offsets in sections output or search_in_article results. "
                        "'full' — returns everything (often 50,000+ chars for journal articles)."
                    ),
                    "default": "sections",
                },
                "section": {
                    "type": "string",
                    "description": (
                        "Section name to retrieve (used with mode='section'). "
                        "Fuzzy-matched against headings, e.g. 'introduction' or 'methods'."
                    ),
                },
                "expected_content_hash": {
                    "type": "string",
                    "description": "Text revision returned by semantic search. With range mode, rejects stale offsets so you can search again against the current extraction.",
                },
                "range_start": {
                    "type": "integer",
                    "description": "Start character offset (used with mode='range').",
                },
                "range_end": {
                    "type": "integer",
                    "description": "End character offset, exclusive (used with mode='range').",
                },
                "source": {
                    "type": "string",
                    "enum": ["auto", "html"],
                    "description": (
                        "Source override. 'auto' (default) uses the cache or best available "
                        "source. 'html' forces a fresh fetch of the publisher's article page "
                        "via the stealth browser, bypassing the PDF cache — use this when "
                        "the cached PDF has poor section structure (≤2 sections)."
                    ),
                    "default": "auto",
                },
                "save_to_zotero": {
                    "type": "boolean",
                    "description": (
                        "HeinOnline and ProQuest URLs only: after reading, save the work to "
                        "Zotero with the PDF that was read attached. A HeinOnline article is "
                        "saved as a journal article (journal, volume, issue, pages, Bluebook "
                        "cite in Extra); a ProQuest thesis as a thesis (university, degree, "
                        "place, date, pages, advisor, thesis number). Skipped when the "
                        "library already has it or the text failed the identity check."
                    ),
                    "default": False,
                },
            },
        },
    ),
    Tool(
        name="fetch_document",
        description=(
            "Read ANY document at a URL — PDF, Word (.docx), PowerPoint (.pptx), Excel "
            "(.xlsx/.xls), EPUB or CSV — as Markdown. Not limited to academic work: use it for "
            "reports, policy papers, guidance, judgments, consultation documents, slide decks "
            "and spreadsheets.\n\n"
            "USE THIS WHENEVER A LINK IS A FILE RATHER THAN A WEB PAGE. Web scrapers and "
            "fetch tools such as scrapling cannot parse PDFs or Office files; they return raw "
            "bytes that are unreadable. This tool downloads the file (plain HTTP, then the "
            "institutional proxy, then a stealth browser past Cloudflare-style blocks), "
            "converts it (PDFs through the server's PDF pipeline with heading detection and "
            "OCR for scans; Office files through markitdown), and caches it.\n\n"
            "NAVIGATION (same as fetch_fulltext): mode='auto' (default) returns short documents "
            "whole and longer ones as a section map with keywords and character offsets. Then "
            "read with mode='section' (heading name; PowerPoint slides are sections, Excel "
            "sheets are sections), mode='range' (range_start/range_end), or "
            "search_in_article(ref='<url>', terms=[...]). Repeat calls are served from cache.\n\n"
            "If the URL is an HTML page, its text is returned along with any PDF/Office links "
            "found on it — call this tool again on the link you want.\n\n"
            "ZOTERO: nothing is added unless save_to_zotero=true. Set it when the document is a "
            "source worth keeping for ongoing research or citing later; it creates a Zotero "
            "'document' item with the URL (and the PDF attached, for PDFs), skipping URLs "
            "already in the library. For scholarly articles with a DOI use fetch_fulltext, "
            "which verifies the text is the right paper."
            "\n\nOn clients without MCP Tasks, slow downloads may return a pending response while acquisition continues. Repeat the identical call to collect the document; pending does not mean inaccessible."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "http(s) URL of the document (or of a page that links to it).",
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "full", "sections", "preview", "section", "range"],
                    "default": "auto",
                    "description": (
                        "'auto' — whole text if short (≤20,000 chars), otherwise the section map. "
                        "'sections' — headings/slides/sheets with keywords and offsets. "
                        "'section' — one section by name (fuzzy). 'preview' — opening of each "
                        "section. 'range' — character slice. 'full' — everything (truncated at "
                        "the response limit; continue with mode='range')."
                    ),
                },
                "section": {"type": "string", "description": "Section/slide/sheet name for mode='section'."},
                "range_start": {"type": "integer", "description": "Start character offset for mode='range'."},
                "range_end": {"type": "integer", "description": "End character offset (exclusive) for mode='range'."},
                "use_proxy": {
                    "type": "boolean", "default": False,
                    "description": "Also try the institutional proxy (for paywalled or IP-restricted files).",
                },
                "refresh": {
                    "type": "boolean", "default": False,
                    "description": "Ignore the cached copy and download the document again.",
                },
                "save_to_zotero": {
                    "type": "boolean", "default": False,
                    "description": (
                        "Also save the document to the Zotero library (as a 'document' item with "
                        "its URL, or a 'report' item when Overton metadata is known; PDFs are "
                        "attached). Off by default."
                    ),
                },
                "policy_document_id": {
                    "type": "string",
                    "description": (
                        "Overton id of the policy document this URL belongs to (from "
                        "search_policy). Supplies its real title, issuing body and date."
                    ),
                },
            },
            "required": ["url"],
        },
    ),
    Tool(
        name="search_publication_text",
        description=(
            "Search the FULL TEXT of ~70% of the scholarly literature (Dimensions), "
            "including closed-access papers, to find works by what their BODY says — "
            "not only their title and abstract. Use it to find:\n"
            "  • who uses a term, phrase or concept: query='\"agonistic machine learning\"'\n"
            "  • papers discussing a provision or case: query='\"Article 22\" AND GDPR AND "
            "\"meaningful information\"'\n"
            "  • words near each other: query='\"cookie banner dark patterns\"~15' "
            "(all words within 15 words of each other)\n"
            "  • how a citing literature engages with a paper: cites_doi='10.x/y' with a "
            "query — only works citing that DOI whose text matches\n"
            "  • papers like a passage: similar_to='<a paragraph>' (concept-based, no query)\n\n"
            "Query language: \"exact phrase\", AND (default between words), OR, NOT, "
            "brackets, wildcard suffix (regulat*), \"words\"~N proximity. Operators "
            "in capitals.\n\n"
            "Ranked by Dimensions' text relevance (not reranked): body-text matches can "
            "be tangential, so read abstracts before relying on a hit. The total count "
            "is meaningful (how widely a phrase is used); by_year=true shows its use "
            "per year. Dimensions returns NO snippet of where the text matched: to see "
            "the passage, fetch_fulltext(doi=...) then search_in_article(doi=..., "
            "terms=[...]).\n\n"
            "For topic searches by keyword use search_papers, which merges several "
            "sources and reranks by relevance."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Full-text query (phrases, AND/OR/NOT, ~N proximity, wildcards).",
                },
                "cites_doi": {
                    "type": "string",
                    "description": "Only works that cite this DOI. Without a query, lists its citers.",
                },
                "similar_to": {
                    "type": "string",
                    "description": "A passage (a sentence to a few paragraphs): find publications on the same concepts. Replaces query.",
                },
                "search_in": {
                    "type": "string",
                    "enum": ["full_text", "full_text_exact", "title_abstract", "title"],
                    "default": "full_text",
                    "description": (
                        "'full_text' (default; stemmed), 'full_text_exact' (no stemming — "
                        "exact word forms, names, codes), 'title_abstract', 'title'."
                    ),
                },
                "types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["article", "chapter", "proceeding", "monograph", "preprint", "book"]},
                    "description": "Only these publication types.",
                },
                "start_year": {"type": "integer"},
                "end_year": {"type": "integer"},
                "sort": {
                    "type": "string",
                    "enum": ["relevance", "citations"],
                    "default": "relevance",
                },
                "by_year": {
                    "type": "boolean",
                    "default": False,
                    "description": "Add the number of matching works per year.",
                },
                "limit": {"type": "integer", "default": 15, "description": "Max results (max 50)."},
                "offset": {"type": "integer", "default": 0, "description": "Skip this many (paging)."},
            },
            "required": [],
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="search_policy",
        description=(
            "Search POLICY DOCUMENTS and trace how research is used in policy, via "
            "Overton: ~35 million documents from governments, parliaments and "
            "legislatures, regulators, central banks, intergovernmental bodies (OECD, "
            "WHO, World Bank, IMF, UN agencies, EU institutions) and think tanks, in "
            "many languages, with their reference lists mined for citations.\n\n"
            "Complements the scholarly sources (search_papers, get_citations), which "
            "do not index this grey literature or record citations from it. Four uses:\n"
            "  • query='...' — find policy documents on a topic. Full-text search; "
            "\"quoted phrases\", AND/OR/NOT and title:word work. Each hit shows the "
            "matching passage with its page.\n"
            "  • cites_doi='10.x/y' — POLICY UPTAKE of a paper: every policy document "
            "citing it, with the sentence that cites it and the page. Use to show "
            "real-world impact or how a finding has been used (or misused) by "
            "government.\n"
            "  • policy_document_id='...' — one document in detail, including the "
            "SCHOLARLY WORKS IT CITES (DOIs, flagged ★ when already in Zotero) — the "
            "evidence base behind a report. Follow them with get_paper/fetch_fulltext.\n"
            "  • kind='articles' with query — scholarly papers that policy cites, with "
            "their policy-citation counts (research with demonstrable policy reach).\n\n"
            "Filters: country (Overton's names: 'UK', 'USA', 'Germany', 'EU' for EU "
            "institutions, 'IGO' for intergovernmental bodies), source_type "
            "('government', 'think tank', 'igo', 'other'), source (an Overton source "
            "id from earlier results, e.g. 'adalovelace'), region ('EU27', 'OECD "
            "members', 'G20', 'Europe'...), language (ISO 639-3, e.g. 'eng', 'fra'), "
            "start_year/end_year.\n\n"
            "A topic query also searches ProQuest's POLICY FILE INDEX (think tanks, "
            "research institutes, IGOs and US government; through the institutional "
            "proxy) and lists reports Overton did not return, after Overton's list. "
            "Skipped when Overton-only filters (country, source, source_type, region, "
            "language) are set. Without an Overton key, only this Policy File search "
            "is available.\n\n"
            "FULL TEXT is not returned: read a document with fetch_document(url=..., "
            "policy_document_id=...) using the URL shown. Passing policy_document_id "
            "lets fetch_document title it correctly and, with save_to_zotero=true, "
            "save it as a Zotero report (institution, date, place) rather than a bare "
            "web document. Summaries shown are Overton's machine-generated "
            "descriptions — check the document before relying on them."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full-text search query."},
                "cites_doi": {
                    "type": "string",
                    "description": "List the policy documents that cite this DOI.",
                },
                "policy_document_id": {
                    "type": "string",
                    "description": "Show one Overton document in full, with its references.",
                },
                "kind": {
                    "type": "string",
                    "enum": ["documents", "articles"],
                    "default": "documents",
                    "description": (
                        "'documents' (default) — policy documents. 'articles' — scholarly "
                        "works cited by policy that match the query."
                    ),
                },
                "country": {"type": "string", "description": "Publisher country, e.g. 'UK', 'USA', 'EU', 'IGO'."},
                "source_type": {
                    "type": "string",
                    "description": "'government', 'think tank', 'igo' or 'other'.",
                },
                "source": {"type": "string", "description": "Overton source id, e.g. 'adalovelace'."},
                "region": {"type": "string", "description": "Source region, e.g. 'EU27', 'OECD members', 'G20'."},
                "language": {"type": "string", "description": "ISO 639-3 language code, e.g. 'eng'."},
                "start_year": {"type": "integer", "description": "Published in or after this year."},
                "end_year": {"type": "integer", "description": "Published in or before this year."},
                "sort": {
                    "type": "string",
                    "enum": ["relevance", "date", "citations"],
                    "description": (
                        "Default: relevance for a query, newest first for cites_doi. "
                        "'citations' applies to kind='articles' (most policy-cited first)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "description": "Results to show (max 50; Overton pages hold 50).",
                },
                "page": {
                    "type": "integer",
                    "default": 1,
                    "description": "Overton result page (50 per page) for going deeper.",
                },
            },
        },
    ),
    Tool(
        name="search_and_read",
        description=(
            "Combined: search for papers, then immediately fetch the FULL TEXT of "
            "the best match. Returns the complete article — often 50,000+ characters.\n\n"
            "Best for: short papers, or when you need a complete overview.\n\n"
            "For targeted questions about longer papers, prefer this workflow instead:\n"
            "  search_papers → batch_sections(dois=[...]) → search_in_article or "
            "  fetch_fulltext(mode='section').\n"
            "This avoids loading the entire text into context.\n\n"
            "QUERY TIPS: Pass KEYWORDS in query (for the lexical APIs) and the "
            "NATURAL-LANGUAGE intent in semantic_query (for the embedder + reranker), "
            "exactly as for search_papers. "
            "Example: query='CRISPR gene editing clinical trials', "
            "semantic_query='recent clinical breakthroughs using CRISPR gene editing in patients'."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Lexical keyword query for the external APIs.",
                },
                "semantic_query": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": (
                        "Natural-language intent for the semantic pipeline (string or "
                        "list of paraphrases). Optional; defaults to query."
                    ),
                },
                "result_index": {
                    "type": "integer",
                    "description": "Which search result to fetch (0-indexed, default 0)",
                    "default": 0,
                },
                "domain_hint": {
                    "type": "string",
                    "enum": ["auto", "law", "general"],
                    "description": (
                        "'auto' (default) switches law mode on when the query is clearly "
                        "legal (a case name, an Act, 'judicial review', 'tort', 'law review' "
                        "...) and says so in the output. 'law' forces it: OpenAlex's Law "
                        "subfield, HeinOnline, CORE's law-school repositories and Primo "
                        "law journals are added. Use it for legal scholarship whose wording "
                        "does not look legal. 'general' turns law mode off."
                    ),
                    "default": "auto",
                },
                "use_proxy": {
                    "type": "boolean",
                    "description": "Route through institutional proxy",
                    "default": False,
                },
                "semantic": {
                    "type": "boolean",
                    "description": (
                        "Include semantic Zotero hits in the candidate list. "
                        "Defaults to SEMANTIC_DEFAULT_ON (true)."
                    ),
                },
                "exclude_local": {
                    "type": "boolean",
                    "description": (
                        "Exclude papers already in your Zotero library from the "
                        "candidate list, so the fetched paper is one you don't already "
                        "have. Default false."
                    ),
                    "default": False,
                },
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="find_pdf_urls",
        description=(
            "List all available PDF URLs for a paper without downloading. "
            "Use this to check whether a paper is accessible before fetching, "
            "or to diagnose why fetch_fulltext failed for a particular DOI."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {"type": "string", "description": "DOI of the paper"},
            },
            "required": ["doi"],
        },
    ),
    Tool(
        name="search_zotero",
        description=(
            "Hybrid search of your Zotero library (user library + ALL group "
            "libraries). Fuses BM25 keyword ranking over title, authors, "
            "abstract, tags, venue, and fulltext with the semantic embedding "
            "index, so a query only has to satisfy one of the two to surface: "
            "lexical finds the paper you can name, semantic finds the paper you "
            "can only describe.\n\n"
            "Use search_papers with source='all' for broader cross-database search."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "limit": {"type": "integer", "description": "Max results", "default": 10},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="search_by_doi",
        description=(
            "Look up a paper in your Zotero library by DOI. Instant lookup "
            "when SQLite is configured — searches across ALL libraries "
            "including groups. The Zotero API cannot search by DOI, so "
            "this tool is critical for DOI-based workflows."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "DOI to search for (e.g. '10.1234/example')",
                },
            },
            "required": ["doi"],
        },
    ),
    Tool(
        name="list_zotero_libraries",
        description=(
            "List all Zotero libraries (your personal library and all group "
            "libraries) with item counts. Requires SQLite access."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="refresh_zotero_index",
        description=(
            "Rebuild the DOI index and the lexical (FTS5) search index from your "
            "Zotero library, and test all connections. Run after adding new papers "
            "to Zotero. Shows status of all backends: SQLite (preferred), local "
            "API, web API, and WebDAV."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "force_rebuild": {
                    "type": "boolean",
                    "description": (
                        "Rebuild the lexical index from scratch instead of updating "
                        "only items whose Zotero dateModified changed."
                    ),
                    "default": False,
                },
            },
        },
    ),
    Tool(
        name="browser_acquisition",
        description=("Request or monitor full-text acquisition through the user's persistent iMac browser. "
                     "Uses institutional access and Zotero publisher translators, prefers HTML, and queues "
                     "PDFs for the configured Zotero library without duplicate parents. On clients without MCP Tasks, request returns the queue entry immediately. "
                     "When needs_login/needs_review, tell the user to visit the iMac; resume only after they "
                     "finish. content_ready means fetch_fulltext can read it; Zotero saving is separate. "
                     "Actions: request (doi/url), status (optional id), resume/defer/cancel (id). "
                     "Defer preserves a paused request while freeing its worker for other papers.\n\n"
                     "action='handoff' (doi, optional url) instead asks the USER to save the article with "
                     "Zotero Connector in their own signed-in browser: it returns a link and steps to show "
                     "them. Their save syncs straight to their Zotero. Call handoff again with the same DOI "
                     "once they have saved it: state 'ready' means fetch_fulltext can now read it; "
                     "'waiting'/'syncing' means not yet. Prefer handoff when the user is at their computer."),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["request", "status", "resume", "defer", "cancel", "handoff"], "default": "status"},
            "doi": {"type": "string"}, "url": {"type": "string"}, "id": {"type": "string"}
        }},
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    Tool(
        name="zotero_import_status",
        description=(
            "Inspect recent Zotero auto-import attempts, startup write probe state, "
            "and persistent queue depth. Use this to diagnose silent import failures."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "How many recent attempts to show (default 20, max 50).",
                    "default": 20,
                },
            },
        },
    ),
    Tool(
        name="scite_enrich",
        description=(
            "Fetch Scite citation intelligence for a DOI: supporting/contrasting/"
            "mentioning tallies, total citations, and retraction/correction signal."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {"type": "string", "description": "Paper DOI."},
            },
            "required": ["doi"],
        },
    ),
    Tool(
        name="scite_check_retractions",
        description=(
            "Scan Zotero items (via SQLite shadow DB) for Scite retraction/correction "
            "notices. Optionally filter by collection key/name fragment."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "collection": {
                    "type": "string",
                    "description": "Optional Zotero collection key or name fragment.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max Zotero DOI items to scan (default 200, max 2000).",
                    "default": 200,
                },
            },
        },
    ),
    Tool(
        name="semantic_search_zotero",
        description=(
            "Semantic search over your Zotero library using the ChromaDB embedding index.\n\n"
            "Returns chunk-level hits (up to *k* unique items after reranking). "
            "Each result includes:\n"
            "  • item_key, doi, title, score, rerank_score, snippet\n"
            "  • verified char_start / char_end, with a content hash and passage id;\n"
            "    follow the supplied fetch_fulltext range call, including expected_content_hash.\n"
            "  • source: article_section, article_text, ft_cache or abstract.\n"
            "Offsets from older extractions are realigned to current text where possible; "
            "otherwise the hit remains available without an unsafe range link.\n\n"
            "A cross-encoder reranker (BAAI/bge-reranker-v2-m3) rescores the candidate "
            "pool before returning results. If the model is not loaded yet, "
            "bi-encoder ranking is used as a fallback.\n\n"
            "IMPORTANT: If semantic_index_status reports in_progress=true, the index "
            "is still being built and recall is partial — items not yet embedded will "
            "not appear in results. Fall back to search_zotero for known-item lookups "
            "during a build."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural language query."},
                "k": {
                    "type": "integer",
                    "description": "Number of unique items to return (default 10, max 50).",
                    "default": 10,
                },
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="semantic_index_status",
        description="Show semantic index status: last sync, model, item count, and cache path.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="semantic_index_rebuild",
        description=(
            "Sync or rebuild the semantic index.\n\n"
            "**Normal use (resume/incremental sync):** call with no arguments. "
            "This continues from where the last sync left off and never deletes existing vectors. "
            "On clients without MCP Tasks, the sync starts in the background. "
            "Use semantic_index_status to monitor that sync.\n\n"
            "**Force full rebuild (DESTRUCTIVE):** wipes the entire ChromaDB collection and "
            "re-embeds all ~500k chunks from scratch. This takes several days on typical hardware. "
            "ONLY do this if the embedding model has changed or the index is corrupt. "
            "Requires setting `confirm_wipe` to the exact string 'YES_WIPE_THE_ENTIRE_INDEX' — "
            "this is intentionally hard to type so an LLM cannot trigger it accidentally.\n\n"
            "Optional `provider` and `model` override the defaults from "
            "SEMANTIC_PROVIDER / SEMANTIC_MODEL for this run. Switching provider "
            "ALWAYS requires a force rebuild.\n\n"
            "Providers: local (sentence-transformers, any model id), openai "
            "(needs OPENAI_API_KEY; set OPENAI_BASE_URL for a local llama-server), "
            "gemini (needs GEMINI_API_KEY). Vectors are always stored locally."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "confirm_wipe": {
                    "type": "string",
                    "description": "Must be exactly 'YES_WIPE_THE_ENTIRE_INDEX' to perform a destructive full rebuild. Omit for normal incremental sync.",
                },
                "provider": {
                    "type": "string",
                    "description": "Embedding provider: local | openai | gemini. Defaults to SEMANTIC_PROVIDER.",
                },
                "model": {
                    "type": "string",
                    "description": "Arbitrary model id for the chosen provider. Defaults to SEMANTIC_MODEL.",
                },
                "fulltext": {
                    "type": "boolean",
                    "description": "Deprecated — has no effect. Chunk-level sync always reads ft-cache.",
                    "default": False,
                },
            },
        },
    ),
    Tool(
        name="search_in_article",
        description=(
            "Search within a cached article for specific terms or concepts. "
            "Returns a distribution heatmap showing WHERE each term concentrates "
            "across the paper, plus ranked text snippets with context and section "
            "attribution.\n\n"
            "Often the fastest way to answer a specific question — more efficient "
            "than reading full text or even whole sections. Works well even when "
            "section detection is poor.\n\n"
            "TIPS:\n"
            "- Use 2-5 varied terms with synonyms and abbreviations "
            "(e.g. 'algorithmic bias', 'discrimination', 'fairness', 'GDPR').\n"
            "- Multi-word phrases work: 'due diligence', 'surveillance capitalism'.\n"
            "- Follow up with fetch_fulltext(mode='range') using character offsets "
            "from results to read broader context around a match.\n\n"
            "The article must have been fetched previously via fetch_fulltext, "
            "batch_sections, or search_and_read."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "DOI of the article to search within",
                },
                "ref": {
                    "type": "string",
                    "description": (
                        "Instead of doi: any identifier accepted by fetch_fulltext's ref "
                        "(Zotero key, citekey, URL, SSRN/arXiv id, title + author)."
                    ),
                },
                "terms": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "1-5 search terms or short phrases. Each is searched "
                        "independently. Use varied phrasings for best coverage."
                    ),
                },
                "context_chars": {
                    "type": "integer",
                    "description": "Characters of context around each match (default 500, max 2000)",
                    "default": 500,
                },
                "max_matches_per_term": {
                    "type": "integer",
                    "description": "Maximum matches to return per term (default 3, max 10)",
                    "default": 3,
                },
            },
            "required": ["terms"],
        },
    ),
    Tool(
        name="batch_sections",
        description=(
            "Get section listings (with keywords) for multiple papers in one call. "
            "Slow fetches return per-DOI pending status after about 20 seconds and continue "
            "in the background. On clients without MCP Tasks, repeat a pending call to collect the results without restarting downloads. "
            "Uncached papers are automatically fetched in parallel — so this is also "
            "the fastest way to fetch and survey a batch of papers from search results.\n\n"
            "Returns a combined overview showing the structure, headings, and topic "
            "keywords for each paper. Much faster than calling fetch_fulltext "
            "repeatedly.\n\n"
            "Typical workflow: search_papers → batch_sections(dois=[...from results...]) "
            "→ read the sections listings → fetch_fulltext(mode='section') or "
            "search_in_article on the papers and sections you care about."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "DOIs to get sections for (up to 10, together with refs)",
                },
                "refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Any identifiers, as for fetch_fulltext's ref: Zotero keys, citekeys, "
                        "URLs, SSRN/arXiv ids or titles (+ author). Mixed freely with dois."
                    ),
                },
                "use_proxy": {
                    "type": "boolean",
                    "description": "Route uncached fetches through institutional proxy",
                    "default": False,
                },
            },
        },
    ),
    Tool(
        name="batch_search",
        description=(
            "Search for terms across multiple cached papers simultaneously. "
            "Returns a compact summary showing which papers mention which terms "
            "and where they concentrate — helping you quickly identify the most "
            "relevant paper for a specific concept before drilling in.\n\n"
            "Papers must have been fetched previously (use batch_sections to "
            "fetch and survey them first). Returns match counts and concentration "
            "patterns, not full snippets — use search_in_article on individual "
            "papers for detailed passages."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "DOIs to search across (up to 10)",
                },
                "terms": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "1-5 search terms or short phrases",
                },
            },
            "required": ["dois", "terms"],
        },
    ),
    Tool(
        name="search_in_corpus",
        description=(
            "Find the passages that discuss a concept across MANY cached papers "
            "at once, ranked best-first.\n\n"
            "This is the literature-review tool. Where search_in_article shows "
            "you where a term appears in ONE paper, and batch_search gives you "
            "match COUNTS across several, this returns the actual ranked "
            "PASSAGES across the whole set — so a paper with one strong, "
            "on-topic passage outranks one that mentions the term twenty times "
            "in passing.\n\n"
            "Scoring is BM25 over overlapping windows, so a natural-language "
            "query works better than a single keyword: 'how fairness metrics "
            "trade off against accuracy' beats 'fairness'.\n\n"
            "Papers must already be in the text cache — run batch_sections or "
            "fetch_fulltext on them first. Uncached DOIs are reported back, "
            "never silently fetched."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language description of the concept to find",
                },
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "DOIs of cached papers to search across",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max papers to return (default 10)",
                    "default": 10,
                },
                "max_passages": {
                    "type": "integer",
                    "description": "Passages per paper (default 3)",
                    "default": 3,
                },
            },
            "required": ["query", "dois"],
        },
    ),
    Tool(
        name="discover_related",
        description=(
            "Find work related to a set of seed papers using the citation graph "
            "rather than keywords.\n\n"
            "Give it 2-10 seed DOIs that define the territory you care about. It "
            "ranks candidates by three signals over the seed set:\n"
            "• shared references — papers your seeds jointly cite (the shared "
            "foundations)\n"
            "• shared citers — papers that cite several of your seeds (surveys, "
            "direct successors)\n"
            "• co-citation — papers repeatedly cited alongside your seeds (the "
            "same conversation, possibly different vocabulary)\n\n"
            "This is the systematic-review gap-finding step. It surfaces work "
            "that keyword search structurally cannot reach, because relevance "
            "here is defined by what authors cite, not what words they chose. "
            "Results already in your Zotero library are flagged, not removed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "seed_dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "2-10 seed DOIs defining the topic neighbourhood",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max related works to return (default 25)",
                    "default": 25,
                },
                "exclude_dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "DOIs to omit (e.g. results you've already seen)",
                },
            },
            "required": ["seed_dois"],
        },
    ),
    Tool(
        name="zotero_save_items",
        description=(
            "Save papers to your Zotero library (metadata only, no PDF).\n\n"
            "Closes the loop from discovery to library: run search_papers or "
            "discover_related, then save the external hits worth keeping. A DOI "
            "alone is enough — bibliographic metadata is pulled from Crossref or DataCite "
            "and the correct Zotero item type is inferred.\n\n"
            "Papers already in the library are SKIPPED, not duplicated. "
            "Requires a configured Zotero Web API key with write access or a "
            "writable local API."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "Papers to save (max 25)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "doi": {"type": "string"},
                            "title": {"type": "string"},
                            "authors": {"type": "array", "items": {"type": "string"}},
                            "year": {"type": "string"},
                            "venue": {"type": "string"},
                            "work_type": {"type": "string"},
                        },
                    },
                },
            },
            "required": ["items"],
        },
    ),
    Tool(
        name="export_citations",
        description=(
            "Render DOIs as a BibTeX or CSL-JSON bibliography, ready to paste "
            "into a manuscript or a reference manager.\n\n"
            "Metadata comes from your Zotero library when the paper is in it, "
            "otherwise from Crossref. Cite keys are surnameYEARfirstword, "
            "disambiguated on collision."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "DOIs to render",
                },
                "format": {
                    "type": "string",
                    "enum": ["bibtex", "csl-json"],
                    "description": "Output format (default bibtex)",
                    "default": "bibtex",
                },
            },
            "required": ["dois"],
        },
    ),
    Tool(
        name="submit_feedback",
        description=(
            "File a bug, a limitation or an engineering suggestion about this server "
            "into the durable queue a maintainer or coding agent reads and actions. "
            "Please use it.\n\n"
            "You see this system from an angle its users do not: you hit the tool "
            "contracts, the metadata sources and the retrieval paths directly, against "
            "real questions. If you only mention a problem in your reply, it dies with "
            "the conversation.\n\n"
            "REPORT AT THE LEVEL OF THE SYSTEM, NOT THE SYMPTOM. The valuable report is "
            "'fetch_fulltext returns the abstract with no indication the PDF fetch fell "
            "back, so a caller cannot tell a 200-word record from a full paper', not "
            "'the text was short'. Say what you were trying to do and the exact call "
            "(arguments included), what came back and what you expected, why it matters "
            "— what it would cost a researcher who trusted the answer — and where the "
            "fault seems to sit if you can tell.\n\n"
            "Worth reporting: a search whose filters cannot express the question; a DOI "
            "or ISBN that resolves to the wrong record; deduplication that merges "
            "distinct works or splits one; a citation count that disagrees across "
            "sources with no way to tell which is right; a result you could not tell "
            "was truncated or incomplete; a tool whose granularity fights the task. "
            "Batch several findings into one report. Never include credentials."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "maxLength": 300},
                "details": {"type": "string", "maxLength": 20000},
                "category": {"type": "string", "enum": ["bug", "reliability", "feature", "usability", "documentation", "other"]},
                "severity": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                "tool_name": {"type": "string"},
                "reproduction_steps": {"type": "array", "items": {"type": "string"}, "maxItems": 25},
                "expected_behavior": {"type": "string"},
                "actual_behavior": {"type": "string"},
                "client": {"type": "string", "description": "Client and version, if known"},
                "context": {"type": "string", "description": "Non-secret diagnostic context"},
            },
            "required": ["summary", "details"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    Tool(
        name="list_feedback",
        description=(
            "List feedback awaiting investigation, newest first — the maintainer/coding "
            "agent's work queue. Defaults to status='open'. Read one in full with "
            "get_feedback(id), then close it with update_feedback(id, status, "
            "resolution) once the underlying cause is fixed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["open", "triaged", "in_progress", "resolved", "wont_fix"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="get_feedback",
        description="Read one feedback item, including reproduction details.",
        inputSchema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="update_feedback",
        description=(
            "Update feedback triage status and record the resolution. Put the actual "
            "fix in 'resolution' — the commit, the changed function, or why it is "
            "wont_fix — so the next agent to read the queue can tell what was done."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "status": {"type": "string", "enum": ["open", "triaged", "in_progress", "resolved", "wont_fix"]},
                "resolution": {"type": "string"},
            },
            "required": ["id", "status"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    Tool(
        name="source_health",
        description=(
            "Check that each retrieval pathway still works by asking it a question with a "
            "known answer: Crossref, OpenAlex, Semantic Scholar, Unpaywall, scite, Primo, "
            "CORE, HeinOnline and ProQuest (through the library proxy), Overton, Google Books, the Zotero Web API, the "
            "fallback service (Mapping DB and Fallback URLs, nothing downloaded) and "
            "the Scrapling browser. full=true also downloads a CORE full text and a "
            "subscription PDF through the proxied browser (about 30 s more). Use it when "
            "results look thin, to tell 'nothing exists' from 'a source is down'. A daily "
            "run files a feedback item for each pathway that starts failing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "full": {"type": "boolean", "default": False},
                "only": {"type": "array", "items": {"type": "string"},
                         "description": "Probe names to run, e.g. ['heinonline']."},
            },
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="search_books",
        description=(
            "Search Google Books for BOOKS (monographs, edited volumes, textbooks, older and "
            "public-domain works) — a separate, opt-in search: search_papers covers articles and "
            "only some books, and Google's ranking (every edition and reprint) does not mix with "
            "it, so run both when a question needs books as well as articles. Design the query "
            "for books: a topic phrase plus fielded filters (title, author, subject, publisher). "
            "Editions sharing an ISBN are merged. Each hit shows its ISBN, whether it is in "
            "the Zotero library, and how to read it: fetch_fulltext(isbn=...) tries the library "
            "copy, open-access copies, then the fallback service if configured. Public-domain "
            "volumes without an ISBN are read with fetch_fulltext(url=<download link>)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text topic, e.g. 'platform regulation europe'."},
                "title": {"type": "string", "description": "Words that must be in the title (intitle:)."},
                "author": {"type": "string", "description": "Author name (inauthor:)."},
                "subject": {"type": "string", "description": "Subject category, e.g. 'Law' (subject:)."},
                "publisher": {"type": "string", "description": "Publisher (inpublisher:)."},
                "isbn": {"type": "string", "description": "Look up one ISBN."},
                "start_year": {"type": "integer"},
                "end_year": {"type": "integer"},
                "language": {"type": "string", "description": "Two-letter language code, e.g. 'en'."},
                "free_only": {"type": "boolean", "default": False,
                              "description": "Only free (mostly public-domain) e-books."},
                "order": {"type": "string", "enum": ["relevance", "newest"], "default": "relevance"},
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 40},
            },
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="fallback_lookup",
        description=(
            "List the files the fallback service holds for a DOI or ISBN, without downloading "
            "anything: format, size, listed title/author/year/language, and whether the "
            "listing flags problems. fetch_fulltext uses this service automatically as a last "
            "resort and picks the most machine-readable copy (EPUB, then PDF) whose title "
            "matches; use this tool when that choice was the wrong edition or scan, then call "
            "fetch_fulltext(doi|isbn=..., fallback_file=<md5>). A match on the identifier does "
            "not guarantee the same edition."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "identifier": {"type": "string", "description": "A DOI or an ISBN-10/13."},
                "kind": {"type": "string", "enum": ["doi", "isbn"],
                         "description": "Optional; detected from the identifier when omitted."},
                "format": {"type": "string", "description": "Only this format, e.g. 'pdf' or 'epub'."},
            },
            "required": ["identifier"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
]


TOOLS += [
    Tool(
        name="show_research_report",
        description=(
            "Show the user what this research task found, read, fetched, failed to fetch and sent "
            "to you, paper by paper, with Zotero status and citation actions. Call it at the end of "
            "a research task, or when the user asks what was read or why something could not be "
            "fetched. Pass the ledger_id(s) from earlier Academic results; since='2h' also includes "
            "recent calls made without one. Returns a short text summary; clients with MCP Apps "
            "also show an interactive report."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ledger_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 20,
                               "description": "Ledger ids ('L-…') from earlier Academic results."},
                "since": {"type": "string",
                          "description": "Also include ledgers active since this time: '2h', '30m', '1d' or ISO 8601."},
                "title": {"type": "string", "maxLength": 200, "description": "Optional report title."},
            },
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
    ),
    Tool(
        name="annotate_ledger",
        description=(
            "Mark which papers your answer actually relied on, so the research report can show a "
            "'Cited in answer' column. Identify papers by DOI or by the paper id from the report."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ledger_id": {"type": "string"},
                "used_in_answer": {"type": "array", "items": {"type": "string"}, "maxItems": 200,
                                   "description": "DOIs or paper ids ('p…')."},
                "notes": {"type": "string", "maxLength": 2000},
            },
            "required": ["ledger_id", "used_in_answer"],
            "additionalProperties": False,
        },
    ),
]

# ── The research report view (MCP Apps) ─────────────────────────────────
LEDGER_UI_URI = "ui://academic/ledger"
LEDGER_UI_MIME = "text/html;profile=mcp-app"
_APP_ONLY = {"ui": {"visibility": ["app"]}}
_IDS = {"type": "array", "items": {"type": "string", "maxLength": 20}, "minItems": 1, "maxItems": 200}
_LEDGERS = {"type": "array", "items": {"type": "string", "maxLength": 20}, "minItems": 1, "maxItems": 20}

for _tool in TOOLS:
    if _tool.name == "show_research_report":
        _tool.meta = {"ui": {"resourceUri": LEDGER_UI_URI}}

APP_TOOLS = [
    Tool(
        name="ledger_get",
        description="(Research report view only.) One page of ledger rows with summary counts.",
        inputSchema={
            "type": "object",
            "properties": {
                "ledger_ids": _LEDGERS,
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "page_size": {"type": "integer", "minimum": 10, "maximum": 100, "default": 50},
                "status": {"type": "array", "items": {"type": "string", "enum": [
                    "in_zotero", "cached", "fetched_now", "abstract_only", "failed", "pending", "found"]}},
                "q": {"type": "string", "maxLength": 200},
                "sort": {"type": "string", "enum": ["found", "title", "year", "status", "sent"], "default": "found"},
                "descending": {"type": "boolean", "default": False},
            },
            "required": ["ledger_ids"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
        _meta=_APP_ONLY,
    ),
    Tool(
        name="ledger_paper_detail",
        description="(Research report view only.) Stage history, discovery queries and deliveries for one paper.",
        inputSchema={
            "type": "object",
            "properties": {"ledger_ids": _LEDGERS, "paper_id": {"type": "string", "maxLength": 20}},
            "required": ["ledger_ids", "paper_id"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
        _meta=_APP_ONLY,
    ),
    Tool(
        name="zotero_recheck",
        description="(Research report view only.) Re-query Zotero for these papers: item and attachment present?",
        inputSchema={
            "type": "object",
            "properties": {"ledger_ids": _LEDGERS, "paper_ids": _IDS},
            "required": ["ledger_ids", "paper_ids"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "idempotentHint": True, "destructiveHint": False},
        _meta=_APP_ONLY,
    ),
    Tool(
        name="cite_biblatex",
        description="(Research report view only.) BibLaTeX for these papers.",
        inputSchema={
            "type": "object",
            "properties": {"ledger_ids": _LEDGERS, "paper_ids": _IDS},
            "required": ["ledger_ids", "paper_ids"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
        _meta=_APP_ONLY,
    ),
    Tool(
        name="cite_oscola_note",
        description="(Research report view only.) OSCOLA footnote (first-citation) form for these papers.",
        inputSchema={
            "type": "object",
            "properties": {"ledger_ids": _LEDGERS, "paper_ids": _IDS},
            "required": ["ledger_ids", "paper_ids"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
        _meta=_APP_ONLY,
    ),
    Tool(
        name="export_failed",
        description="(Research report view only.) DOIs, RIS or BibLaTeX text for these papers.",
        inputSchema={
            "type": "object",
            "properties": {"ledger_ids": _LEDGERS, "paper_ids": _IDS,
                           "format": {"type": "string", "enum": ["dois", "ris", "bib"]}},
            "required": ["ledger_ids", "paper_ids", "format"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True},
        _meta=_APP_ONLY,
    ),
]
APP_TOOL_NAMES = {t.name for t in APP_TOOLS}
TOOLS += APP_TOOLS

# Tools that do not take part in the research ledger: housekeeping, feedback,
# the OpenAI-compatible pair (fixed schemas) and the ledger's own tools.
NON_LEDGER_TOOLS = {
    "search", "fetch", "submit_feedback", "list_feedback", "get_feedback", "update_feedback",
    "source_health", "semantic_index_status", "semantic_index_rebuild", "refresh_zotero_index",
    "list_zotero_libraries", "zotero_import_status", "browser_acquisition",
    "show_research_report", "annotate_ledger", *APP_TOOL_NAMES,
}

_LEDGER_ID_PROPERTY = {
    "type": "string",
    "description": "Research ledger id ('L-…') from an earlier Academic result; pass it on every "
                   "call in the same research task. Omit on the first call: one is created.",
}
for _tool in TOOLS:
    if _tool.name not in NON_LEDGER_TOOLS:
        _tool.input_schema.setdefault("properties", {})["ledger_id"] = _LEDGER_ID_PROPERTY


async def list_tools() -> list[Tool]:
    # search_policy needs a personal Overton key; hide it rather than offer a
    # tool that can only fail.
    from . import fallback_service
    hidden = set()
    from . import proquest
    if not overton.available() and not proquest.available():
        hidden.add("search_policy")
    if not fallback_service.db_available():
        hidden.add("fallback_lookup")
    from . import google_books
    if not google_books.available():
        hidden.add("search_books")
    if not dimensions.available():
        hidden.add("search_publication_text")
    return [t for t in TOOLS if t.name not in hidden]


for tool in TOOLS:
    if tool.name in TASK_TOOLS:
        tool.description += " May run as a background MCP task on clients that support it; results arrive when complete."


_ui_clients_seen: set[tuple[str, bool]] = set()


def _note_client_ui_support(ctx) -> None:
    """Log, once per client, whether it advertises MCP Apps (io.modelcontextprotocol/ui)."""
    try:
        caps = getattr(ctx.session, "client_capabilities", None)
        ext = (getattr(caps, "extensions", None) or {}) if caps else {}
        params = getattr(ctx.session, "client_params", None)
        name = getattr(getattr(params, "client_info", None), "name", None) or "unknown"
        seen = (str(name)[:60], "io.modelcontextprotocol/ui" in ext)
        if seen not in _ui_clients_seen:
            _ui_clients_seen.add(seen)
            logger.info("tools/list from client %r; MCP Apps advertised: %s", seen[0], seen[1])
    except Exception:
        pass


async def _list_tools_rpc(ctx, params):
    _note_client_ui_support(ctx)
    return ListToolsResult(tools=await list_tools())


async def _call_tool_rpc(ctx, params):
    name = params.name
    arguments = params.arguments or {}
    tool = next((tool for tool in await list_tools() if tool.name == name), None)
    if tool:
        try:
            jsonschema.validate(arguments, tool.input_schema)
        except jsonschema.ValidationError as exc:
            return _error_result(f"Input validation error: {exc.message}")

    owner = mcp_tasks.owner(ctx)
    requested_ledger = arguments.pop("ledger_id", None) if name not in NON_LEDGER_TOOLS else None

    async def run_tool():
        if name in NON_LEDGER_TOOLS or tool is None:
            if name in ("show_research_report", "annotate_ledger"):
                return await _ledger_tool(name, arguments, owner)
            if name in APP_TOOL_NAMES:
                return await _app_tool(name, arguments, owner)
            return await _plain_tool()
        from . import ledger
        max_chars = (tool.meta or {}).get("anthropic/maxResultSizeChars") if tool else None
        scope, token = ledger.begin_call(name, owner, requested_ledger, arguments, max_chars)
        result = None
        try:
            result = await _plain_tool()
        finally:
            content = list(result.content) if result is not None else []
            deliveries = _deliveries_of(content)
            if result is not None and scope is not None:
                line = f"ledger: {scope.ledger_id}" + (f" ({scope.note})" if scope.note else "")
                content = _strip_ledger_meta(content)
                content = _append_line(content, line)
                # Never mutate the handler's object: it may be cached or shared.
                result = result.model_copy(update={"content": content})
            chars = sum(len(getattr(c, "text", "") or "") for c in content)
            ledger.end_call(scope, token, chars, bool(result is None or result.is_error), deliveries)
        return result

    async def _plain_tool():
        result = await call_tool(name, arguments)
        if isinstance(result, CallToolResult):
            return result
        if tool and tool.output_schema is not None:
            return _error_result("Output validation error: outputSchema defined but no structured output returned")
        return CallToolResult(content=list(result))

    eligible = name in TASK_TOOLS or name == "fetch_pdf"
    if name == "browser_acquisition":
        eligible = arguments.get("action") in ("request", "handoff")
    if not eligible or not mcp_tasks.supports_tasks(ctx):
        return await run_tool()

    server_info = server.server_info_stamp

    async def task_work():
        result = (await run_tool()).model_dump(by_alias=True, mode="json", exclude_none=True)
        result = serialize_server_result("tools/call", mcp_tasks.PROTOCOL, result)
        result.setdefault("_meta", {}).setdefault("io.modelcontextprotocol/serverInfo", server_info)
        return result

    group = "research"
    if name == "semantic_index_rebuild":
        group = "index"
    elif name == "browser_acquisition" and arguments["action"] == "request":
        group = "browser"
    elif name in {"fetch_fulltext", "fetch_pdf", "fetch_document", "batch_sections", "search_and_read"}:
        group = "retrieval"
    interruptible = name not in ("zotero_save_items", "semantic_index_rebuild", "refresh_zotero_index")
    return await ctx.lifespan_context.submit(
        mcp_tasks.owner(ctx), name, fetch_jobs.request_key(name, arguments).split(":", 1)[1],
        task_work, group=group, interruptible=interruptible,
    )


def _ledger_ui_meta() -> dict:
    return {"ui": {
        # The view gets every byte through this server's tools: no network at all.
        "csp": {"connectDomains": [], "resourceDomains": [], "frameDomains": [], "baseUriDomains": []},
        "permissions": {"clipboardWrite": {}},
        "prefersBorder": True,
    }}


def _ledger_ui_html() -> str:
    path = Path(__file__).parent / "ledger_view_dist" / "index.html"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>Research report</title></head>"
                "<body><p>The research report view has not been built on this server "
                "(src/academic_mcp/ledger_view: npm run build).</p></body></html>")


async def _list_resources_rpc(ctx, params):
    from mcp.types import ListResourcesResult, Resource
    return ListResourcesResult(resources=[Resource(
        uri=LEDGER_UI_URI, name="research_report_view", title="Research report",
        description="Interactive report of what a research task found, read and sent to the model.",
        mimeType=LEDGER_UI_MIME, _meta=_ledger_ui_meta(),
    )])


async def _read_resource_rpc(ctx, params):
    from mcp.types import ReadResourceResult, TextResourceContents
    if str(params.uri) != LEDGER_UI_URI:
        raise MCPError(code=-32002, message=f"Resource not found: {params.uri}")
    return ReadResourceResult(contents=[TextResourceContents(
        uri=LEDGER_UI_URI, mimeType=LEDGER_UI_MIME, text=_ledger_ui_html(), _meta=_ledger_ui_meta(),
    )])


from mcp.types import ReadResourceRequestParams  # noqa: E402

server.add_request_handler("resources/list", PaginatedRequestParams, _list_resources_rpc)
server.add_request_handler("resources/read", ReadResourceRequestParams, _read_resource_rpc)
server.extensions["io.modelcontextprotocol/ui"] = {}
server.add_request_handler("tools/list", PaginatedRequestParams, _list_tools_rpc)
server.add_request_handler("tools/call", CallToolRequestParams, _call_tool_rpc)
mcp_tasks.register(server)


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
    try:
        if name == "search":
            return await _handle_compat_search(arguments)
        elif name == "fetch":
            return await _handle_compat_fetch(arguments)
        elif name == "search_papers":
            return await _handle_search(arguments)
        elif name == "get_paper":
            return await _handle_get_paper(arguments)
        elif name == "get_citations":
            return await _handle_get_citations(arguments)
        elif name == "get_references":
            return await _handle_get_references(arguments)
        elif name == "get_citation_tree":
            return await _handle_get_citation_tree(arguments)
        elif name == "get_book_chapters":
            return await _handle_get_book_chapters(arguments)
        elif name in ("fetch_fulltext", "fetch_pdf"):
            return await _handle_fetch_pdf(arguments)
        elif name == "fetch_document":
            return await _handle_fetch_document(arguments)
        elif name == "search_policy":
            return await _handle_search_policy(arguments)
        elif name == "search_publication_text":
            return await _handle_search_publication_text(arguments)
        elif name == "search_and_read":
            return await _handle_search_and_read(arguments)
        elif name == "find_pdf_urls":
            return await _handle_find_pdf_urls(arguments)
        elif name == "search_zotero":
            return await _handle_search_zotero(arguments)
        elif name == "search_by_doi":
            return await _handle_search_by_doi(arguments)
        elif name == "list_zotero_libraries":
            return await _handle_list_libraries(arguments)
        elif name == "refresh_zotero_index":
            return await _handle_refresh_zotero_index(arguments)
        elif name == "browser_acquisition":
            import json
            from . import browser_acquisition
            action = arguments.get("action", "status")
            if action == "request":
                if ctx := mcp_tasks.current_task.get():
                    result = await _wait_for_browser_acquisition(ctx, arguments)
                else:
                    result = await browser_acquisition.request_acquisition(arguments.get("doi"), arguments.get("url"))
            elif action == "status":
                result = await browser_acquisition.status(arguments.get("id"))
            elif action == "handoff":
                from . import desktop_handoff
                result = await desktop_handoff.handoff(arguments.get("doi"), arguments.get("url"))
            elif action in {"resume", "defer", "cancel"}:
                if not arguments.get("id"):
                    raise ValueError("Job id is required")
                result = await browser_acquisition.control(arguments["id"], action)
            else:
                raise ValueError("Unknown acquisition action")
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        elif name == "zotero_import_status":
            return await _handle_zotero_import_status(arguments)
        elif name == "scite_enrich":
            return await _handle_scite_enrich(arguments)
        elif name == "scite_check_retractions":
            return await _handle_scite_check_retractions(arguments)
        elif name == "semantic_search_zotero":
            return await _handle_semantic_search_zotero(arguments)
        elif name == "semantic_index_status":
            return await _handle_semantic_index_status(arguments)
        elif name == "semantic_index_rebuild":
            return await _handle_semantic_index_rebuild(arguments)
        elif name == "search_in_article":
            return await _handle_search_in_article(arguments)
        elif name == "batch_sections":
            return await _handle_batch_sections(arguments)
        elif name == "batch_search":
            return await _handle_batch_search(arguments)
        elif name == "search_in_corpus":
            return await _handle_search_in_corpus(arguments)
        elif name == "discover_related":
            return await _handle_discover_related(arguments)
        elif name == "zotero_save_items":
            return await _handle_zotero_save_items(arguments)
        elif name == "export_citations":
            return await _handle_export_citations(arguments)
        elif name == "submit_feedback":
            return _json_result(await asyncio.to_thread(feedback.submit, arguments))
        elif name == "list_feedback":
            items = await asyncio.to_thread(
                feedback.list_items,
                arguments.get("status", "open"),
                arguments.get("limit", 20),
            )
            return _json_result({"feedback": items})
        elif name == "get_feedback":
            item = await asyncio.to_thread(feedback.get, arguments["id"])
            return _json_result(item or {"error": "not_found", "id": arguments["id"]})
        elif name == "search_books":
            return await _handle_search_books(arguments)
        elif name == "fallback_lookup":
            return await _handle_fallback_lookup(arguments)
        elif name == "source_health":
            from . import source_health
            results = await source_health.run(
                full=bool(arguments.get("full")), only=arguments.get("only") or None)
            return [TextContent(type="text", text=source_health.format_report(results))]
        elif name == "update_feedback":
            item = await asyncio.to_thread(
                feedback.update,
                arguments["id"],
                arguments["status"],
                arguments.get("resolution", ""),
            )
            return _json_result(item)
        else:
            return _error_result(f"Unknown tool: {name}")
    except Exception as e:
        logger.exception("Tool %s failed", name)
        return _error_result(str(e))


# ---------------------------------------------------------------------------
# Handler implementations
# ---------------------------------------------------------------------------

def _json_result(value: dict[str, Any]) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(value, ensure_ascii=False))]


async def _wait_for_browser_acquisition(ctx, arguments):
    from . import browser_acquisition

    try:
        result = await browser_acquisition.request_acquisition(
            arguments.get("doi"), arguments.get("url"), mcp_task=ctx.task_id,
        )
        if not result.get("id"):
            return result
        job_id = result["id"]
        while result and result["state"] in {"queued", "claimed", "needs_login", "needs_review", "deferred"}:
            phase = result["state"].replace("_", " ")
            detail = result.get("message")
            if result["state"] in {"needs_login", "needs_review"}:
                detail = (detail + ". " if detail else "") + "Complete the action on the acquisition desktop and resume there."
            await ctx.report(f"Desktop browser — {phase}" + (f": {detail}" if detail else ""))
            await asyncio.sleep(3)
            result = await browser_acquisition.status(job_id)
        if result is None:
            raise ValueError(f"Desktop browser acquisition {job_id} is unavailable")
        return result
    except asyncio.CancelledError:
        await browser_acquisition.cancel_task_acquisition(ctx.task_id)
        raise


def _error_result(message: str) -> CallToolResult:
    """Return a protocol-level tool error so clients do not treat it as success."""
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        isError=True,
    )


def _strip_ledger_meta(content: list) -> list:
    out = []
    for item in content:
        meta = getattr(item, "meta", None)
        if isinstance(item, TextContent) and meta and DELIVERY_META in meta:
            rest = {k: v for k, v in meta.items() if k != DELIVERY_META}
            item = TextContent(type="text", text=item.text, _meta=rest or None)
        out.append(item)
    return out


def _append_line(content: list, line: str) -> list:
    """Append a line to the last text item (or add one)."""
    for i in range(len(content) - 1, -1, -1):
        item = content[i]
        if isinstance(item, TextContent):
            content[i] = TextContent(type="text", text=(item.text.rstrip("\n") + "\n\n" + line), _meta=item.meta)
            return content
    return content + [TextContent(type="text", text=line)]


_STATUS_ORDER = {"failed": 0, "pending": 1, "abstract_only": 2, "found": 3,
                 "fetched_now": 4, "cached": 5, "in_zotero": 6}


def _compact_row(row: dict) -> dict:
    """A table row for the view: enough to render, no stage histories."""
    sent = row["sent"]
    return {
        "paper_id": row["paper_id"], "ledger_id": row["ledger_id"], "doi": row["doi"],
        "title": (row["title"] or "")[:300], "authors": row["authors"][:3],
        "authors_more": max(0, len(row["authors"]) - 3), "year": row["year"],
        "venue": (row["venue"] or "")[:160] or None, "url": row["url"], "status": row["status"],
        "queries": row["queries"][:3], "queries_more": max(0, len(row["queries"]) - 3),
        "sources": row["sources"][:6], "best_rank": row["best_rank"],
        "last_stage": row["last_stage"], "last_reason": row["last_reason"],
        "zotero": {**row["zotero"], "uri": _zotero_uri(row["zotero"])},
        "sent": {k: sent[k] for k in ("kind", "pct", "body_chars", "total_chars", "server_truncated",
                                       "client_risk", "deliveries")}
                | {"sections_sent": sent["sections_sent"][:12], "sections_omitted": sent["sections_omitted"][:12],
                   "n_sent": len(sent["sections_sent"]), "n_omitted": len(sent["sections_omitted"])},
        "retraction": row["retraction"], "cited_in_answer": row["cited_in_answer"],
    }


def _zotero_uri(z: dict) -> str | None:
    from . import ledger_actions
    return ledger_actions.zotero_uri(z.get("item_key"), z.get("library"))


def _ledger_page(owner: str, args: dict) -> dict:
    from . import ledger
    report = ledger.build_report(owner, args.get("ledger_ids") or [])
    rows = report["rows"]
    wanted = set(args.get("status") or [])
    if wanted:
        rows = [r for r in rows if r["status"] in wanted]
    q = (args.get("q") or "").strip().lower()
    if q:
        rows = [r for r in rows if q in " ".join(
            [r["title"] or "", r["doi"] or "", " ".join(r["authors"]), r["venue"] or "", " ".join(r["queries"])]
        ).lower()]
    sort = args.get("sort") or "found"
    keys = {
        "title": lambda r: (r["title"] or "").lower(),
        "year": lambda r: str(r["year"] or ""),
        "status": lambda r: _STATUS_ORDER.get(r["status"], 9),
        "sent": lambda r: (r["sent"]["pct"] or 0, r["sent"]["body_chars"]),
    }
    if sort in keys:
        rows = sorted(rows, key=keys[sort])
    if args.get("descending"):
        rows = list(reversed(rows))
    size = int(args.get("page_size") or 50)
    pages = max(1, -(-len(rows) // size))
    page = min(max(1, int(args.get("page") or 1)), pages)
    failed_ids = [r["paper_id"] for r in report["rows"] if r["status"] == "failed"]
    title = None
    if report["ledger_ids"]:
        t = ledger.store()._query("SELECT title FROM ledgers WHERE id = ?", (report["ledger_ids"][0],))
        title = t[0]["title"] if t else None
    return {
        "schemaVersion": ledger.SCHEMA_VERSION, "ledger_ids": report["ledger_ids"], "title": title,
        "generated_at": report["generated_at"], "counts": report["counts"],
        "papers_total": report["papers_total"], "queries": report["queries"][:50],
        "calls": report["calls"], "calls_flagged": report["calls_flagged"],
        "saved_to_zotero": report["saved_to_zotero"],
        "matching": len(rows), "page": page, "pages": pages, "page_size": size,
        "rows": [_compact_row(r) for r in rows[(page - 1) * size: page * size]],
        "failed_ids": failed_ids[:500],
        "pending": report["counts"]["pending"],
    }


async def _app_tool(name: str, args: dict, owner: str) -> CallToolResult:
    """Tools only the research report view calls. Results are small JSON."""
    from . import ledger, ledger_actions
    ledger_ids = args.get("ledger_ids") or []
    owned = await asyncio.to_thread(ledger.store().owned_ledgers, owner, ledger_ids, None)
    if not owned:
        return _error_result("Unknown ledger.")
    try:
        if name == "ledger_get":
            data = await asyncio.to_thread(_ledger_page, owner, {**args, "ledger_ids": owned})
            summary = f"{data['matching']} of {data['papers_total']} papers (page {data['page']}/{data['pages']})."
        elif name == "ledger_paper_detail":
            data = await asyncio.to_thread(ledger.paper_detail, owner, owned, args["paper_id"])
            if data is None:
                return _error_result("Paper not in this report.")
            summary = f"{len(data['events'])} events for {args['paper_id']}."
        elif name == "zotero_recheck":
            data = await ledger_actions.zotero_recheck(owner, owned, args["paper_ids"])
            summary = f"{data['now_with_attachment']} of {len(data['results'])} now have a PDF in Zotero."
        elif name == "cite_biblatex":
            data = await ledger_actions.cite_biblatex(owner, owned, args["paper_ids"])
            summary = f"BibLaTeX for {len(data['entries'])} paper(s)."
        elif name == "cite_oscola_note":
            data = await ledger_actions.cite_oscola_note(owner, owned, args["paper_ids"])
            summary = f"OSCOLA notes for {len(data['entries'])} paper(s)."
        else:  # export_failed
            data = await ledger_actions.export_papers(owner, owned, args["paper_ids"], args["format"])
            summary = f"{data['format']} export of {data['count']} paper(s)."
    except ledger_actions.ActionError as exc:
        return _error_result(str(exc))
    return CallToolResult(content=[TextContent(type="text", text=summary)], structured_content=data)


async def _fill_untitled(owner: str, ledger_ids: list[str]) -> None:
    """Papers known only by DOI (a fetch that failed) get a title from Crossref."""
    from . import ledger
    todo = await asyncio.to_thread(ledger.untitled_dois, owner, ledger_ids)
    if not todo:
        return
    from .core.export import _hit_for_doi
    sem = asyncio.Semaphore(6)

    async def one(lid, doi):
        async with sem:
            try:
                hit = await asyncio.wait_for(_hit_for_doi(doi), timeout=8)
            except Exception:
                return
        if hit:
            await asyncio.to_thread(ledger.fill_metadata, lid, doi, {
                "title": hit.title, "authors": hit.authors, "year": hit.year, "venue": hit.venue})

    await asyncio.gather(*(one(lid, doi) for lid, doi in todo))


async def _ledger_tool(name: str, args: dict, owner: str) -> CallToolResult:
    from . import ledger
    if name == "show_research_report":
        await _fill_untitled(owner, args.get("ledger_ids") or [])
        try:
            report = await asyncio.to_thread(
                ledger.build_report, owner, args.get("ledger_ids") or [], args.get("since"))
        except ValueError as exc:
            return _error_result(str(exc))
        if not report["ledger_ids"] and not args.get("since"):
            return _error_result(
                "No ledger to report on: pass ledger_ids from earlier Academic results "
                "(the 'ledger: L-…' line), or since='2h'.")
        title = (args.get("title") or "").strip() or None
        if title:
            for lid in report["ledger_ids"]:
                await asyncio.to_thread(ledger.store().set_title, lid, title)
        return CallToolResult(
            content=[TextContent(type="text", text=ledger.summary_text(report, title))],
            structured_content={
                "schemaVersion": ledger.SCHEMA_VERSION, "ledger_ids": report["ledger_ids"],
                "title": title, "counts": report["counts"], "papers_total": report["papers_total"],
            },
        )
    # annotate_ledger
    lid = args["ledger_id"].strip()
    s = ledger.store()
    if await asyncio.to_thread(s.owner_of, lid) != owner:
        return _error_result(f"Unknown ledger {lid}.")
    wanted = [str(x).strip() for x in args.get("used_in_answer") or [] if str(x).strip()]
    by_doi = {}
    for row in await asyncio.to_thread(s.papers, [lid]):
        if row["doi"]:
            by_doi[row["doi"]] = row["paper_id"]
    pids, unknown = [], []
    for w in wanted:
        if ledger.PAPER_ID_RE.match(w):
            pids.append(w)
        elif ledger.normalize_doi(w) in by_doi:
            pids.append(by_doi[ledger.normalize_doi(w)])
        else:
            unknown.append(w)
    n = await asyncio.to_thread(s.annotate, lid, pids, True, args.get("notes"))
    text = f"Marked {n} paper(s) as cited in the answer (ledger {lid})."
    if unknown or n < len(pids):
        text += f" Not in this ledger: {', '.join(unknown[:10]) or str(len(pids) - n) + ' id(s)'}."
    return CallToolResult(content=[TextContent(type="text", text=text)])


def _compat_id(hit: Any) -> tuple[str, str] | None:
    if hit.doi:
        doi = zotero._normalize_doi(hit.doi)
        return f"doi:{doi}", f"https://doi.org/{doi}"
    if hit.url:
        encoded = base64.urlsafe_b64encode(hit.url.encode()).decode().rstrip("=")
        return f"url:{encoded}", hit.url
    return None


async def _handle_compat_search(args: dict) -> CallToolResult:
    query = (args.get("query") or "").strip()
    if not query:
        payload = {"results": []}
    else:
        from .core import fetch_jobs
        _, hits = await fetch_jobs.wait_for_result(
            fetch_jobs.request_key("compat-search", {"query": query}),
            lambda: _collect_search_results({"query": query, "limit": 10, "source": "all"}), 0)
        results = []
        seen: set[str] = set()
        for hit in hits:
            identity = _compat_id(hit)
            if not identity or identity[0] in seen:
                continue
            seen.add(identity[0])
            results.append({"id": identity[0], "title": hit.title, "url": identity[1]})
            if len(results) >= 10:
                break
        payload = {"results": results}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structuredContent=payload,
    )


async def _handle_compat_fetch(args: dict) -> CallToolResult:
    try:
        from .core import fetch as core_fetch
        from .core.types import ArticleId
    except ImportError:
        from academic_mcp.core import fetch as core_fetch
        from academic_mcp.core.types import ArticleId

    item_id = (args.get("id") or "").strip()
    if item_id.startswith("doi:"):
        doi = item_id[4:]
        article_id = ArticleId(doi=doi)
        canonical_url = f"https://doi.org/{doi}"
    elif item_id.startswith("url:"):
        encoded = item_id[4:]
        encoded += "=" * (-len(encoded) % 4)
        try:
            canonical_url = base64.urlsafe_b64decode(encoded).decode()
        except Exception as exc:
            raise ValueError("invalid URL result id") from exc
        article_id = ArticleId(url=canonical_url)
    else:
        # Accept a bare DOI for clients/users that persist only the identifier.
        doi = zotero._normalize_doi(item_id)
        article_id = ArticleId(doi=doi)
        canonical_url = f"https://doi.org/{doi}"

    from .core import fetch_jobs
    _, article = await fetch_jobs.wait_for_result(
        fetch_jobs.request_key("compat-fetch", article_id.model_dump()),
        lambda: core_fetch.fetch_article(article_id, mode="full"), 0)
    if article.error and not article.text:
        raise ValueError(article.error)
    title = str(article.metadata.get("title") or article.doi or item_id)
    payload = {
        "id": item_id,
        "title": title,
        "text": article.text,
        "url": canonical_url,
        "metadata": {
            "doi": article.doi,
            "source": article.source,
            "word_count": article.word_count,
            "section_detection": article.section_detection,
            "truncated": article.truncated,
        },
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structuredContent=payload,
    )

async def _handle_zotero_import_status(args: dict) -> list[TextContent]:
    limit = max(1, min(int(args.get("limit", 20)), 50))
    status = await zotero_import.get_import_status(limit=limit)

    lines = [
        "Zotero auto-import status",
        "=" * 40,
        f"Enabled: {status.get('auto_import_enabled')}",
        f"Local API enabled: {status.get('local_api_enabled')}",
        f"Web API configured: {status.get('web_api_configured')}",
        f"Attachment backend: {status.get('attachment_backend')}",
        f"Queue depth: {status.get('queue_count')}",
    ]

    probe = status.get("write_probe") or {}
    lines.append(
        "Write probe: "
        f"state={probe.get('state')}"
        f", status={probe.get('status_code')}"
        f", checked_at={probe.get('checked_at')}"
    )
    if probe.get("message"):
        lines.append(f"Probe detail: {probe['message']}")

    for pending in status.get("pending_imports") or []:
        lines.append(
            f"Pending: {pending['doi']} | attempts={pending['attempts']}"
            f" | next={pending['run_after']} | {pending['last_error']}"
        )

    attempts = status.get("recent_attempts") or []
    lines.append("\nRecent attempts:")
    if not attempts:
        lines.append("  (none)")
    else:
        for a in attempts[-limit:]:
            err = f" | error={a.get('error')}" if a.get("error") else ""
            lines.append(
                f"  - {a.get('timestamp')} | {a.get('doi')} | {a.get('stage')} | {a.get('status')}{err}"
            )

    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_scite_enrich(args: dict) -> list[TextContent]:
    doi = (args.get("doi") or "").strip()
    if not doi:
        return [TextContent(type="text", text="scite_enrich requires a DOI.")]

    tallies = await scite.get_scite_tallies(doi)
    papers = await scite.get_scite_papers_batch([doi])
    paper = papers.get(zotero._normalize_doi(doi)) or papers.get(doi) or {}
    retracted = scite.paper_has_retraction_notice(paper)

    if not tallies and not paper:
        return [TextContent(type="text", text=f"No Scite data found for DOI: {doi}")]

    lines = [
        f"Scite for DOI: {doi}",
        "=" * 40,
    ]
    if tallies:
        lines.append(f"Citing publications: {tallies.get('citing', 0)}")
        lines.append(f"Supporting: {tallies.get('supporting', 0)}")
        lines.append(f"Contrasting: {tallies.get('contrasting', 0)}")
        lines.append(f"Mentioning: {tallies.get('mentioning', 0)}")
        lines.append(f"Total statements: {tallies.get('total', 0)}")
    lines.append(f"Retraction/correction signal: {retracted}")

    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_scite_check_retractions(args: dict) -> list[TextContent]:
    limit = max(1, min(int(args.get("limit", 200)), 2000))
    collection = (args.get("collection") or "").strip() or None

    items = await zotero_sqlite.list_items_with_doi(limit=limit, collection=collection)
    if not items:
        scope = f" in collection '{collection}'" if collection else ""
        return [TextContent(type="text", text=f"No DOI-bearing Zotero items found{scope}.")]

    doi_to_item: dict[str, dict] = {}
    for it in items:
        doi = zotero._normalize_doi(it.get("doi") or "")
        if doi:
            doi_to_item[doi] = it

    papers = await scite.get_scite_papers_batch(list(doi_to_item.keys()))
    flagged: list[dict] = []
    for doi, paper in papers.items():
        if scite.paper_has_retraction_notice(paper):
            it = doi_to_item.get(zotero._normalize_doi(doi))
            if it:
                flagged.append({
                    "doi": it.get("doi"),
                    "item_key": it.get("item_key"),
                    "title": it.get("title") or "(untitled)",
                })

    from . import ledger
    for row in flagged:
        ledger.note_retraction(doi=row["doi"], status="notice",
                               detail="scite retraction/correction notice", only_existing=True)
    lines = [
        f"Scanned {len(doi_to_item)} DOI-bearing Zotero items.",
        f"Flagged by Scite retraction/correction notices: {len(flagged)}",
    ]
    if flagged:
        lines.append("=" * 40)
        for row in flagged[:200]:
            lines.append(f"- {row['title']}")
            lines.append(f"  DOI: {row['doi']}")
            lines.append(f"  Zotero key: {row['item_key']}")

    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_semantic_search_zotero(args: dict) -> list[TextContent]:
    query = (args.get("query") or "").strip()
    k = max(1, min(int(args.get("k", 10)), 50))
    if not query:
        return [TextContent(type="text", text="semantic_search_zotero requires a query.")]

    try:
        from .core import semantic as core_semantic
        from .semantic_index import SemanticIndexUnavailable
    except ImportError:
        from academic_mcp.core import semantic as core_semantic
        from academic_mcp.semantic_index import SemanticIndexUnavailable

    try:
        unique_hits = await core_semantic.semantic_search_zotero(query, k=k)
    except SemanticIndexUnavailable as e:
        return [TextContent(type="text", text=str(e))]

    if not unique_hits:
        return [TextContent(type="text", text="No semantic hits found. Build the index with semantic_index_rebuild first.")]

    lines = [f"Semantic Zotero hits for: {query}", "=" * 50]
    for i, h in enumerate(unique_hits, start=1):
        lines.append(f"[{i}] {h.title or '(untitled)'}")
        score_str = f"score={h.score:.4f}"
        if h.rerank_score is not None:
            score_str += f" | rerank={h.rerank_score:.4f}"
        lines.append(f"    key={h.item_key} | {score_str}")
        if h.doi:
            lines.append(f"    DOI: {h.doi}")
        if h.offsets_valid:
            lines.append(
                f"    chunk: chars {h.char_start or 0}–{h.char_end or 0} "
                f"(chunk {(h.chunk_idx or 0)+1}/{h.chunk_count or 1})"
            )
            _ident = f"doi='{h.doi}'" if h.doi else f"zotero_key='{h.item_key}'"
            lines.append(
                f"    → fetch_fulltext({_ident}, mode='range', "
                f"range_start={h.char_start or 0}, range_end={h.char_end or 0}, expected_content_hash='{h.content_hash}')"
            )
        elif h.chunk_source != "abstract":
            lines.append("    Passage offsets need realignment; fetch this work, then search_in_article for the quoted terms.")
        if h.snippet:
            lines.append(f"    {h.snippet[:220]}")
        lines.append("")
    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_semantic_index_status(args: dict) -> list[TextContent]:
    try:
        from .semantic_index import SemanticIndexUnavailable, get_semantic_index
    except ImportError:
        from academic_mcp.semantic_index import SemanticIndexUnavailable, get_semantic_index

    try:
        status = await get_semantic_index().status()
    except SemanticIndexUnavailable as e:
        return [TextContent(type="text", text=str(e))]

    # Mirror freshness watermark — written by zotero-sync.sh after each
    # successful rsync.  Present only in the networked deployment.
    try:
        import time as _time
        from pathlib import Path as _Path
        watermark = _Path(zotero_sqlite.sqlite_config.db_path).parent / ".last-sync"
        if watermark.exists():
            status["mirror_last_sync_utc"] = watermark.read_text().strip()
            status["mirror_age_seconds"] = int(_time.time() - watermark.stat().st_mtime)
    except Exception:
        pass

    from . import zotero_catalog, zotero_api_mirror
    status["metadata_catalog"] = await asyncio.to_thread(zotero_catalog.status)
    if zotero_api_mirror.enabled():
        status["zotero_api_mirror"] = await asyncio.to_thread(zotero_api_mirror.status)
    return [TextContent(type="text", text=json.dumps(status, indent=2))]


async def _handle_semantic_index_rebuild(args: dict) -> list[TextContent]:
    confirm_wipe = args.get("confirm_wipe", "")
    force_rebuild = confirm_wipe == "YES_WIPE_THE_ENTIRE_INDEX"
    provider = args.get("provider") or None
    model = args.get("model") or None

    if args.get("confirm_wipe") and not force_rebuild:
        return [TextContent(type="text", text=(
            "confirm_wipe value did not match. To perform a full destructive rebuild, "
            "set confirm_wipe to exactly 'YES_WIPE_THE_ENTIRE_INDEX'. "
            "To resume an incremental sync, call with no arguments."
        ))]

    try:
        from .semantic_index import SemanticIndexUnavailable, get_semantic_index
    except ImportError:
        from academic_mcp.semantic_index import SemanticIndexUnavailable, get_semantic_index

    global _semantic_empty_hint_shown
    _semantic_empty_hint_shown = False

    if ctx := mcp_tasks.current_task.get():
        return await _run_semantic_index_task(ctx, get_semantic_index, force_rebuild, provider, model)

    if _core_bg._semantic_sync_task and not _core_bg._semantic_sync_task.done():
        if force_rebuild:
            _core_bg._semantic_sync_task.cancel()
        else:
            return [TextContent(type="text", text=(
                "A sync is already running in the background. "
                "Use semantic_index_status to check progress."
            ))]

    async def _runner() -> None:
        try:
            await get_semantic_index().sync(
                force_rebuild=force_rebuild,
                include_fulltext=False,
                provider=provider,
                model=model,
            )
        except SemanticIndexUnavailable as e:
            logger.warning("semantic_index_rebuild background task: %s", e)
        except Exception as e:
            logger.exception("semantic_index_rebuild background task failed: %s", e)

    _core_bg._semantic_sync_task = asyncio.create_task(_runner())

    if force_rebuild:
        msg = (
            "Full index wipe started in the background. "
            "All existing vectors have been deleted and re-embedding has begun. "
            "This will take several days. Use semantic_index_status to monitor progress."
        )
    else:
        msg = (
            "Incremental sync started in the background. "
            "New and updated chunks will be embedded; existing vectors are preserved. "
            "Use semantic_index_status to monitor progress."
        )
    return [TextContent(type="text", text=msg)]


async def _run_semantic_index_task(ctx, get_index, force_rebuild, provider, model):
    existing = _core_bg._semantic_sync_task
    if existing and not existing.done() and not force_rebuild:
        return [TextContent(type="text", text="A semantic index sync is already running.")]

    index = get_index()

    async def sync():
        while existing and not existing.done() and not ctx.cancelled():
            await asyncio.wait({existing}, timeout=1)
        if ctx.cancelled():
            return {}
        return await index.sync(
            force_rebuild=force_rebuild, provider=provider, model=model, cancelled=ctx.cancelled,
        )

    job = asyncio.create_task(sync())
    _core_bg._semantic_sync_task = job
    try:
        await ctx.report("Preparing Zotero items for semantic indexing")
        while not job.done():
            await asyncio.wait({job}, timeout=5)
            if not job.done():
                state = index._load_status()
                if state.get("in_progress"):
                    phase = state.get("phase", "indexing").replace("_", " ")
                    if phase == "indexing":
                        phase += f" {state.get('items_indexed', 0)}/{state.get('items_to_index', 0)} items"
                    await ctx.report(f"Semantic index — {phase}")
        if job.cancelled():
            ctx.stop.set()
            raise MCPError(code=-32603, message="A newer request interrupted the semantic index rebuild")
        state = job.result()
    finally:
        if not job.done():
            ctx.stop.set()
            await asyncio.wait({job})
    return [TextContent(type="text", text=(
        f"Semantic index {'rebuild' if force_rebuild else 'sync'} finished. "
        f"Indexed {state.get('items_indexed', 0)} items; {state.get('count', 0)} chunks in the index."
    ))]


async def _collect_search_results(
    args: dict, diagnostics: dict | None = None
) -> list[dict]:
    """Thin wrapper: delegates to core.search.search_papers."""
    try:
        from .core import search as core_search
    except ImportError:
        from academic_mcp.core import search as core_search

    return await core_search.search_papers(
        query=args["query"],
        limit=min(args.get("limit", 5), 20),
        source=args.get("source", "all"),
        start_year=args.get("start_year"),
        end_year=args.get("end_year"),
        venue=args.get("venue"),
        domain_hint=args.get("domain_hint", "auto"),
        include_scite=bool(args.get("include_scite", False)),
        semantic=args.get("semantic"),
        semantic_query=args.get("semantic_query"),
        exclude_local=bool(args.get("exclude_local", False)),
        diagnostics=diagnostics,
    )


def _law_mode_note(diag: dict) -> str:
    """One line saying law mode switched itself on, and why."""
    reason = diag.get("law_auto_reason")
    if not reason:
        return ""
    return (f"Law mode on automatically (the query {reason}): HeinOnline, CORE law "
            "repositories, OpenAlex Law and Primo law journals were searched too. "
            "Pass domain_hint='general' to turn it off.\n")


def _format_diagnostics(diag: dict) -> str:
    """Render per-source timings and hit counts as a compact footer."""
    timings = dict(diag.get("timings") or {})
    counts = diag.get("counts") or {}
    if not timings:
        return ""

    text = "\n" + "─" * 60 + "\nDIAGNOSTICS (sources run in parallel; total is wall clock)\n"
    total = timings.pop("total", None)

    for name in sorted(timings, key=lambda k: timings[k], reverse=True):
        ms = timings[name] * 1000
        hits = counts.get(name)
        if hits is None:
            detail = ""
        elif hits < 0:
            detail = "  FAILED"
        else:
            detail = f"  {hits} hit(s)"
        text += f"  {name:<18} {ms:>7.0f} ms{detail}\n"

    if total is not None:
        text += f"  {'TOTAL':<18} {total * 1000:>7.0f} ms  → {diag.get('merged', 0)} merged\n"
    return text


def _authors_str(authors: list) -> str:
    if not authors:
        return "Unknown"
    names = authors[:3]
    s = ", ".join(names)
    if len(authors) > 3:
        s += f" +{len(authors)-3} more"
    return s


def _render_search_hit(i: int, r, current_year: int) -> str:
    """Render a single SearchHit as the indented text block used in listings."""
    # Header line with index, title, and availability badges
    badges = []
    if r.in_zotero:
        badges.append("★ IN ZOTERO")
    if r.has_oa_pdf:
        badges.append("OA")
    if r.retracted:
        badges.append("RETRACTED")
    elif r.scite and r.scite.retracted:
        badges.append("RETRACTED?")
    _wt = (r.work_type or "").lower()
    if _wt == "book-chapter":
        badges.append("CHAPTER")
    elif _wt in ("book", "edited-book", "monograph", "reference-book"):
        badges.append("BOOK")
    elif _wt in ("dissertation", "thesis"):
        badges.append("THESIS")
    badge_str = f"  [{', '.join(badges)}]" if badges else ""
    text = f"[{i}] {r.title}{badge_str}\n"

    # Metadata
    text += f"    Authors: {_authors_str(r.authors)}\n"
    if r.year:
        text += f"    Year: {r.year}"
        if r.citations:
            text += f"  |  Citations: {r.citations}"
        text += "\n"
    if r.venue:
        law_note = (
            "  [law review — HeinOnline, via the institutional proxy]" if "heinonline" in r.found_in
            else "  [law review — via Primo/HeinOnline]" if "primo_law" in r.found_in
            else "  [law-school repository — via CORE]" if "core_law" in r.found_in
            else "  [via the institutional proxy]" if "proquest_theses" in r.found_in
            else ""
        )
        text += f"    Venue: {r.venue}{law_note}\n"
    if _wt == "book-chapter" and r.container_title and r.container_title != r.venue:
        text += f"    In book: {r.container_title}\n"
    if r.doi:
        text += f"    DOI: {r.doi}\n"
    if r.isbns:
        _isbn_label = "ISBN" if _wt in ("book", "edited-book", "monograph", "reference-book") else "Volume ISBN"
        text += f"    {_isbn_label}: {', '.join(r.isbns[:3])}\n"
    if r.policy_citations:
        text += f"    Policy: cited by {r.policy_citations} policy document(s) (Overton)\n"
    if r.fcr is not None or r.recent_citations:
        _dm = []
        if r.fcr is not None:
            _dm.append(f"FCR {r.fcr:g}")
        if r.recent_citations:
            _dm.append(f"{r.recent_citations:,} citations in the last 2 years")
        text += f"    Dimensions: {' · '.join(_dm)}\n"
    text += f"    Sources: {', '.join(r.found_in)}\n"
    if r.semantic_similarity is not None:
        text += f"    Relevance: {r.semantic_similarity:.3f}\n"
    if r.semantic_zotero_score is not None:
        text += f"    Semantic Zotero score: {r.semantic_zotero_score:.3f}\n"
    if r.scite:
        s = r.scite
        text += (
            "    Scite: "
            f"citing={s.citing} | "
            f"supporting={s.supporting} | "
            f"contrasting={s.contrasting} | "
            f"mentioning={s.mentioning}"
        )
        if s.retracted:
            text += "  [retraction/correction signal]"
        text += "\n"

    # Legal citation line (cases/legislation/bills) — free text before abstract.
    if r.reference_note:
        text += f"    {r.reference_note}\n"

    # Abstract / Preview
    abstract = r.abstract or ""
    if abstract:
        if len(abstract) > 400:
            abstract = abstract[:400] + "..."
        text += f"\n    {abstract}\n"

    # Best-matching passages from semantic search (no extra compute).
    if r.semantic_snippets:
        text += f"\n    ❝ {r.semantic_snippets[0]} ❞\n"
        for extra in r.semantic_snippets[1:]:
            text += f"    ❝ {extra} ❞\n"

    # URL line — shown only for DOI-less items so the LLM can pass it to
    # fetch_fulltext.  When a DOI is present it's already the canonical handle.
    if r.url and not r.doi:
        text += f"    URL: {r.url}\n"
    if r.openalex_id and not r.doi:
        text += (
            f"    OpenAlex: {r.openalex_id} — no DOI; use get_citations/get_references"
            f"(openalex_id=\"{r.openalex_id}\")\n"
        )
    if r.in_zotero and r.zotero_key:
        text += f"    Zotero key: {r.zotero_key}\n"

    # Follow-up action guidance
    text += "\n    → "
    if r.doi:
        if r.in_zotero:
            text += f"Full text available. Call fetch_fulltext(doi=\"{r.doi}\", mode=\"sections\") to explore."
        elif r.primo_oa_url:
            text += f"Open access via library. Call fetch_fulltext(doi=\"{r.doi}\", mode=\"sections\") to explore."
        elif r.has_oa_pdf:
            text += f"Open access PDF available. Call fetch_fulltext(doi=\"{r.doi}\", mode=\"sections\") to explore."
        elif r.primo_proxy_url:
            text += f"Available via institutional access: {r.primo_proxy_url}"
        else:
            text += f"May need proxy. Call fetch_fulltext(doi=\"{r.doi}\", use_proxy=true, mode=\"sections\") to explore."
    elif r.in_zotero and r.zotero_key:
        text += (
            f"No DOI, but in Zotero. Call fetch_fulltext(zotero_key=\"{r.zotero_key}\", "
            "mode=\"sections\") to read the library copy."
        )
    elif r.isbns:
        text += (
            f"No DOI, but an ISBN. Call fetch_fulltext(isbn=\"{r.isbns[0]}\", mode=\"sections\") "
            "to read the whole book."
        )
    elif r.url and "proquest_theses" in r.found_in:
        text += (
            f"Thesis, full text on ProQuest. Call fetch_fulltext(url=\"{r.url}\", mode=\"sections\") "
            "to read it; add save_to_zotero=true to keep it as a Zotero thesis with the PDF."
        )
    elif r.url:
        text += (
            f"No DOI, but URL available. "
            f"Call fetch_fulltext(url=\"{r.url}\", mode=\"sections\") to explore."
        )
    else:
        text += "No DOI — full text retrieval not available for this result."

    # Expansion hint: for promising older papers, nudge toward citation-graph
    # exploration — often more productive than another keyword search.
    try:
        _yr = int(r.year) if r.year else None
    except (TypeError, ValueError):
        _yr = None
    _sim = r.semantic_similarity
    _cites = r.citations or 0
    _looks_strong = (i == 0) or (isinstance(_sim, (int, float)) and _sim >= 0.3) or _cites >= 20
    if r.doi and _yr and _yr <= current_year - 1 and _looks_strong:
        text += (
            f"\n    ⇢ Promising + {current_year - _yr}yr old: consider "
            f"get_citations(doi=\"{r.doi}\") to see what built on it. "
            "Pass exclude_dois=[the DOIs below] to skip results you've already seen, "
            "and use BROADER keywords than this query to pull in adjacent work."
        )
    # Book/chapter navigation hints
    if r.doi and _wt == "book-chapter":
        text += (
            f"\n    ⇢ Book chapter: get_book_chapters(doi=\"{r.doi}\") lists "
            "the sibling chapters in the same volume — often a richer topical "
            "neighbourhood than keyword search."
        )
    elif r.doi and _wt in ("book", "edited-book", "monograph", "reference-book"):
        text += (
            f"\n    ⇢ Book: get_book_chapters(doi=\"{r.doi}\") drills down into "
            "the individual chapters (each has its own DOI and can be fetched separately). "
            "Prefer this to fetching the whole book — chapter PDFs are usually the only "
            "thing publishers host, and sectioning works much better per-chapter."
        )
    if r.isbns and (r.doi or (r.in_zotero and r.zotero_key)):
        text += (
            f"\n    ⇢ Whole {'book' if _wt in ('book', 'edited-book', 'monograph', 'reference-book') else 'volume'}: "
            f"fetch_fulltext(isbn=\"{r.isbns[0]}\")."
        )
    text += "\n\n"
    return text


async def _handle_search(args: dict) -> list[TextContent]:
    from .core import fetch_jobs
    import os
    key = fetch_jobs.request_key("mcp-search", args)
    done, result = await fetch_jobs.wait_for_result(
        key, lambda: _search_response(args), float(os.getenv("SEARCH_RESPONSE_WAIT_SECONDS", "25")))
    if done:
        return result
    return [TextContent(type="text", text=(
        f"⏳ Comprehensive search continues ({fetch_jobs.describe(key)}). Job: {key}. "
        "Repeat search_papers with the same arguments to collect the complete merged results. "
        "Slow sources are still being consulted; this is not an empty result or a failure."))]


async def _search_response(args: dict) -> list[TextContent]:
    global _semantic_empty_hint_shown

    query = args["query"]
    include_scite = bool(args.get("include_scite", False))
    exclude_local = bool(args.get("exclude_local", False))
    want_diagnostics = bool(args.get("diagnostics", False))
    limit = min(int(args.get("limit", 5)), 20)
    if "semantic" in args and args["semantic"] is not None:
        use_semantic = bool(args["semantic"])
    else:
        use_semantic = config.semantic_default_on

    diag: dict = {}
    policy_task = None
    pf_task = None
    if args.get("include_policy") and overton.available():
        policy_task = asyncio.ensure_future(overton.search_documents(
            query,
            start_year=args.get("start_year"),
            end_year=args.get("end_year"),
        ))
    if args.get("include_policy"):
        pf_task = _policyfile_task(query, args.get("start_year"), args.get("end_year"), n=5)
    results = await _collect_search_results(args, diagnostics=diag)
    policy_text = ""
    if args.get("include_policy"):
        if policy_task is not None or pf_task is None:
            policy_text = await _policy_section(policy_task, query, min(limit, 5))
        seen: set[str] = set()
        if policy_task is not None and policy_task.done() and not policy_task.exception():
            seen = {_title_key(d.title) for d in policy_task.result().documents[:min(limit, 5)]}
        policy_text += await _policyfile_section(pf_task, 3, seen)

    # ── Format output as RAG-friendly text ────────────────────────
    if not results:
        text = f"No papers found for '{query}'.\n" + _law_mode_note(diag) + policy_text
        if diag.get("venue_unresolved"):
            text += f"The requested venue '{diag['venue_unresolved']}' could not be resolved in OpenAlex; the search was not broadened.\n"
        elif args.get("venue"):
            text += f"No merged records matched venue '{args['venue']}'.\n"
        if want_diagnostics:
            text += "\n" + _format_diagnostics(diag)
        return [TextContent(type="text", text=text)]

    text = f"Found {len(results)} papers for '{query}':\n" + _law_mode_note(diag)

    # Enrichment status block — shown when caller requested scite or semantic.
    if include_scite or use_semantic:
        _status_parts: list[str] = []
        if include_scite:
            _with_doi = sum(1 for r in results if r.doi)
            _enriched = sum(1 for r in results if r.scite)
            _status_parts.append(f"scite: {_enriched}/{_with_doi} enriched")
        _sem_empty_hint = ""
        if use_semantic:
            try:
                from .semantic_index import get_semantic_index
            except ImportError:
                from academic_mcp.semantic_index import get_semantic_index
            try:
                _sem_st = get_semantic_index()._load_status()
                _sem_count = int(_sem_st.get("count") or 0)
                # One-time hint when the user has semantic on but nothing indexed.
                if _sem_count <= 0 and not _sem_st.get("in_progress") and not _semantic_empty_hint_shown:
                    _sem_empty_hint = (
                        "\nTip: semantic Zotero search is enabled but your index is empty — "
                        "run `semantic_index_rebuild` to populate it. "
                        "(Disable globally with SEMANTIC_DEFAULT_ON=false, or pass semantic=false.)\n"
                    )
                    _semantic_empty_hint_shown = True
                if _sem_st.get("in_progress"):
                    _upserted = int(_sem_st.get("upserted") or 0)
                    _pending = int(_sem_st.get("pending") or 0)
                    _total = _upserted + _pending
                    _pct = (100 * _upserted / _total) if _total else 0
                    _age = (
                        f"build in progress — "
                        f"{_upserted:,}/{_total:,} chunks ({_pct:.1f}%) embedded"
                    )
                else:
                    _last_sync = _sem_st.get("last_sync") or ""
                    if _last_sync:
                        from datetime import datetime as _dt2, timezone as _tz2
                        _delta = _dt2.now(_tz2.utc) - _dt2.fromisoformat(_last_sync)
                        _h = int(_delta.total_seconds() // 3600)
                        if _h < 1:
                            _age = f"synced {int(_delta.total_seconds() // 60)}m ago"
                        elif _h < 24:
                            _age = f"synced {_h}h ago"
                        else:
                            _age = f"synced {int(_h // 24)}d ago"
                    else:
                        _age = "not synced yet — run semantic_index_rebuild"
                _status_parts.append(f"semantic: {_sem_count:,} items, {_age}")
            except Exception:
                _status_parts.append("semantic: unavailable")
        if _status_parts:
            text += f"[{' | '.join(_status_parts)}]\n"
        if _sem_empty_hint:
            text += _sem_empty_hint

    text += "=" * 60 + "\n\n"

    from datetime import datetime as _dt
    _current_year = _dt.now().year

    # Partition into two parallel lists so locally-held papers can't crowd out
    # material that only exists externally. The core pipeline already deduped by
    # DOI (an external hit matching a library DOI is folded into the local entry
    # and flagged in_zotero), so the external list is automatically the
    # zotero-removed set. Each list is capped at `limit` independently.
    if exclude_local:
        # Core already dropped in_zotero hits; render a single external list.
        sections = [("EXTERNAL RESULTS (local library excluded)", results[:limit])]
    else:
        local = [r for r in results if r.in_zotero][:limit]
        external = [r for r in results if not r.in_zotero][:limit]
        sections = [
            ("★ LOCAL RESULTS (in your Zotero library)", local),
            ("EXTERNAL RESULTS (not in your library — deduplicated by DOI)", external),
        ]

    # Policy citations for every shown paper: one Overton batch (two calls per
    # 50 DOIs), skipped if it takes too long.
    policy_note = ""
    if overton.available() and args.get("policy_counts", True):
        shown = [r for _, hits in sections for r in hits if r.doi]
        counts = await overton.batch_counts([r.doi for r in shown])
        if counts:
            for r in shown:
                r.policy_citations = counts.get(overton.normalize_doi(r.doi), 0)
            cited = sum(1 for r in shown if r.policy_citations)
            policy_note = (
                f"Policy citations (Overton): {cited} of {len(shown)} papers with DOIs are cited "
                "in policy documents — see search_policy(cites_doi=...).\n\n"
            )
    text += policy_note

    displayed: list = []
    for heading, hits in sections:
        text += f"{heading} — {len(hits)} shown\n"
        text += "─" * 60 + "\n\n"
        if not hits:
            empty = (
                "    (nothing in your Zotero library matched)\n\n"
                if heading.startswith("★")
                else "    (no external results beyond what's already in your library)\n\n"
            )
            text += empty
            continue
        for i, r in enumerate(hits):
            text += _render_search_hit(i, r, _current_year)
            displayed.append(r)

    # Ledger: only what the model was shown (each list is capped at limit).
    from . import ledger
    ledger.note_discovery(displayed, query, abstracts_sent=True, abstract_chars=400, filters={
        k: args[k] for k in ("source", "start_year", "end_year", "venue", "domain_hint", "semantic", "limit")
        if args.get(k) is not None})

    # Footer: ready-to-paste exclude_dois list for citation-based widening.
    _result_dois = [r.doi for r in displayed if r.doi]
    if _result_dois:
        text += "─" * 60 + "\n"
        text += "To widen via citations without repeats, copy this list as exclude_dois:\n"
        text += json.dumps(_result_dois) + "\n"
        text += (
            "Or pass them as seed_dois to discover_related to find work these "
            "papers jointly cite and are jointly cited with.\n"
        )

    text += policy_text
    if want_diagnostics:
        text += _format_diagnostics(diag)

    return [TextContent(type="text", text=text)]


async def _handle_get_paper(args: dict) -> list[TextContent]:
    identifier = args["identifier"]

    try:
        from .core import paper as core_paper
    except ImportError:
        from academic_mcp.core import paper as core_paper

    # Policy uptake runs alongside the metadata lookup (Overton is ~1-2 s).
    uptake_task = (
        asyncio.ensure_future(overton.uptake_line_or_none(identifier))
        if overton.available() and "10." in identifier else None
    )
    dims_task = (
        asyncio.ensure_future(dimensions.metrics_line_or_none(identifier))
        if dimensions.available() and "10." in identifier else None
    )
    info = await core_paper.get_paper(identifier)
    doi = info.doi or identifier

    text = f"Paper: {info.title}\n"
    text += f"DOI: {doi}\n"

    if info.s2_id:
        text += f"\nSemantic Scholar ID: {info.s2_id}\n"
        text += f"Authors: {', '.join(info.authors)}\n"
        text += f"Year: {info.year}\n"
        text += f"Venue: {info.venue}\n"
        text += f"Citations: {info.citation_count}\n"
        text += f"References: {info.reference_count}\n"
        if info.tldr:
            text += f"\nTL;DR: {info.tldr}\n"
        if info.abstract:
            text += f"\nAbstract:\n{info.abstract}\n"
    elif info.authors:
        text += f"\nAuthors: {', '.join(info.authors)}\n"
        text += f"Year: {info.year}\n"
        text += f"Citations: {info.citation_count}\n"
        if info.abstract:
            text += f"\nAbstract:\n{info.abstract}\n"

    # Book / chapter drill hint
    oa_type = info.oa_type or ""
    if oa_type in _CHAPTER_TYPES:
        text += "\nType: book chapter"
        if info.oa_container:
            text += f" in \"{info.oa_container}\""
        text += f"\n→ See sibling chapters: get_book_chapters(doi=\"{doi}\")\n"
    elif oa_type in _BOOK_TYPES:
        text += (
            "\nType: book\n"
            f"→ List chapters: get_book_chapters(doi=\"{doi}\") — fetch individual "
            "chapters rather than the whole book PDF.\n"
        )
    if (oa_type in _CHAPTER_TYPES or oa_type in _BOOK_TYPES or oa_type.startswith("proceedings")) \
            and doi.startswith("10."):
        try:
            from . import fallback_service
            work = await apis.crossref_work(doi) or {}
            isbns = [i for i in dict.fromkeys(
                fallback_service.normalize_isbn(x) for x in work.get("ISBN") or []) if i]
        except Exception:
            isbns = []
        if isbns:
            text += (f"ISBN{'s' if len(isbns) > 1 else ''}: {', '.join(isbns[:3])}\n"
                     f"→ Whole {'book' if oa_type in _BOOK_TYPES else 'volume'}: "
                     f"fetch_fulltext(isbn=\"{isbns[0]}\")\n")

    if info.pdf_urls:
        text += "\nAvailable PDF URLs:\n"
        for p in info.pdf_urls:
            text += f"  [{p.source}] {p.url}\n"
    else:
        text += "\nNo open access PDF URLs found.\n"
        if not info.is_oa:
            text += "Paper appears to be behind a paywall. Try with use_proxy=true.\n"

    if uptake_task is None and info.doi and overton.available():
        uptake_task = asyncio.ensure_future(overton.uptake_line_or_none(info.doi))
    if dims_task is None and info.doi and dimensions.available():
        dims_task = asyncio.ensure_future(dimensions.metrics_line_or_none(info.doi))
    if dims_task is not None:
        dims_line = await dims_task
        if dims_line:
            text += "\n" + dims_line + "\n"
    if uptake_task is not None:
        uptake = await uptake_task
        if uptake:
            text += "\n" + uptake + "\n"

    return [TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# Citation graph tool helpers & handlers
# ---------------------------------------------------------------------------

def _normalize_exclude_dois(exclude_dois: list[str] | None) -> set[str]:
    """Normalize user-supplied DOIs for filtering (lowercase, strip prefixes)."""
    if not exclude_dois:
        return set()
    return {zotero._normalize_doi(d) for d in exclude_dois if d}


def _filter_excluded_works(
    works: list[dict], exclude_norm: set[str],
) -> tuple[list[dict], int]:
    """Drop works whose DOI (normalized) is in exclude_norm. Returns (kept, dropped_count)."""
    if not exclude_norm:
        return works, 0
    kept: list[dict] = []
    dropped = 0
    for w in works:
        w_doi = (w.get("doi") or "").replace("https://doi.org/", "")
        if w_doi and zotero._normalize_doi(w_doi) in exclude_norm:
            dropped += 1
            continue
        kept.append(w)
    return kept, dropped


def _format_citation_results(
    results: list[dict],
    doi: str,
    direction: str,
    total_count: int,
    zot_index: set | None = None,
) -> str:
    """Format OpenAlex citation/reference results for LLM consumption."""
    if not results:
        return (
            f"No {direction} found for DOI: {doi}\n"
            f"(Total count from OpenAlex: {total_count})"
        )

    lines = [
        f"{direction.title()} for DOI: {doi}",
        f"Showing {len(results)} of {total_count:,} total",
        "=" * 60,
        "",
    ]

    for i, work in enumerate(results):
        work_doi = (work.get("doi") or "").replace("https://doi.org/", "")

        # Authors
        authorships = work.get("authorships") or []
        author_names = [
            a.get("author", {}).get("display_name", "")
            for a in authorships[:4]
        ]
        authors_str = ", ".join(n for n in author_names if n)
        if len(authorships) > 4:
            authors_str += f" +{len(authorships) - 4} more"

        # Venue
        primary_loc = work.get("primary_location") or {}
        source = primary_loc.get("source") or {}
        venue = source.get("display_name") or ""

        # OpenAlex Work ID
        openalex_id = (work.get("id") or "").split("/")[-1]

        cited_by = work.get("cited_by_count", 0)

        # Zotero membership
        doi_norm = zotero._normalize_doi(work_doi) if (work_doi and zot_index is not None) else None
        in_zot = doi_norm in zot_index if (doi_norm and zot_index is not None) else False

        lines.append(f"[{i}] {work.get('title', 'Untitled')}")
        if in_zot:
            lines.append("    ★ IN ZOTERO")
        if authors_str:
            lines.append(f"    Authors: {authors_str}")
        lines.append(f"    Year: {work.get('publication_year', '?')}")
        if venue:
            lines.append(f"    Venue: {venue}")
        lines.append(f"    Citations: {cited_by:,}")
        if work_doi:
            lines.append(f"    DOI: {work_doi}")
        if openalex_id:
            lines.append(f"    OpenAlex: {openalex_id}")

        # Reconstruct abstract from inverted index
        abstract_inv = work.get("abstract_inverted_index")
        if abstract_inv:
            abstract = _reconstruct_abstract(abstract_inv)
            if abstract:
                if len(abstract) > 300:
                    abstract = abstract[:300] + "..."
                lines.append(f"    Abstract: {abstract}")

        if work_doi:
            lines.append(f"    → fetch_fulltext(doi=\"{work_doi}\") to read")

        lines.append("")

    # Footer with workflow hints
    dois_available = [
        (w.get("doi") or "").replace("https://doi.org/", "")
        for w in results if w.get("doi")
    ]
    if dois_available:
        sample = dois_available[:5]
        lines.append("─" * 60)
        lines.append("Next steps:")
        lines.append(f"→ batch_sections(dois={json.dumps(sample)}) to survey these papers")
        lines.append("→ get_citations / get_references on any result to continue exploring the graph")
        if direction == "citations":
            lines.append(f"→ get_references(doi=\"{doi}\") to also see what this paper cites")
        else:
            lines.append(f"→ get_citations(doi=\"{doi}\") to also see what cites this paper")

    return "\n".join(lines)


def _format_citations_result(result, policy: dict[str, int] | None = None) -> str:
    """Format a core.citations.CitationsResult for LLM consumption.

    ``policy`` maps normalised DOIs to Overton policy-citation counts.
    """
    from .core.types import CitationsResult  # local import to avoid top-level circular import

    _names = {"openalex": "OpenAlex", "dimensions": "Dimensions"}
    totals = ", ".join(f"{_names.get(k, k)} {v:,}" for k, v in (result.totals or {}).items())
    notes = "".join(f"\nNote: {n}" for n in (result.notes or []))
    if not result.items:
        return (
            f"No {result.direction} found for DOI: {result.doi}\n"
            f"(Total count: {totals or result.total})" + notes
        )

    lines = [
        f"{result.direction.title()} for DOI: {result.doi}",
        f"Showing {len(result.items)} of {result.total:,} total"
        + (f" ({totals}; merged, one row per work)" if len(result.totals or {}) > 1 else
           f" ({totals})" if totals else ""),
    ]
    if notes:
        lines.append(notes.strip())
    lines += ["=" * 60, ""]
    for i, item in enumerate(result.items):
        authors_str = ", ".join(n for n in item.authors[:4] if n)
        if len(item.authors) > 4:
            authors_str += f" +{len(item.authors) - 4} more"

        lines.append(f"[{i}] {item.title or 'Untitled'}")
        if item.in_zotero:
            lines.append("    ★ IN ZOTERO")
        if authors_str:
            lines.append(f"    Authors: {authors_str}")
        lines.append(f"    Year: {item.year or '?'}")
        if item.venue:
            lines.append(f"    Venue: {item.venue}")
        _cl = f"    Citations: {item.cited_by_count:,}"
        if item.fcr is not None:
            _cl += f"  |  FCR {item.fcr:g}"
        lines.append(_cl)
        if item.work_type in ("book-chapter", "book", "edited-book", "monograph"):
            lines.append(f"    Type: {item.work_type}" + (f"  |  ISBN {item.isbns[0]}" if item.isbns else ""))
        if item.sources == ["dimensions"] and len(result.totals or {}) > 1:
            lines.append("    Found by: Dimensions only")
        if item.doi:
            lines.append(f"    DOI: {item.doi}")
            n = (policy or {}).get(overton.normalize_doi(item.doi))
            if n:
                lines.append(f"    Policy: cited by {n} policy document(s) (Overton)")
        if item.openalex_id:
            lines.append(f"    OpenAlex: {item.openalex_id}")
        if item.abstract:
            abstract = item.abstract
            if len(abstract) > 300:
                abstract = abstract[:300] + "..."
            lines.append(f"    Abstract: {abstract}")
        if item.doi:
            lines.append(f"    → fetch_fulltext(doi=\"{item.doi}\") to read")
        lines.append("")

    sample = [item.doi for item in result.items[:5] if item.doi]
    if sample:
        lines.append("─" * 60)
        lines.append("Next steps:")
        lines.append(f"→ batch_sections(dois={json.dumps(sample)}) to survey these papers")
        lines.append("→ get_citations / get_references on any result to continue exploring the graph")
        handle = (
            f'openalex_id="{result.doi.split(" ", 1)[1]}"' if result.doi.startswith("OpenAlex ")
            else f'doi="{result.doi}"'
        )
        if result.direction == "citations":
            lines.append(f"→ get_references({handle}) to also see what this paper cites")
        else:
            lines.append(f"→ get_citations({handle}) to also see what cites this paper")

    return "\n".join(lines)


def _citation_target(args: dict) -> tuple[str, str | None]:
    """(doi-or-label, openalex_id) for the citation tools.

    Works without a DOI (most law reviews) are addressed by OpenAlex id; a
    'W…' id passed as doi is treated as one.
    """
    doi = (args.get("doi") or "").strip()
    oa = (args.get("openalex_id") or "").strip() or None
    if doi and re.fullmatch(r"(?:https://openalex\.org/)?W\d+", doi, re.IGNORECASE):
        oa, doi = oa or doi.rsplit("/", 1)[-1].upper(), ""
    if oa:
        oa = oa.rsplit("/", 1)[-1].upper()
    if not doi and not oa:
        raise ValueError("Give a doi, or an openalex_id for works without one.")
    return doi or f"OpenAlex {oa}", oa


async def _handle_get_citations(args: dict) -> list[TextContent]:
    """Find forward citations (papers that cite the given DOI)."""
    doi, openalex_id = _citation_target(args)
    keywords = args.get("keywords")
    limit = min(args.get("limit", 25), 50)
    start_year = args.get("start_year")
    end_year = args.get("end_year")

    try:
        from .core import citations as core_citations
    except ImportError:
        from academic_mcp.core import citations as core_citations

    uptake_task = (
        asyncio.ensure_future(overton.uptake_line_or_none(doi))
        if overton.available() and not keywords else None
    )
    result = await core_citations.get_citations(
        doi,
        keywords=keywords,
        keywords_in=args.get("keywords_in") or "title_abstract",
        limit=limit,
        start_year=start_year,
        end_year=end_year,
        openalex_id=openalex_id,
        exclude_dois=args.get("exclude_dois"),
    )
    if result.error:
        return [TextContent(type="text", text=f"Error fetching citations for {doi}: {result.error}")]
    policy = await overton.batch_counts([i.doi for i in result.items if i.doi])
    text = _format_citations_result(result, policy)
    if result.dropped:
        text += f"\n\n(Filtered out {result.dropped} result(s) matching exclude_dois.)"
    if uptake_task is not None:
        uptake = await uptake_task
        if uptake:
            text += "\n\n" + uptake
    return [TextContent(type="text", text=text)]


async def _handle_get_references(args: dict) -> list[TextContent]:
    """Find backward references (papers cited by the given DOI)."""
    doi, openalex_id = _citation_target(args)
    keywords = args.get("keywords")
    limit = min(args.get("limit", 25), 50)
    start_year = args.get("start_year")
    end_year = args.get("end_year")

    try:
        from .core import citations as core_citations
    except ImportError:
        from academic_mcp.core import citations as core_citations

    result = await core_citations.get_references(
        doi,
        keywords=keywords,
        limit=limit,
        start_year=start_year,
        end_year=end_year,
        openalex_id=openalex_id,
        exclude_dois=args.get("exclude_dois"),
    )
    if result.error:
        return [TextContent(type="text", text=f"Error fetching references for {doi}: {result.error}")]
    policy = await overton.batch_counts([i.doi for i in result.items if i.doi])
    text = _format_citations_result(result, policy)
    if result.dropped:
        text += f"\n\n(Filtered out {result.dropped} result(s) matching exclude_dois.)"
    return [TextContent(type="text", text=text)]


async def _handle_get_citation_tree(args: dict) -> list[TextContent]:
    """Get both citations and references concurrently."""
    doi, openalex_id = _citation_target(args)
    keywords = args.get("keywords")
    limit = min(args.get("limit", 10), 25)
    start_year = args.get("start_year")
    end_year = args.get("end_year")

    try:
        from .core import citations as core_citations
    except ImportError:
        from academic_mcp.core import citations as core_citations

    await mcp_tasks.report_progress("Looking up citing works and references")
    tree = await core_citations.get_citation_tree(
        doi,
        keywords=keywords,
        limit=limit,
        start_year=start_year,
        end_year=end_year,
        openalex_id=openalex_id,
        exclude_dois=args.get("exclude_dois"),
    )

    parts = []
    if tree.citations:
        if tree.citations.error:
            parts.append(f"⚠ Citations lookup failed: {tree.citations.error}")
        else:
            parts.append(_format_citations_result(tree.citations))
            if tree.citations.dropped:
                parts.append(f"(Filtered out {tree.citations.dropped} citation(s) matching exclude_dois.)")

    parts.append("\n" + "═" * 60 + "\n")

    if tree.references:
        if tree.references.error:
            parts.append(f"⚠ References lookup failed: {tree.references.error}")
        else:
            parts.append(_format_citations_result(tree.references))
            if tree.references.dropped:
                parts.append(f"(Filtered out {tree.references.dropped} reference(s) matching exclude_dois.)")

    return [TextContent(type="text", text="\n".join(parts))]


_BOOK_TYPES = {"book", "edited-book", "monograph", "reference-book"}
_CHAPTER_TYPES = {"book-chapter", "reference-entry", "book-part", "book-section"}


async def _handle_get_book_chapters(args: dict) -> list[TextContent]:
    """List chapters sharing an ISBN or book title — drill up/down between book and chapters."""
    raw_doi = (args.get("doi") or "").strip()
    raw_isbn = (args.get("isbn") or "").strip()
    keywords = args.get("keywords")
    limit = min(max(args.get("limit", 50), 1), 100)

    if not raw_doi and not raw_isbn:
        return [TextContent(type="text", text="Provide either 'doi' or 'isbn'.")]

    try:
        from .core import citations as core_citations
    except ImportError:
        from academic_mcp.core import citations as core_citations

    result = await core_citations.get_book_chapters(
        doi=raw_doi, isbn=raw_isbn, keywords=keywords, limit=limit
    )

    if result.error:
        return [TextContent(type="text", text=result.error)]

    items = result.items
    seed_doi = result.seed_doi
    seed_type = result.seed_type

    lines = []
    if seed_type in _CHAPTER_TYPES and seed_doi:
        lines.append(f"Drilled UP from chapter {seed_doi} → sibling chapters in:")
    elif seed_type in _BOOK_TYPES and seed_doi:
        lines.append(f"Drilled DOWN from book {seed_doi} → chapters:")
    else:
        lines.append("Chapters matching the provided identifier:")
    if result.book_title:
        lines.append(f"  Book: {result.book_title}")
    if result.isbns:
        lines.append(f"  ISBN: {', '.join(result.isbns)}")
        lines.append(f"  → Whole book: fetch_fulltext(isbn=\"{result.isbns[0]}\")")
    lines.append("=" * 60)
    lines.append("")

    if not items:
        lines.append(
            "No chapters found in Crossref for this volume.\n\n"
            "Likely causes: the book is not registered at the chapter level "
            "(common for older/trade books), or Crossref does not have complete "
            "coverage for this publisher. You can still read the whole book with "
            "fetch_fulltext(isbn=...) or fetch_fulltext(doi=...)."
        )
        return [TextContent(type="text", text="\n".join(lines))]

    lines.append(f"Found {len(items)} chapter(s):\n")

    zot_index = await zotero.get_doi_index()
    current_doi_norm = zotero._normalize_doi(seed_doi) if seed_doi else None

    for i, it in enumerate(items):
        ch_doi = (it.get("DOI") or "").strip()
        ch_doi_norm = zotero._normalize_doi(ch_doi) if ch_doi else None
        title = (it.get("title") or [""])[0]
        authors = []
        for a in (it.get("author") or [])[:4]:
            name = (a.get("given", "") + " " + a.get("family", "")).strip()
            if name:
                authors.append(name)
        page = it.get("page") or ""
        marker = "  ← THIS ONE" if ch_doi_norm and ch_doi_norm == current_doi_norm else ""
        in_zot = ch_doi_norm in zot_index if ch_doi_norm else False
        zot_badge = "  ★ IN ZOTERO" if in_zot else ""

        lines.append(f"[{i}] {title}{marker}{zot_badge}")
        if authors:
            more = f" +{len(it.get('author') or []) - 4} more" if len(it.get("author") or []) > 4 else ""
            lines.append(f"    Authors: {', '.join(authors)}{more}")
        if page:
            lines.append(f"    Pages: {page}")
        if ch_doi:
            lines.append(f"    DOI: {ch_doi}")
            lines.append(f"    → fetch_fulltext(doi=\"{ch_doi}\", mode=\"sections\") to read")
        lines.append("")

    dois = [it.get("DOI") for it in items if it.get("DOI")]
    if dois:
        lines.append("─" * 60)
        lines.append("Next steps:")
        lines.append("→ batch_sections(dois=[...]) to survey several chapters in parallel")
        if keywords is None:
            lines.append("→ Re-call with keywords='...' to narrow to chapters on a specific subtopic")

    return [TextContent(type="text", text="\n".join(lines))]


# ---------------------------------------------------------------------------
# MCP formatter — converts FetchedArticle structured fields → TextContent
# ---------------------------------------------------------------------------

def _format_citation_header(doi: str, metadata: dict | None = None) -> str:
    """Format a short citation block for prepending to article text."""
    if not metadata:
        return ""
    parts = []
    if metadata.get("title"):
        parts.append(f"Title: {metadata['title']}")
    if metadata.get("authors"):
        authors = metadata["authors"]
        if isinstance(authors, list):
            if len(authors) <= 3:
                parts.append(f"Authors: {', '.join(authors)}")
            else:
                parts.append(f"Authors: {', '.join(authors[:3])} et al.")
        elif isinstance(authors, str):
            parts.append(f"Authors: {authors}")
    if metadata.get("year"):
        parts.append(f"Year: {metadata['year']}")
    if metadata.get("venue"):
        parts.append(f"Venue: {metadata['venue']}")
    parts.append(f"DOI: {doi}")
    if not parts:
        return ""
    return "── Citation ──\n" + "\n".join(parts) + "\n──────────────\n\n"


def _format_provenance(fa) -> str:
    """Identity verdict, completeness warnings and library handles for a fetch."""
    lines: list[str] = []
    verdict = fa.identity or {}
    status = verdict.get("status")
    expected = verdict.get("expected_title") or ""
    found = verdict.get("found_title") or ""
    if status == "mismatch":
        lines.append(
            f"⚠ IDENTITY MISMATCH: this text appears to be '{found or 'a different document'}', "
            f"not '{expected}'. It comes from the library attachment ({fa.source}); "
            "do not cite it as the requested work. Check or replace the attachment in Zotero."
        )
    elif status == "uncertain":
        lines.append(
            f"⚠ Identity uncertain ({verdict.get('reason', '')}). Expected '{expected}'"
            + (f"; document begins '{found}'" if found else "")
            + ". Confirm title and authors before quoting."
        )
    elif status == "pass":
        lines.append(f"Identity: verified as '{expected}' ({verdict.get('reason', '')})")
    elif status == "not_checkable":
        lines.append(f"Identity: not checked ({verdict.get('reason', '')})")
    for warning in fa.content_warnings or []:
        lines.append(f"⚠ {warning}")
    meta = fa.metadata or {}
    if meta.get("published_in"):
        lines.append(f"Published version (library catalogue): {meta['published_in']}")
    if meta.get("zotero_key"):
        handle = f"Zotero item: {meta['zotero_key']}"
        if meta.get("attachment_key"):
            handle += f" (attachment {meta['attachment_key']})"
        if meta.get("library"):
            handle += f", {meta['library']}"
        lines.append(handle)
    if meta.get("resolved_via"):
        lines.append(f"Resolved via: {meta['resolved_via']}")
    if meta.get("duplicates"):
        from .core import refs as _refs
        lines.append(
            "The library holds this work more than once; the first copy with a PDF was used:\n"
            + _refs.format_candidates(meta["duplicates"])
        )
    for rejected in fa.rejected_sources or []:
        lines.append(
            f"Rejected {rejected.get('source')}: it contained "
            f"'{(rejected.get('found_title') or 'a different document')[:120]}' ({rejected.get('reason')})"
        )
    if not lines:
        return ""
    return "── Provenance ──\n" + "\n".join(lines) + "\n────────────────\n\n"


def _format_sections_index(fa) -> str:
    """Render the sections index from fa.available_sections."""
    from .core.types import FetchMode
    doi = fa.doi
    sections = fa.available_sections

    det = fa.section_detection
    det_note = {
        "html_headings":     "html_headings (high confidence — publisher <h2>/<h3> tags)",
        "pdf_font_analysis": "pdf_font_analysis (reliable — font-size threshold on spans)",
        "text_heuristic":    "text_heuristic (approximate — regex on plain text)",
        "keyword_skeleton":  "keyword_skeleton (TF-IDF chunks — no structural headings found)",
        "unknown":           "unknown (migrated cache entry)",
    }.get(det, det)

    if det == "keyword_skeleton":
        lines = [
            f"Document map for DOI: {doi}\n"
            f"Source: {fa.source}\n"
            "Navigation: keyword_skeleton (no structural headings detected)\n",
            "=" * 60 + "\n",
        ]
        for sec in sections:
            kw = ", ".join(sec.keywords)
            lines.append(
                f"{sec.title}  chars {sec.char_start:,}–{sec.char_end:,}"
                f" ({sec.word_count} words): {kw}\n"
            )
    elif not sections:
        return (
            f"No sections detected for DOI: {doi}\n"
            f"Section detection: {det_note}\n"
            "Try mode='full' to read the entire text.\n"
        )
    else:
        has_infill = any(s.is_infill for s in sections)
        effective_det_note = (det_note + " + keyword infill") if has_infill else det_note
        lines = [
            f"Sections for DOI: {doi}\n"
            f"Source: {fa.source}\n"
            f"Section detection: {effective_det_note}\n",
            "=" * 60 + "\n",
        ]
        structural_idx = 0
        for sec in sections:
            wc = sec.word_count
            start = sec.char_start
            end = sec.char_end
            if sec.is_infill:
                kw = ", ".join(sec.keywords)
                lines.append(
                    f"  {sec.title} chars {start:,}–{end:,} ({wc} words): {kw}\n"
                )
            else:
                indent = "  " if sec.level == 3 else ""
                kw_str = ", ".join(sec.keywords) if sec.keywords else ""
                lines.append(
                    f"{indent}[{structural_idx}] {sec.title}  ({wc} words, chars {start:,}–{end:,})\n"
                )
                if kw_str:
                    lines.append(f"{indent}    → {kw_str}\n")
                structural_idx += 1

    lines += [
        "\n",
        f"→ fetch_fulltext(doi=\"{doi}\", mode=\"range\", range_start=N, range_end=M)\n",
        f"→ search_in_article(doi=\"{doi}\", terms=[\"keyword\"])\n",
    ]
    return "".join(lines)


def _format_single_section(fa) -> str:
    """Render a matched section. fa.text must contain the raw section body."""
    doi = fa.doi
    sec = fa.matched_section
    if sec is None:
        # Error: no section matched — fa.text has the error message
        return fa.text
    header = (
        f"Section: {sec.title}\n"
        f"DOI: {doi}\n"
        f"Source: {fa.source}\n"
        + "=" * 60 + "\n\n"
    )
    full = header + fa.text
    if len(full) > config.max_context_length:
        full = full[:config.max_context_length] + "\n\n[... TRUNCATED ...]"
    return full


def _format_preview(fa) -> str:
    """Render preview from fa.preview_chunks."""
    doi = fa.doi
    lines = [
        f"Preview for DOI: {doi}\nSource: {fa.source}\n",
        "=" * 60 + "\n\n",
    ]
    if not fa.preview_chunks:
        lines.append(fa.text[:2000] if fa.text else "")
        if fa.text and len(fa.text) > 2000:
            lines.append(f"\n\n[... {len(fa.text) - 2000} more characters — use mode='full' ...]")
    else:
        for chunk in fa.preview_chunks:
            if chunk.section_title is None:
                # Preamble (pre-first-heading)
                lines.append(chunk.text)
                lines.append("\n\n")
            else:
                lines.append(f"## {chunk.section_title}\n")
                lines.append(chunk.text)
                remaining = chunk.word_count_total - chunk.word_count_shown
                if remaining > 0:
                    lines.append(
                        f"\n[... {remaining} more words — use mode='section', "
                        f"section='{chunk.section_title}' to read in full ...]\n"
                    )
                lines.append("\n\n")
    text = "".join(lines)
    if len(text) > config.max_context_length:
        text = text[:config.max_context_length] + "\n\n[... TRUNCATED ...]"
    return text


def _format_range(fa) -> str:
    """Render character range from fa.range_chars and fa.text (raw slice)."""
    doi = fa.doi
    if fa.range_chars:
        start, end = fa.range_chars
    else:
        start, end = 0, len(fa.text)
    header = (
        f"Character range [{start}:{end}] for DOI: {doi}\n"
        f"Source: {fa.source}\n"
        + "=" * 60 + "\n\n"
    )
    tail = ""
    if fa.truncated:
        tail = f"\n\n[... more text follows; continue with range_start={end} ...]"
    return header + fa.text + tail


def _format_full_body(fa) -> str:
    """Render full article body from fa.text (raw body) and metadata."""
    doi = fa.doi
    header = (
        f"Full text (cached) for DOI: {doi}\n"
        f"Source: {fa.source}\n"
        + "=" * 60 + "\n\n"
    )
    full = header + fa.text
    if fa.truncated:
        shown = len(fa.text)
        full = full + (
            f"\n\n[... TRUNCATED at {shown:,} characters of {fa.word_count:,} words. Continue with "
            f"fetch_fulltext(doi=\"{doi}\", mode=\"range\", range_start={shown}) or locate "
            "passages with search_in_article ...]"
        )
    return full


def _format_failure(fa) -> list[TextContent]:
    """Render a failure response from fa.error and fa.failure_hints."""
    text = fa.error or "Unknown error"
    if fa.failure_hints:
        text = text + "\n" + "".join(fa.failure_hints)
    return [TextContent(type="text", text=text)]


DELIVERY_META = "academic/ledger_delivery"


def _with_deliveries(item: TextContent, deliveries: list[dict]) -> TextContent:
    """Attach ledger delivery records to a result item (harvested and removed in tools/call)."""
    if not deliveries:
        return item
    meta = dict(item.meta or {})
    meta[DELIVERY_META] = list(meta.get(DELIVERY_META) or []) + deliveries
    return TextContent(type="text", text=item.text, _meta=meta)


def _deliveries_of(items) -> list[dict]:
    out: list[dict] = []
    for item in items or []:
        meta = getattr(item, "meta", None) or {}
        out.extend(meta.get(DELIVERY_META) or [])
    return out


def _fa_paper(fa) -> dict:
    meta = fa.metadata or {}
    doi = fa.doi or ""
    return {
        "doi": doi if doi and not doi.startswith(("url:", "zotero:", "isbn:")) else None,
        "title": meta.get("title"), "authors": meta.get("authors"), "year": meta.get("year"),
        "venue": meta.get("venue"), "zotero_key": meta.get("zotero_key"),
        "url": meta.get("url") or (doi[4:] if doi.startswith("url:") else None),
    }


def _fa_delivery(fa, sent_text: str) -> dict | None:
    """What part of the work a formatted fetch result put in front of the model."""
    from . import ledger
    from .core.types import FetchMode
    if fa.error or fa.failure_hints:
        return None
    titles = [s.title for s in (fa.available_sections or []) if not s.is_infill]
    cut = "[... TRUNCATED ...]" in sent_text[-200:]
    body = len(fa.text or "")
    if fa.mode == FetchMode.sections:
        return ledger.delivery_record(paper=_fa_paper(fa), kind="section_map", body_chars=0,
                                      total_chars=fa.total_chars, sections_omitted=titles)
    if fa.mode == FetchMode.section:
        sent = [fa.matched_section.title] if fa.matched_section else []
        if cut:
            body = min(body, config.max_context_length)
        return ledger.delivery_record(
            paper=_fa_paper(fa), kind="sections", body_chars=body, total_chars=fa.total_chars,
            sections_sent=sent, sections_omitted=[t for t in titles if t not in sent], server_truncated=cut)
    if fa.mode == FetchMode.preview:
        sent = [c.section_title for c in fa.preview_chunks if c.section_title]
        body = sum(len(c.text) for c in fa.preview_chunks) or min(body, 2000)
        return ledger.delivery_record(
            paper=_fa_paper(fa), kind="preview", body_chars=body, total_chars=fa.total_chars,
            sections_sent=[f"{t} (opening)" for t in sent], server_truncated=True)
    if fa.mode == FetchMode.range:
        return ledger.delivery_record(paper=_fa_paper(fa), kind="range", body_chars=body,
                                      total_chars=fa.total_chars, server_truncated=bool(fa.truncated))
    return ledger.delivery_record(paper=_fa_paper(fa), kind="full_text", body_chars=body,
                                  total_chars=fa.total_chars or None, server_truncated=bool(fa.truncated))


def _format_fetched_for_mcp(fa) -> list[TextContent]:
    """Convert a FetchedArticle's structured fields to MCP TextContent."""
    items = _format_fetched_text(fa)
    delivery = _fa_delivery(fa, items[-1].text if items else "")
    if delivery and items:
        items[-1] = _with_deliveries(items[-1], [delivery])
    return items


def _format_fetched_text(fa) -> list[TextContent]:
    from .core.types import FetchMode
    if fa.error and not fa.failure_hints:
        # Legacy error path: error text is already in fa.text or fa.error
        return [TextContent(type="text", text=fa.text or fa.error or "")]

    if fa.failure_hints:
        return _format_failure(fa)

    parts: list[str] = []
    citation = _format_citation_header(fa.doi, fa.metadata)
    if citation and fa.mode != FetchMode.sections:
        parts.append(citation)
    provenance = _format_provenance(fa)
    if provenance:
        parts.append(provenance)

    if fa.mode == FetchMode.sections:
        parts.append(_format_sections_index(fa))
    elif fa.mode == FetchMode.section:
        parts.append(_format_single_section(fa))
    elif fa.mode == FetchMode.preview:
        parts.append(_format_preview(fa))
    elif fa.mode == FetchMode.range:
        parts.append(_format_range(fa))
    else:  # full
        parts.append(_format_full_body(fa))

    # citation already ends with \n\n; mode formatters start without leading \n
    text = "".join(parts)
    if fa.auto_import_status:
        text = text + "\n\n" + fa.auto_import_status

    return [TextContent(type="text", text=text)]


async def _handle_fetch_pdf(args: dict) -> list[TextContent]:
    from .core import fetch_jobs
    arguments = {k: v for k, v in args.items() if not k.startswith("_")}
    key = fetch_jobs.request_key("mcp-article", arguments)
    done, result = await fetch_jobs.wait_for_result(
        key, lambda: _fetch_pdf_response(arguments), args.get("_wait_seconds"),
    )
    if done:
        return result
    progress = fetch_jobs.status(key)
    return [TextContent(type="text", text=(
        f"⏳ Full-text retrieval is still in progress ({progress['message']}). "
        f"Job: {key}. Repeat fetch_fulltext with the same arguments to collect the result. "
        "The response wait ended; acquisition continues through the remaining sources. "
        "This is not a retrieval failure."))]


async def _fetch_pdf_response(args: dict) -> list[TextContent]:
    try:
        from .core import fetch as core_fetch
        from .core.types import ArticleId
    except ImportError:
        from academic_mcp.core import fetch as core_fetch
        from academic_mcp.core.types import ArticleId
    article = await core_fetch.fetch_article(
        ArticleId(
            doi=args.get("doi"),
            zotero_key=args.get("zotero_key"),
            url=args.get("url"),
            ref=args.get("ref"),
            isbn=args.get("isbn"),
        ),
        fallback_file=args.get("fallback_file"),
        mode=args.get("mode", "sections"),
        section=args.get("section"),
        range_start=args.get("range_start"),
        range_end=args.get("range_end"),
        use_proxy=args.get("use_proxy", False),
        pages=args.get("pages"),
        source=args.get("source", "auto"),
        expected_content_hash=args.get("expected_content_hash"),
    )
    out = _format_fetched_for_mcp(article)
    note = await _heinonline_save_note(article, bool(args.get("save_to_zotero", False)))
    if note and out:
        out[-1] = _with_deliveries(TextContent(type="text", text=out[-1].text + "\n\n" + note),
                                   _deliveries_of([out[-1]]))
    return out


async def _handle_search_books(args: dict) -> list[TextContent]:
    from . import fallback_service, google_books

    q = google_books.build_query(
        args.get("query") or "", title=args.get("title") or "", author=args.get("author") or "",
        subject=args.get("subject") or "", publisher=args.get("publisher") or "",
        isbn=args.get("isbn") or "",
    )
    if not q:
        return [TextContent(type="text", text="search_books needs a query or at least one of title, author, subject, publisher, isbn.")]
    try:
        page = await google_books.search(
            q, limit=int(args.get("limit") or 15),
            start_year=args.get("start_year"), end_year=args.get("end_year"),
            language=args.get("language") or None, free_only=bool(args.get("free_only")),
            order=args.get("order") or "relevance",
        )
    except Exception as exc:
        return [TextContent(type="text", text=f"Google Books search failed: {exc}")]
    books = page["results"]
    if not books:
        return [TextContent(type="text", text=f"No books found for {q!r}.")]

    sem = asyncio.Semaphore(4)

    async def enrich(book: dict) -> None:
        book["zotero_key"] = None
        book["fallback_files"] = 0
        async with sem:
            for isbn in book["isbns"]:
                try:
                    item = await zotero_sqlite.search_by_isbn(isbn)
                except Exception:
                    item = None
                if item is not None:
                    book["zotero_key"] = item.key
                    break
            if fallback_service.db_available():
                for isbn in book["isbns"]:
                    found = await fallback_service.lookup(isbn, "isbn")
                    book["fallback_files"] += len(fallback_service.rank(found.files))

    await asyncio.gather(*(enrich(b) for b in books))

    lines = [f"Google Books: {len(books)} book(s) shown for {q!r} "
             f"(about {page['total']} volumes matched; editions sharing an ISBN merged).\n"]
    for i, b in enumerate(books, 1):
        badges = ["BOOK"]
        if b["zotero_key"]:
            badges.append("★ IN ZOTERO")
        if b["public_domain"]:
            badges.append("PUBLIC DOMAIN")
        lines.append(f"[{i}] {b['title']}  [{', '.join(badges)}]")
        lines.append(f"    Authors: {_authors_str(b['authors']) if b['authors'] else 'unknown'}")
        pub = ", ".join(x for x in (b["publisher"], b["published"]) if x)
        extra = " · ".join(x for x in (
            pub, f"{b['pages']} pp" if b["pages"] else "", b["language"], ", ".join(b["categories"][:2]),
        ) if x)
        if extra:
            lines.append(f"    {extra}")
        if b["isbns"]:
            lines.append(f"    ISBN: {', '.join(b['isbns'][:3])}")
        blurb = b["snippet"] or b["description"]
        if blurb:
            lines.append(f"    {blurb[:300] + ('...' if len(blurb) > 300 else '')}")
        if b["zotero_key"]:
            lines.append(f"    → In your library: fetch_fulltext(zotero_key=\"{b['zotero_key']}\")")
        elif b["isbns"]:
            note = (f" — the fallback service lists {b['fallback_files']} readable file(s)"
                    if b["fallback_files"] else "")
            lines.append(f"    → fetch_fulltext(isbn=\"{b['isbns'][0]}\") reads the whole book "
                         f"(library, open copies, then fallback){note}")
        elif b["downloads"].get("pdf"):
            lines.append(f"    → Public-domain PDF: fetch_fulltext(url=\"{b['downloads']['pdf']}\")")
        else:
            lines.append(f"    → No ISBN; Google Books page: {b['info_link']}")
        lines.append("")
    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_fallback_lookup(args: dict) -> list[TextContent]:
    from . import fallback_service

    found = await fallback_service.lookup(
        args.get("identifier") or "", args.get("kind"), args.get("format"))
    if found.error:
        return [TextContent(type="text", text=f"fallback_lookup: {found.error}")]
    ident = f"{found.kind}=\"{found.normalized_identifier}\""
    if not found.files:
        return [TextContent(type="text", text=(
            f"No files listed for {found.kind.upper()} {found.normalized_identifier}"
            + (f" in format {args.get('format')}" if args.get("format") else "") + "."))]
    order = {f["md5"]: i for i, f in enumerate(fallback_service.rank(found.files))}
    files = sorted(found.files, key=lambda f: order.get(f["md5"], len(order)))
    lines = [f"{found.candidate_count} file(s) for {found.kind.upper()} {found.normalized_identifier}, "
             "best first (★ = would be tried automatically):\n"]
    for f in files:
        size = f"{f['size_bytes'] / 1e6:.1f} MB" if f["size_bytes"] else "size unknown"
        flags = []
        if f["has_problems"]:
            flags.append("listing flags problems")
        if not f["readable"]:
            flags.append("format not readable here")
        lang = ", ".join(f["languages"]) or "?"
        lines.append(
            f"{'★' if f['md5'] in order else ' '} {f['md5']}  {f['format'] or '?'}  {size}  "
            f"[{lang}] {f['year'] or ''}\n    {f['title'][:160]}"
            + (f" — {f['author'][:100]}" if f["author"] else "")
            + (f"\n    ({'; '.join(flags)})" if flags else "")
        )
    lines.append(f"\n→ fetch_fulltext({ident}, fallback_file=\"<md5>\") reads a chosen copy.")
    if not fallback_service.api_configured():
        lines.append("Note: no Fallback URL/key is configured, so files cannot be downloaded here.")
    return [TextContent(type="text", text="\n".join(lines))]


async def _heinonline_save_note(article, save: bool) -> str:
    """Save a HeinOnline or ProQuest read to Zotero on request, or say how to."""
    from . import text_cache
    from .core import zotero_save

    if getattr(article, "error", None) or getattr(article, "failure_hints", None):
        return ""
    meta = getattr(article, "metadata", None) or {}
    cached = None
    if not isinstance(meta.get("heinonline"), dict) and not isinstance(meta.get("proquest"), dict):
        try:
            cached = text_cache.get_cached(article.doi)
        except Exception:
            cached = None
        meta = (cached.metadata or {}) if cached is not None else {}
    if isinstance(meta.get("proquest"), dict) and (meta["proquest"].get("record") or {}).get("title"):
        return await _proquest_save_note(article, save, meta["proquest"], cached)
    record = meta.get("heinonline")
    if not isinstance(record, dict) or not record.get("title"):
        return ("Zotero: save_to_zotero applies only to HeinOnline and ProQuest URLs."
                if save else "")
    source = (getattr(article, "source", "") or "").lower()
    if source.startswith(("zotero", "sqlite")):
        return ""
    if not save:
        if str(getattr(getattr(article, "mode", ""), "value", getattr(article, "mode", ""))) not in ("sections", "full"):
            return ""
        cite = f" ({record['cite']})" if record.get("cite") else ""
        return (f"HeinOnline article{cite}. To keep it, call fetch_fulltext again with the same url "
                "and save_to_zotero=true: it is saved as a journal article with this PDF attached.")
    if cached is None:
        cached = text_cache.get_cached(article.doi)
    try:
        fetch_jobs.report_stage("Saving the retrieved article to Zotero")
        return await fetch_jobs.finish_write(zotero_save.save_heinonline_article(cached))
    except Exception as exc:
        logger.warning("Saving HeinOnline article to Zotero failed: %s", exc)
        return f"Zotero: not saved — {exc}"

async def _proquest_save_note(article, save: bool, stored: dict, cached) -> str:
    from . import text_cache
    from .core import zotero_save

    source = (getattr(article, "source", "") or "").lower()
    if source.startswith(("zotero", "sqlite")):
        return ""
    record = stored.get("record") or {}
    is_thesis = any(w in (record.get("doc_type") or "").lower() for w in ("dissertation", "thesis"))
    if not save:
        if str(getattr(getattr(article, "mode", ""), "value", getattr(article, "mode", ""))) not in ("sections", "full"):
            return ""
        details = stored.get("details") or {}
        what = "Thesis" if is_thesis else "ProQuest document"
        about = ", ".join(x for x in (details.get("Degree"), details.get("University/institution"),
                                      details.get("Degree date") or record.get("year")) if x)
        return (f"{what}{f' ({about})' if about else ''}. To keep it, call fetch_fulltext again with "
                "the same url and save_to_zotero=true: it is saved as a Zotero "
                f"{'thesis' if is_thesis else 'item'} with ProQuest's record and this PDF attached.")
    if cached is None:
        cached = text_cache.get_cached(article.doi)
    try:
        fetch_jobs.report_stage("Saving the retrieved article to Zotero")
        return await fetch_jobs.finish_write(zotero_save.save_proquest_document(cached))
    except Exception as exc:
        logger.warning("Saving ProQuest document to Zotero failed: %s", exc)
        return f"Zotero: not saved — {exc}"


async def _handle_fetch_document(args: dict) -> list[TextContent] | CallToolResult:
    from .core import fetch_jobs
    arguments = {k: v for k, v in args.items() if not k.startswith("_")}
    key = fetch_jobs.request_key("mcp-document", arguments)
    done, result = await fetch_jobs.wait_for_result(
        key, lambda: _fetch_document_response(arguments), args.get("_wait_seconds"),
    )
    if done:
        return result
    return [TextContent(type="text", text=(
        f"⏳ Document retrieval continues ({fetch_jobs.describe(key)}). Job: {key}. "
        "Repeat fetch_document with the same arguments to collect the result. "
        "The response wait ended; this is not a retrieval failure."))]


async def _fetch_document_response(args: dict) -> list[TextContent] | CallToolResult:
    from .core import documents
    from .core.types import FetchMode

    url = (args.get("url") or "").strip()
    result = await documents.fetch_document(
        url,
        mode=args.get("mode", "auto"),
        section=args.get("section"),
        range_start=args.get("range_start"),
        range_end=args.get("range_end"),
        use_proxy=bool(args.get("use_proxy", False)),
        refresh=bool(args.get("refresh", False)),
        save=bool(args.get("save_to_zotero", False)),
        policy_document_id=(args.get("policy_document_id") or "").strip() or None,
    )
    from types import SimpleNamespace
    from . import ledger
    if result.error:
        lines = [result.error]
        if result.attempts:
            lines.append("Tried:\n" + "\n".join(f"  - {a}" for a in result.attempts))
        ledger.note_acquisition(
            SimpleNamespace(doi="", source="", error=result.error, metadata={}, failure_hints=list(lines)),
            [{"url": url, "via": "fetch_document", "result": str(a)} for a in (result.attempts or [])],
            [], requested={"url": url})
        lines.append(
            "If the file needs a login, use use_proxy=true for institutional access, or ask the "
            "user to download it and share it directly."
        )
        return _error_result("\n".join(lines))

    fa, cached = result.article, result.cached
    _doc_meta = cached.metadata or {}
    ledger.note_acquisition(
        SimpleNamespace(doi="", source=("cache" if result.from_cache else "fetch_document_conversion"),
                        error=None, metadata={"title": _doc_meta.get("title")}, total_chars=len(cached.text or "")),
        [], [], requested={"url": url, "title": _doc_meta.get("title")},
        prior={"in_cache": bool(result.from_cache)})
    meta = cached.metadata or {}
    key = documents.cache_key_for(url)
    kind = meta.get("document_kind") or ""
    label = documents.KINDS.get(kind, (None, "HTML page"))[1]
    detail = [label]
    if meta.get("pages"):
        detail.append(f"{meta['pages']} pages")
    detail.append(f"{cached.word_count:,} words")
    if meta.get("converter"):
        detail.append(f"converted with {meta['converter']}")
    if meta.get("fetched_via"):
        detail.append(f"fetched via {meta['fetched_via']}")
    header = [
        "── Document ──",
        f"Title: {meta.get('title') or '(untitled)'}",
        f"URL: {url}",
    ]
    if meta.get("final_url") and meta["final_url"] != url:
        header.append(f"Redirected to: {meta['final_url']}")
    header.append("Type: " + " · ".join(detail) + (" (cached)" if result.from_cache else ""))
    header.append(f"Reference for search_in_article: ref=\"{key}\"")
    policy = meta.get("overton") or {}
    if policy:
        issued = ", ".join(p for p in (policy.get("institution"), policy.get("place"), policy.get("date")) if p)
        header.append(f"Policy document: {issued} (Overton {policy.get('id')})")
    for warning in meta.get("content_warnings") or []:
        header.append(f"⚠ {warning}")
    header.append("──────────────\n\n")

    if fa.error:
        body = fa.text or fa.error
    elif fa.mode == FetchMode.sections:
        body = _format_sections_index(fa)
    elif fa.mode == FetchMode.section:
        body = _format_single_section(fa)
    elif fa.mode == FetchMode.preview:
        body = _format_preview(fa)
    elif fa.mode == FetchMode.range:
        body = _format_range(fa)
    else:
        body = _format_full_body(fa)
    # The shared formatters speak of DOIs and fetch_fulltext; point them here.
    body = (
        body.replace(f'fetch_fulltext(doi="{key}"', f'fetch_document(url="{url}"')
        .replace(f'search_in_article(doi="{key}"', f'search_in_article(ref="{key}"')
        .replace(f"DOI: {key}", f"document {key}")
    )

    tail: list[str] = []
    if kind == "html":
        tail.append(
            "\n\nThis URL is a web page, not a document file. For ordinary web pages a scraper "
            "may give cleaner text."
        )
        links = meta.get("document_links") or []
        if links:
            tail.append("Document links on this page (read one with fetch_document(url=...)):")
            tail.extend(f"  - {link}" for link in links)
    if result.zotero:
        tail.append("\n" + result.zotero)
    text = "\n".join(header) + body + ("\n".join(tail) if tail else "")
    if not fa.total_chars:
        fa.total_chars = len(cached.text or "")
    delivery = _fa_delivery(fa, text)
    if delivery:
        delivery["paper"] = {"url": url, "title": _doc_meta.get("title")}
        return [_with_deliveries(TextContent(type="text", text=text), [delivery])]
    return [TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# Overton: policy documents
# ---------------------------------------------------------------------------

def _clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


def _policy_origin(d: "overton.PolicyDocument") -> str:
    kind = d.source_type + (f"/{d.subtype}" if d.subtype else "")
    where = ", ".join(p for p in (d.state, d.country) if p)
    head = d.source_title or d.source_id or "?"
    meta = ", ".join(p for p in (kind, where) if p)
    if meta:
        head += f" ({meta})"
    parts = [head]
    if d.published_on:
        parts.append(d.published_on)
    if d.series and d.series != "Publication":
        parts.append(d.series)
    return " · ".join(parts)


def _format_policy_document(
    i: int, d: "overton.PolicyDocument", *, cites_doi: str | None = None, compact: bool = False,
) -> list[str]:
    title = d.title
    if d.translated_title and d.translated_title.lower() != d.title.lower():
        title += f"  [English: {d.translated_title}]"
    lines = [f"[{i}] {title}", f"    {_policy_origin(d)}"]
    if d.authors and not (d.authors_are_organizations and d.authors == [d.source_title]):
        lines.append(f"    Authors: {', '.join(d.authors[:5])}" + (" …" if len(d.authors) > 5 else ""))
    if cites_doi:
        want = overton.normalize_doi(cites_doi)
        shown = 0
        for m in d.mentions:
            if m.doi and overton.normalize_doi(m.doi) != want:
                continue
            for ctx, page in m.contexts[:2]:
                lines.append(f"    Cites it{f' (p. {page})' if page else ''}: “{_clip(ctx, 400)}”")
                shown += 1
            if not m.contexts and m.text:
                lines.append(f"    Reference{f' (p. {m.page})' if m.page else ''}: {_clip(m.text, 250)}")
                shown += 1
        if not shown:
            lines.append("    (cites it; Overton gives no citing passage)")
    else:
        for m in [m for m in d.mentions if m.text and not m.doi][: 1 if compact else 2]:
            lines.append(f"    Match{f' (p. {m.page})' if m.page else ''}: “{_clip(m.text, 260)}”")
    if d.description and not compact:
        lines.append(f"    Summary (Overton, machine-generated): {_clip(d.description, 320)}")
    stats = []
    if d.citation_count:
        stats.append(f"cited by {d.citation_count} other policy document(s)")
    if d.pdf_count > 1:
        stats.append(f"{d.pdf_count} PDFs")
    if stats:
        lines.append(f"    {'; '.join(stats)}")
    if d.read_url:
        lines.append(
            f"    → fetch_document(url=\"{d.read_url}\", policy_document_id=\"{d.policy_document_id}\")"
        )
    else:
        lines.append(f"    Overton id: {d.policy_document_id}")
    lines.append("")
    return lines


async def _policy_section(task, query: str, n: int) -> str:
    """The POLICY DOCUMENTS block appended to search_papers."""
    head = "\n" + "─" * 60 + "\nPOLICY DOCUMENTS (Overton — government, IGO, think tank)"
    if task is None:
        return head + "\n    (Overton is not configured: set OVERTON_API_KEY)\n"
    try:
        found = await task
    except overton.OvertonError as e:
        return head + f"\n    (unavailable: {e})\n"
    except Exception as e:
        logger.warning("Overton search for search_papers failed: %s", overton.redact(str(e)))
        return head + "\n    (unavailable)\n"
    if not found.documents:
        return head + " — none matched\n"
    lines = [head + f" — {min(n, len(found.documents))} of {found.total:,} shown", "─" * 60, ""]
    for i, d in enumerate(found.documents[:n]):
        lines += _format_policy_document(i, d, compact=True)
    lines.append(
        f"More, with country and source-type filters: search_policy(query={json.dumps(query)})"
    )
    return "\n".join(lines) + "\n"


async def _policy_zotero_index() -> dict:
    try:
        return await zotero.get_doi_index()
    except Exception:
        return {}


async def _format_policy_detail(d: "overton.PolicyDocument") -> str:
    lines = [ln for ln in _format_policy_document(0, d)[:-1]
             if not ln.startswith("    Summary (Overton")]  # shown in full below
    lines[0] = lines[0].replace("[0] ", "", 1)
    lines.append(f"    Overton id: {d.policy_document_id}")
    if d.overton_url:
        lines.append(f"    Overton page: {d.overton_url}")
    if d.topics:
        lines.append(f"    Topics: {', '.join(d.topics[:10])}")
    if d.languages:
        lines.append(f"    Languages: {', '.join(d.languages)}")
    if d.description:
        lines.append(f"\nSummary (Overton, machine-generated):\n{d.description}")
    if d.scholarly_refs:
        zot_index = await _policy_zotero_index()
        held = [r for r in d.scholarly_refs if zotero._normalize_doi(r.doi) in zot_index]
        lines.append(
            f"\nSCHOLARLY WORKS IT CITES — {len(d.scholarly_refs)}"
            + (f" ({len(held)} already in your Zotero library, marked ★)" if held else "")
        )
        for r in d.scholarly_refs:
            mark = "★ " if zotero._normalize_doi(r.doi) in zot_index else ""
            venue = f" — {r.journal}" if r.journal else (f" — {r.publisher}" if r.publisher else "")
            lines.append(f"  {mark}{r.title or '(untitled)'}{venue}  DOI: {r.doi}")
        sample = [r.doi for r in d.scholarly_refs if zotero._normalize_doi(r.doi) not in zot_index][:10]
        if sample:
            lines.append(
                f"→ batch_sections(dois={json.dumps(sample)}) to survey them, or "
                "zotero_save_items to keep them"
            )
    else:
        lines.append("\nOverton found no scholarly references (with DOIs) in this document.")
    if d.policy_refs:
        lines.append(f"\nPOLICY DOCUMENTS IT CITES — {len(d.policy_refs)}")
        for r in d.policy_refs[:25]:
            lines.append(
                f"  {r.get('title') or '(untitled)'}  "
                f"→ search_policy(policy_document_id=\"{r.get('overton_id')}\")"
            )
        if len(d.policy_refs) > 25:
            lines.append(f"  … {len(d.policy_refs) - 25} more")
    if d.citation_count:
        lines.append(f"\nCited by {d.citation_count} other policy document(s) in Overton.")
    return "\n".join(lines)


def _format_policy_article(i: int, a: "overton.PolicyArticle", zot_index) -> list[str]:
    lines = [f"[{i}] {a.title}"]
    if zotero._normalize_doi(a.doi) in zot_index:
        lines.append("    ★ IN ZOTERO")
    if a.authors:
        lines.append(f"    Authors: {', '.join(a.authors[:4])}" + (" …" if len(a.authors) > 4 else ""))
    lines.append(f"    {a.journal or '?'} · {a.year or '?'} · DOI: {a.doi}")
    lines.append(
        f"    Cited by {a.policy_citations} policy document(s)"
        + (f", most recently {a.last_cited}" if a.last_cited else "")
    )
    for d in a.cited_by[:3]:
        lines.append(
            f"      • {_clip(d.title, 100)} — {d.source_title or '?'} "
            f"({d.country or '?'}, {d.published_on[:4] or '?'})"
        )
    lines.append(f"    → search_policy(cites_doi=\"{a.doi}\") for the citing passages")
    lines.append("")
    return lines


def _policyfile_task(query: str | None, start_year=None, end_year=None, n: int = 8):
    """ProQuest Policy File search as a task, or None when it cannot run."""
    from . import proquest
    if not query or not proquest.available():
        return None
    return asyncio.ensure_future(proquest.search_policy(query, limit=n, start_year=start_year, end_year=end_year))


def _title_key(title: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).split())


async def _policyfile_section(task, n: int, seen_titles: set[str] | None = None, query: str = "") -> str:
    """Matching reports from ProQuest's Policy File Index, minus those already shown."""
    if task is None:
        return ""
    head = "\n" + "─" * 60 + "\nPOLICY FILE INDEX (ProQuest — think tanks, research institutes, IGOs, US government)"
    try:
        total, records = await task
    except Exception as e:
        logger.warning("Policy File search failed: %s", e)
        return head + "\n    (unavailable)\n"
    seen = seen_titles or set()
    fresh = [r for r in records if _title_key(r.title) not in seen][:n]
    if not fresh:
        return head + (" — nothing beyond the documents above\n" if records else " — none matched\n")
    lines = [head + f" — {len(fresh)} shown of {total:,} matches", "─" * 60, ""]
    for i, r in enumerate(fresh):
        lines.append(f"[P{i}] {r.title}")
        origin = " · ".join(x for x in (r.publisher, r.date or r.year, r.doc_type) if x)
        if origin:
            lines.append(f"    {origin}")
        if r.authors:
            names = r.display_authors()
            lines.append(f"    Authors: {', '.join(names[:5])}" + (" …" if len(names) > 5 else ""))
        if r.abstract:
            lines.append(f"    {_clip(r.abstract, 320)}")
        if r.external_url:
            lines.append(f"    → fetch_document(url=\"{r.external_url}\")  (on the publisher's site)")
        elif r.has_fulltext:
            lines.append(f"    → fetch_fulltext(url=\"{r.page_url}\")  (full text on ProQuest)")
        else:
            lines.append(f"    ProQuest record: {r.page_url}")
        lines.append("")
    return "\n".join(lines) + "\n"


async def _handle_search_publication_text(args: dict) -> list[TextContent]:
    """Dimensions full-text / citing / similar search, formatted like search_papers."""
    try:
        from .core import search as core_search
    except ImportError:
        from academic_mcp.core import search as core_search

    if not dimensions.available():
        return [TextContent(type="text", text="search_publication_text needs DIMENSIONS_API_KEY.")]
    query = (args.get("query") or "").strip()
    cites_doi = (args.get("cites_doi") or "").strip()
    similar_to = (args.get("similar_to") or "").strip()
    limit = max(1, min(int(args.get("limit") or 15), 50))
    offset = max(0, int(args.get("offset") or 0))
    start_year, end_year = args.get("start_year"), args.get("end_year")
    types = args.get("types") or None
    search_in = args.get("search_in") or "full_text"
    if not (query or cites_doi or similar_to):
        return [TextContent(type="text", text="Give a query, cites_doi or similar_to.")]
    header = ""
    try:
        if similar_to:
            page = await dimensions.similar(similar_to, limit=limit + offset, start_year=start_year,
                                            end_year=end_year, types=types)
            page.pubs = page.pubs[offset:]
            header = "Publications similar to the passage (Dimensions, concept-based)"
        else:
            cites_id = None
            if cites_doi:
                seed = await dimensions.lookup_doi(cites_doi)
                if seed is None:
                    return [TextContent(type="text", text=(
                        f"{cites_doi} is not in Dimensions, so its citers cannot be searched there. "
                        f"get_citations(doi=\"{cites_doi}\") uses OpenAlex."))]
                cites_id = seed.id
            expr = dimensions.raw_expression(query) if query else ""
            page = await dimensions.search(
                expr, index=search_in, limit=limit, skip=offset, start_year=start_year,
                end_year=end_year, types=types, cites_id=cites_id,
                by_year=bool(args.get("by_year")),
                sort="times_cited" if args.get("sort") == "citations" else "relevance",
            )
            where = {"full_text": "full text", "full_text_exact": "full text (exact forms)",
                     "title_abstract": "titles and abstracts", "title": "titles"}.get(search_in, search_in)
            header = (f"Works matching {query!r} in their {where}" if query else "Works")
            if cites_doi:
                header += f", citing {cites_doi}"
            header += " (Dimensions)"
    except dimensions.DimensionsError as e:
        return [TextContent(type="text", text=f"Dimensions: {dimensions.redact(str(e))}\n"
                            "Query syntax: \"exact phrase\", AND/OR/NOT in capitals, (brackets), "
                            "regulat* (suffix wildcard), \"words near each other\"~10.")]

    zot_index = await zotero.get_doi_index()
    hits = [core_search.dimensions_hit(p, zot_index) for p in page.pubs]
    # Collapse preprint/published versions of one work (common for SSRN).
    seen: dict[str, Any] = {}
    deduped = []
    for h in hits:
        k = core_search.normalize_title(h.title)
        if k and k in seen:
            other = seen[k]
            if h.doi and other.doi and not core_search._is_preprint_doi(other.doi) \
                    and (h.work_type == "posted-content" or core_search._is_preprint_doi(h.doi)):
                continue
            if other.work_type == "posted-content" and h.work_type != "posted-content":
                deduped[deduped.index(other)] = h
                seen[k] = h
            continue
        if k:
            seen[k] = h
        deduped.append(h)

    from datetime import datetime as _dt
    year = _dt.now().year
    text = f"{header}: {page.total:,} in all; showing {offset + 1}–{offset + len(page.pubs)}"
    if len(deduped) < len(hits):
        text += f" ({len(hits) - len(deduped)} preprint duplicate(s) folded)"
    text += "\n"
    if page.by_year:
        text += "Per year: " + ", ".join(f"{y}: {n}" for y, n in page.by_year[:25]) + "\n"
    if query and search_in.startswith("full_text"):
        text += ("No passage is returned: fetch_fulltext(doi=...) then search_in_article(doi=..., "
                 "terms=[...]) shows where it matches.\n")
    text += "=" * 60 + "\n\n"
    for i, h in enumerate(deduped):
        text += _render_search_hit(offset + i, h, year)
    if page.total > offset + len(page.pubs):
        text += f"More: offset={offset + len(page.pubs)}.\n"
    return [TextContent(type="text", text=text)]


async def _handle_search_policy(args: dict) -> list[TextContent] | CallToolResult:
    from . import proquest
    query = (args.get("query") or "").strip() or None
    if not overton.available():
        # Policy File alone answers a topic query; the rest needs Overton.
        if not proquest.available():
            return _error_result("search_policy needs an Overton API key (OVERTON_API_KEY) "
                                 "or ProQuest through the institutional proxy.")
        if not query or args.get("cites_doi") or args.get("policy_document_id") or args.get("kind") == "articles":
            return _error_result("Only a topic query is available without Overton (OVERTON_API_KEY): "
                                 "it searches ProQuest's Policy File Index.")
        limit = max(1, min(int(args.get("limit") or 10), 25))
        task = _policyfile_task(query, args.get("start_year"), args.get("end_year"), n=limit)
        return [TextContent(type="text", text=(await _policyfile_section(task, limit)).lstrip("\n"))]
    cites_doi = (args.get("cites_doi") or "").strip() or None
    doc_id = (args.get("policy_document_id") or "").strip() or None
    kind = args.get("kind") or "documents"
    limit = max(1, min(int(args.get("limit") or 10), 50))
    page = max(1, int(args.get("page") or 1))
    sort = args.get("sort") or None

    try:
        if doc_id:
            d = await overton.get_document(doc_id)
            if d is None:
                return _error_result(f"No Overton document with id {doc_id}.")
            return [TextContent(type="text", text=await _format_policy_detail(d))]

        if kind == "articles":
            if not query:
                return _error_result("kind='articles' needs a query (for one DOI use cites_doi).")
            found = await overton.search_articles(query, sort=sort, page=page)
            if not found.articles:
                return [TextContent(type="text", text=f"Overton: no policy-cited articles — {found.description}.")]
            zot_index = await _policy_zotero_index()
            lines = [
                f"Scholarly works cited in policy — {found.description}",
                f"Showing {min(limit, len(found.articles))} of {found.total:,} "
                f"(page {found.page} of {found.pages})",
                "=" * 60, "",
            ]
            for i, a in enumerate(found.articles[:limit]):
                lines += _format_policy_article(i, a, zot_index)
            return [TextContent(type="text", text="\n".join(lines))]

        if not query and not cites_doi:
            return _error_result("Give query, cites_doi or policy_document_id.")
        if sort == "citations":
            sort = None
        pf_task = None
        if query and not cites_doi and page == 1 and not (
                args.get("country") or args.get("source") or args.get("source_type")
                or args.get("region") or args.get("language")):
            # Overton's own filters have no Policy File equivalent; skip it then.
            pf_task = _policyfile_task(query, args.get("start_year"), args.get("end_year"))
        found = await overton.search_documents(
            query,
            cites_doi=cites_doi,
            country=args.get("country"),
            source_type=args.get("source_type"),
            source=args.get("source"),
            region=args.get("region"),
            language=args.get("language"),
            start_year=args.get("start_year"),
            end_year=args.get("end_year"),
            sort=sort,
            page=page,
        )
    except overton.OvertonError as e:
        return _error_result(str(e))

    if not found.documents:
        msg = f"Overton: no policy documents — {found.description or 'nothing matched'}."
        if cites_doi:
            msg += (
                " Overton only records citations it can match to this DOI in a document's "
                "references, so an absence is not proof the work was never used in policy."
            )
        msg += await _policyfile_section(pf_task, min(limit, 8))
        return [TextContent(type="text", text=msg)]

    lines = [
        f"Overton — {found.description}",
        f"Showing {min(limit, len(found.documents))} of {found.total:,} "
        f"(page {found.page} of {found.pages})",
        "=" * 60, "",
    ]
    for i, d in enumerate(found.documents[:limit]):
        lines += _format_policy_document(i, d, cites_doi=cites_doi)
    lines.append("─" * 60)
    if found.pages > found.page:
        lines.append(f"More: the same call with page={found.page + 1} (50 per page).")
    if cites_doi:
        countries: dict[str, int] = {}
        for d in found.documents:
            countries[d.country or "?"] = countries.get(d.country or "?", 0) + 1
        lines.append("This page by country: " + ", ".join(
            f"{c} {n}" for c, n in sorted(countries.items(), key=lambda kv: -kv[1])))
    lines.append(
        "A document's details and the scholarly works it cites: "
        "search_policy(policy_document_id=...)."
    )
    seen = {_title_key(d.title) for d in found.documents}
    pf_text = await _policyfile_section(pf_task, min(limit, 8), seen)
    return [TextContent(type="text", text="\n".join(lines) + pf_text)]


async def _handle_search_and_read(args: dict) -> list[TextContent]:
    query = args["query"]
    result_index = args.get("result_index", 0)
    use_proxy = args.get("use_proxy", False)
    diag: dict = {}

    # Use the unified parallel pipeline so semantic Zotero, S2, OpenAlex,
    # and Primo all contribute candidates — not just S2.
    try:
        from .core import search as core_search
    except ImportError:
        from academic_mcp.core import search as core_search

    await mcp_tasks.report_progress("Searching for papers to read")
    try:
        results = await core_search.search_papers(
            query=query,
            limit=5,
            source="all",
            domain_hint=args.get("domain_hint", "auto"),
            semantic=args.get("semantic"),
            semantic_query=args.get("semantic_query"),
            exclude_local=bool(args.get("exclude_local", False)),
            diagnostics=diag,
        )
    except Exception as e:
        return [TextContent(type="text", text=f"Search failed: {e}")]

    if not results:
        return [TextContent(type="text", text=f"No papers found for '{query}'")]

    if result_index >= len(results):
        return [TextContent(
            type="text",
            text=f"Result index {result_index} out of range (found {len(results)} results)",
        )]

    from . import ledger
    ledger.note_discovery(results, query, filters={"result_index": result_index})
    paper = results[result_index]
    await mcp_tasks.report_progress("Paper selected; retrieving full text")
    doi = paper.doi
    title = paper.title or "Untitled"
    sources = ", ".join(paper.found_in) or "?"

    text = _law_mode_note(diag)
    text += f"Selected paper [{result_index}]: {title}\n"
    text += f"Sources: {sources}\n"
    text += f"DOI: {doi}\n\n"

    # If the paper is in Zotero, fetch_fulltext via zotero_key works without a DOI.
    if not doi:
        zot_key = paper.zotero_key
        if zot_key:
            fetch_result = await _handle_fetch_pdf({
                "zotero_key": zot_key,
                "use_proxy": use_proxy,
            })
            return [_with_deliveries(TextContent(type="text", text=text + fetch_result[0].text),
                                     _deliveries_of(fetch_result))]
        url = paper.url
        if url:
            fetch_result = await _handle_fetch_pdf({
                "url": url,
                "use_proxy": use_proxy,
            })
            return [_with_deliveries(TextContent(type="text", text=text + fetch_result[0].text),
                                     _deliveries_of(fetch_result))]
        text += "No DOI / Zotero key / URL found for this paper. Cannot fetch full text.\n"
        if paper.abstract:
            text += f"\nAbstract:\n{paper.abstract}\n"
            return [_with_deliveries(TextContent(type="text", text=text), [ledger.delivery_record(
                paper=ledger.hit_meta(paper), kind="abstract_only",
                body_chars=len(paper.abstract), total_chars=None)])]
        return [TextContent(type="text", text=text)]

    fetch_result = await _handle_fetch_pdf({
        "doi": doi,
        "use_proxy": use_proxy,
    })

    return [_with_deliveries(TextContent(
        type="text",
        text=text + fetch_result[0].text,
    ), _deliveries_of(fetch_result))]


async def _handle_find_pdf_urls(args: dict) -> list[TextContent]:
    doi = args["doi"]

    try:
        from .core import paper as core_paper
    except ImportError:
        from academic_mcp.core import paper as core_paper

    await mcp_tasks.report_progress("Checking open-access sources for PDF links")
    result = await core_paper.find_pdf_urls(doi)

    text = f"PDF URL candidates for DOI: {doi}\n\n"

    if result.candidates:
        for i, c in enumerate(result.candidates):
            text += f"  [{i+1}] Source: {c.source}\n"
            text += f"      URL: {c.url}\n\n"
    else:
        text += "No open access PDF URLs found.\n"

    if result.is_oa or result.oa_status or result.journal_is_oa:
        text += f"\nUnpaywall OA status: {'Open Access' if result.is_oa else 'Not OA'}\n"
        if result.oa_status:
            text += f"OA type: {result.oa_status}\n"
        if result.journal_is_oa:
            text += "Journal is fully OA\n"

    return [TextContent(type="text", text=text)]


async def _handle_search_in_article(args: dict) -> list[TextContent]:
    """BM25 keyword search within a cached article's full text."""
    from .core import refs as core_refs
    ref = (args.get("doi") or args.get("ref") or "").strip()
    doi, _fetch_args, ref_error = await core_refs.cache_target(ref)
    if ref_error:
        return [TextContent(type="text", text=ref_error)]
    terms = args.get("terms", [])
    context_chars = min(int(args.get("context_chars", 500)), 2000)
    max_matches = min(int(args.get("max_matches_per_term", 3)), 10)

    try:
        from .core import in_article as core_in_article
    except ImportError:
        from academic_mcp.core import in_article as core_in_article

    try:
        result = await core_in_article.search_in_article(
            doi, terms, context_chars=context_chars, max_matches=max_matches
        )
    except LookupError:
        return [TextContent(
            type="text",
            text=(
                f"Article not in cache for DOI: {doi}\n"
                "Fetch it first with fetch_fulltext(doi=\"...\") "
                "or search_and_read(), then call search_in_article again."
            ),
        )]

    seg_len = result.segment_length
    sections = result.sections

    lines: list[str] = [
        f"Search results for DOI: {doi}",
        "=" * 60,
        "",
    ]

    # Lexical dispersion header
    dispersion_lines: list[str] = []
    for tr in result.term_results:
        counts = tr.segment_counts
        max_c = max(counts) if counts else 0
        if max_c == 0:
            bar = ". " * 10
        else:
            bar = ""
            for c in counts:
                if c == 0:
                    bar += ". "
                elif c <= max_c // 3:
                    bar += "| "
                elif c <= 2 * max_c // 3:
                    bar += "|| "
                else:
                    bar += "||| "
        dispersion_lines.append(f'  "{tr.term}":{" " * max(1, 30 - len(tr.term))}{bar.strip()}')

    if dispersion_lines:
        lines.append(f"Distribution (10 equal segments, each ~{seg_len:,} chars):")
        lines.extend(dispersion_lines)
        lines.append("")

    for tr in result.term_results:
        lines.append(f'"{tr.term}" — {tr.total_hits} match{"es" if tr.total_hits != 1 else ""}:')
        lines.append("")

        if not tr.matches:
            lines.append("  (no matches — try synonyms or abbreviations)")
            lines.append("")
            continue

        bm25_matches = [m for m in tr.matches if m.is_bm25]
        exact_matches = [m for m in tr.matches if not m.is_bm25]

        if bm25_matches and not exact_matches:
            lines.append(
                f"  (no exact matches — showing {len(bm25_matches)} BM25 "
                f"best-match window{'s' if len(bm25_matches) != 1 else ''} "
                f"for semantic proximity)"
            )
            lines.append("")
            for m in bm25_matches:
                sec_note = f" (section: {m.section})" if m.section else ""
                lines.append(
                    f"  [BM25 score {m.bm25_score:.2f}] chars {m.char_start:,}–{m.char_end:,}{sec_note}"
                )
                lines.append(f"  ...{m.snippet}...")
                lines.append("")
        else:
            total_hits = tr.total_hits
            for i, m in enumerate(exact_matches):
                sec_note = f" (section: {m.section})" if m.section else ""
                lines.append(f"  [{i + 1}] chars {m.char_start:,}–{m.char_end:,}{sec_note}")
                snippet = m.snippet
                if m.match_start is not None and m.match_end is not None:
                    snippet = (
                        snippet[:m.match_start]
                        + "**" + snippet[m.match_start:m.match_end] + "**"
                        + snippet[m.match_end:]
                    )
                lines.append(f"  ...{snippet}...")
                lines.append("")
            shown = len(exact_matches)
            if shown < total_hits:
                remaining = total_hits - shown
                lines.append(
                    f"  ... and {remaining} more match{'es' if remaining != 1 else ''} "
                    f"(increase max_matches_per_term to see more)"
                )
                lines.append("")

    # Footer hints
    lines += [
        "─" * 60,
        "Hints:",
        f"→ For broader context: fetch_fulltext(doi=\"{doi}\", mode=\"range\", range_start=N, range_end=M)",
    ]
    if sections:
        lines.append(
            f"→ For a full section: fetch_fulltext(doi=\"{doi}\", mode=\"section\", section=\"...\")"
        )
    lines.append("→ No matches? Try synonyms, abbreviations, or different word forms.")

    from . import ledger
    _passages = "\n".join(lines)
    return [_with_deliveries(TextContent(type="text", text=_passages), [ledger.delivery_record(
        paper={"doi": doi if str(doi).startswith("10.") else None,
               "url": str(doi)[4:] if str(doi).startswith("url:") else None},
        kind="passages", body_chars=len(_passages), total_chars=None)])]


# ---------------------------------------------------------------------------
# Batch tool handlers
# ---------------------------------------------------------------------------

async def _handle_batch_sections(args: dict) -> list[TextContent]:
    """Get section listings for multiple papers, fetching uncached ones in parallel."""
    use_proxy = args.get("use_proxy", False)
    entries = [e for e in list(args.get("refs") or []) + list(args.get("dois") or []) if e and str(e).strip()]
    entries = list(dict.fromkeys(str(e).strip() for e in entries))[:10]

    if not entries:
        return [TextContent(type="text", text="No DOIs or refs provided.")]

    # Each entry (DOI, Zotero key, citekey, URL, SSRN/arXiv id or title) maps
    # to the key its text is cached under and the fetch_fulltext arguments.
    from .core import refs as core_refs
    await mcp_tasks.report_progress(f"Resolving {len(entries)} paper references")
    targets = await asyncio.gather(*(core_refs.cache_target(e) for e in entries), return_exceptions=True)
    dois: list[str] = []
    labels: dict[str, str] = {}
    fetch_args: dict[str, dict] = {}
    unresolved: dict[str, str] = {}
    for entry, target in zip(entries, targets):
        if isinstance(target, Exception):
            target = (entry, {}, f"could not resolve: {target}")
        key, fargs, error = target
        if key in labels:
            continue
        dois.append(key)
        labels[key] = entry
        if error:
            unresolved[key] = error
        else:
            fetch_args[key] = fargs

    # Split into cached and uncached.  Cached entries are re-verified: text
    # cached before identity checks existed may be a different work, in which
    # case it is purged here and fetched again below.
    from .core import fetch as core_fetch
    cached = {}
    uncached = []
    verified = await asyncio.gather(
        *(core_fetch.verified_cached(doi) for doi in dois), return_exceptions=True
    )
    for doi, article in zip(dois, verified):
        if doi in unresolved:
            continue
        if isinstance(article, Exception):
            logger.warning("Cache verification failed for %s: %s", doi, article)
            article = text_cache.get_cached(doi)
        if article:
            cached[doi] = article
        else:
            uncached.append(doi)

    # Do not keep the whole MCP response hostage to one slow publisher.
    # Jobs continue after the response and repeated calls join the same jobs.
    from .core import fetch_jobs
    import os
    async def fetch_one(doi):
        resolved = doi
        if not fetch_args[doi].get("doi") or fetch_args[doi].get("zotero_key"):
            response = await _handle_fetch_pdf({**fetch_args[doi], "use_proxy": use_proxy, "mode": "sections", "_wait_seconds": 0})
            return {"doi": doi, "response": response}
        if doi.startswith("10.2139/ssrn."):
            try:
                async with asyncio.timeout(15), httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                    remap = await apis.resolve_ssrn_doi(doi, client)
                    resolved = remap.get("published_doi") or doi
            except Exception:
                pass
        response = await _handle_fetch_pdf({"doi": resolved, "use_proxy": use_proxy, "mode": "sections", "_wait_seconds": 0})
        return {"doi": resolved, "response": response}

    jobs = {}
    if mcp_tasks.current_task.get() and uncached:
        completed = 0
        await mcp_tasks.report_progress(f"Resolved {len(dois)} papers; retrieving {len(uncached)} uncached papers")

        async def tracked_fetch(doi):
            nonlocal completed
            try:
                return await fetch_one(doi)
            except Exception as exc:
                return exc
            finally:
                completed += 1
                await mcp_tasks.report_progress(f"Finished {completed}/{len(uncached)} uncached paper fetches")

        async with asyncio.TaskGroup() as group:
            jobs = {doi: group.create_task(tracked_fetch(doi)) for doi in uncached}
    else:
        for doi in uncached:
            jobs[doi] = fetch_jobs.get_or_start(doi + f"|proxy={use_proxy}", lambda doi=doi: fetch_one(doi), acquire_slot=False)
        if jobs:
            await asyncio.wait(set(jobs.values()), timeout=max(0, min(25, float(os.getenv("BATCH_FETCH_WAIT_SECONDS", "20")))))
    for doi in uncached:
        outcome = jobs[doi].result() if jobs[doi].done() and not jobs[doi].cancelled() else None
        resolved = outcome.get("doi", doi) if isinstance(outcome, dict) else doi
        article = text_cache.get_cached(resolved)
        if article:
            cached[doi] = article

    # Build the combined output
    from . import ledger
    _batch_deliveries: list[dict] = []
    lines = []
    cached_count = len(cached)
    fetched_count = len(uncached) - len(set(uncached) - set(cached.keys()))
    lines.append(f"Batch sections for {len(dois)} papers ({cached_count} cached, {fetched_count} fetched)")
    lines.append("=" * 60)
    lines.append("")

    for doi in dois:
        label = doi if labels.get(doi, doi).lower() == doi.lower() else f"{labels[doi]} → {doi}"
        lines.append(f"── {label} ───────────────────────────────────")

        if doi in unresolved:
            lines.append("⚠ " + unresolved[doi])
            lines.append("")
            continue
        if doi not in cached:
            # Failed to fetch
            job = jobs.get(doi)
            if job and not job.done():
                state = fetch_jobs.describe(doi + f"|proxy={use_proxy}")
                lines.append(
                    "⏳ Fetch still in progress" + (f" ({state})" if state else "")
                    + ". Retry batch_sections with this DOI to collect the result; the download is not "
                    "restarted. Retrieval continues through the remaining sources."
                )
            else:
                outcome = job.result() if job and not job.cancelled() else None
                if isinstance(outcome, Exception):
                    detail = str(outcome) or type(outcome).__name__
                else:
                    response = outcome.get("response", []) if isinstance(outcome, dict) else []
                    detail = " ".join(c.text for c in response if hasattr(c, "text"))[:1200]
                lines.append("⚠ Could not fetch: " + (detail or "article not in cache after fetch attempt"))
            lines.append("")
            continue

        article = cached[doi]
        meta = article.metadata or {}
        _batch_deliveries.append(ledger.delivery_record(
            paper={"doi": doi if doi.startswith("10.") else None, "title": meta.get("title"),
                   "authors": meta.get("authors"), "year": meta.get("year"), "venue": meta.get("venue"),
                   "zotero_key": meta.get("zotero_key")},
            kind="section_map", body_chars=0, total_chars=len(article.text or ""),
            sections_omitted=[str(x.get("title") or "") for x in (article.sections or []) if x.get("title")]))

        # Build a one-line citation from bibliographic metadata
        title = meta.get("title", "")
        authors = meta.get("authors", [])
        year = meta.get("year", "")
        venue = meta.get("venue", "")

        if title:
            cite_parts = []
            if authors:
                if len(authors) == 1:
                    cite_parts.append(authors[0])
                elif len(authors) == 2:
                    cite_parts.append(f"{authors[0]} & {authors[1]}")
                else:
                    cite_parts.append(f"{authors[0]} et al.")
            if year:
                cite_parts.append(f"({year})")
            cite_line = " ".join(cite_parts)
            if cite_line:
                cite_line += " \u2014 "
            cite_line += title
            if venue:
                cite_line += f". {venue}"
            lines.append(cite_line)

        verdict = meta.get("identity") if isinstance(meta.get("identity"), dict) else {}
        if verdict.get("status") == "mismatch":
            lines.append(
                f"⚠ IDENTITY MISMATCH: library attachment appears to be "
                f"'{verdict.get('found_title') or 'a different document'}'; do not cite it as this DOI."
            )
        elif verdict.get("status") == "uncertain":
            lines.append(f"⚠ Identity uncertain: {verdict.get('reason', '')}; confirm before quoting.")
        for warning in meta.get("content_warnings") or []:
            lines.append(f"⚠ {warning}")
        lines.append(f"Source: {article.source}")

        # Get section detection method
        det = article.section_detection
        det_note = {
            "html_headings": "html_headings",
            "pdf_font_analysis": "pdf_font_analysis",
            "pdf_toc": "pdf_toc",
            "text_heuristic": "text_heuristic",
            "keyword_skeleton": "keyword_skeleton",
            "unknown": "unknown",
        }.get(det, det)
        lines.append(f"Section detection: {det_note}")

        # Get sections and format them (without the per-paper header)
        if not article.sections:
            lines.append("No sections detected")
            lines.append("")
            continue

        # Use the same section formatting logic as _apply_mode_filter
        sec_keywords = content_extractor.keywords_for_sections(article.text, article.sections)
        display_sections = content_extractor.infill_keyword_chunks(article.text, article.sections)

        kw_by_start: dict[int, list[str]] = {
            sec.get("start", 0): kw
            for sec, kw in zip(article.sections, sec_keywords)
        }

        structural_idx = 0
        for entry in display_sections:
            wc = entry.get("word_count", 0)
            start = entry.get("start", 0)
            end = entry.get("end", 0)

            if entry.get("_infill"):
                kw = ", ".join(entry.get("keywords", []))
                title = entry["title"]
                lines.append(f"  {title} chars {start:,}–{end:,} ({wc} words): {kw}")
            else:
                indent = "  " if entry.get("level", 2) == 3 else ""
                kw_list = kw_by_start.get(start, [])
                kw_str = ", ".join(kw_list) if kw_list else ""
                lines.append(f"{indent}[{structural_idx}] {entry['title']}  ({wc} words, chars {start:,}–{end:,})")
                if kw_str:
                    lines.append(f"{indent}    → {kw_str}")
                structural_idx += 1

        lines.append("")

    return [_with_deliveries(TextContent(type="text", text="\n".join(lines)), _batch_deliveries)]


def _batch_matches(article, term, cancelled=None):
    text = article.text.lower()
    count = text.count(term)
    section_counts = {}
    if count and article.sections:
        pos = 0
        matches_seen = 0
        while (pos := text.find(term, pos)) != -1:
            if cancelled and matches_seen % 4096 == 0 and cancelled():
                break
            for section in article.sections:
                if section.get("start", 0) <= pos < section.get("end", len(text)):
                    title = section.get("title", "Unknown")
                    section_counts[title] = section_counts.get(title, 0) + 1
                    break
            pos += 1
            matches_seen += 1
    return {"count": count, "sections": section_counts}


async def _handle_batch_search(args: dict) -> list[TextContent]:
    """Search for terms across multiple cached papers."""
    dois = args.get("dois", [])
    terms = args.get("terms", [])

    # Cap at 10 DOIs and 5 terms
    dois = dois[:10]
    terms = terms[:5]

    if not dois:
        return [TextContent(type="text", text="No DOIs provided.")]

    if not terms:
        return [TextContent(type="text", text="No search terms provided.")]

    # Check which DOIs are cached
    cached = {}
    uncached = []
    for doi in dois:
        article = text_cache.get_cached(doi)
        if article:
            cached[doi] = article
        else:
            uncached.append(doi)

    # Build the header
    lines = []
    terms_str = ", ".join(f'"{t}"' for t in terms)
    lines.append(f"Cross-paper search: {terms_str}")
    uncached_note = ""
    if uncached:
        uncached_note = f" ({len(uncached)} not cached — use batch_sections to fetch)"
    lines.append(f"Searched {len(dois)} papers{uncached_note}")
    lines.append("=" * 60)
    lines.append("")

    # For each term, count matches per paper
    term_results: dict[str, dict[str, dict]] = {}

    task = mcp_tasks.current_task.get()
    for term_number, term in enumerate(terms, start=1):
        if task:
            await task.report(f"Searching {len(cached)} cached papers for term {term_number}/{len(terms)}")
        term_results[term] = {}
        term_lower = term.lower()

        for doi, article in cached.items():
            if task:
                matches = await asyncio.to_thread(_batch_matches, article, term_lower, task.cancelled)
            else:
                matches = _batch_matches(article, term_lower)
            term_results[term][doi] = matches

    # Format results for each term
    for term in terms:
        lines.append(f'"{term}" — found in {sum(1 for r in term_results[term].values() if r["count"] > 0)} of {len(dois)} papers:')

        for doi in dois:
            if doi in uncached:
                continue  # Skip uncached in the main listing

            result = term_results[term].get(doi, {"count": 0, "sections": {}})
            count = result["count"]
            sections = result["sections"]

            if count > 0:
                # Format section concentration
                if sections:
                    sorted_sections = sorted(sections.items(), key=lambda x: -x[1])
                    sec_str = ", ".join(f"{s[0]} ({s[1]})" for s in sorted_sections[:3])
                    lines.append(f"  {doi} — {count} mentions")
                    lines.append(f"    concentrated in: {sec_str}")
                else:
                    lines.append(f"  {doi} — {count} mentions")
            else:
                lines.append(f"  {doi} — not found")

        lines.append("")

    # Find most relevant paper (highest total matches across all terms)
    paper_totals: dict[str, int] = {}
    paper_distinct: dict[str, int] = {}

    for term, results in term_results.items():
        for doi, result in results.items():
            if result["count"] > 0:
                paper_totals[doi] = paper_totals.get(doi, 0) + result["count"]
                paper_distinct[doi] = paper_distinct.get(doi, 0) + 1

    if paper_totals:
        # Sort by total matches, then by distinct terms
        sorted_papers = sorted(
            paper_totals.items(),
            key=lambda x: (-x[1], -paper_distinct.get(x[0], 0))
        )
        most_relevant = sorted_papers[0][0]
        total_matches = sorted_papers[0][1]

        lines.append(f"Most relevant paper: {most_relevant} ({total_matches} total matches)")
        lines.append("")
        lines.append(f"→ search_in_article(doi=\"{most_relevant}\", terms={terms})")

    return [TextContent(type="text", text="\n".join(lines))]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from .core.search import reconstruct_abstract as _reconstruct_abstract


# ---------------------------------------------------------------------------
# Zotero-specific handlers
# ---------------------------------------------------------------------------

async def _handle_search_zotero(args: dict) -> list[TextContent]:
    """Search the user's Zotero library (user + all group libraries)."""
    query = args["query"]
    limit = args.get("limit", 10)

    try:
        from .core import search as core_search
    except ImportError:
        from academic_mcp.core import search as core_search

    results = await core_search.search_zotero(query, limit=limit)

    if not results:
        return [TextContent(type="text", text=f"No items found in Zotero for '{query}'")]

    text = f"Found {len(results)} items in Zotero for '{query}':\n\n"
    for i, r in enumerate(results):
        # Show library name for group items
        lib_badge = ""
        if r.get("libraryType") == "group" and r.get("libraryName"):
            lib_badge = f"  [📚 {r['libraryName']}]"
        match_badge = ""
        if r.get("_match_type") == "fulltext":
            match_badge = "  [fulltext match]"

        text += f"[{i}] {r.get('title', 'Untitled')}{lib_badge}{match_badge}\n"
        creators = r.get("creators", [])
        if isinstance(creators, list) and creators:
            names = []
            for c in creators[:3]:
                if isinstance(c, dict):
                    name = f"{c.get('firstName', '')} {c.get('lastName', '')}".strip()
                    if name:
                        names.append(name)
            if names:
                text += f"    Authors: {', '.join(names)}\n"
        if r.get("date"):
            text += f"    Date: {r['date']}\n"
        if r.get("DOI"):
            text += f"    DOI: {r['DOI']}\n"
        if r.get("key"):
            handle = f"    Zotero key: {r['key']}"
            if r.get("citationKey"):
                handle += f"  (citekey: {r['citationKey']})"
            text += handle + "\n"
        text += f"    Type: {r.get('itemType', '?')}\n"
        if r.get("abstractNote"):
            abstract = r['abstractNote']
            if len(abstract) > 200:
                abstract = abstract[:200] + "..."
            text += f"    Abstract: {abstract}\n"
        if r.get("key"):
            text += f"    → fetch_fulltext(zotero_key=\"{r['key']}\") to read the library copy\n"
        elif r.get("DOI"):
            text += f"    → fetch_fulltext(doi=\"{r['DOI']}\") to read\n"
        text += "\n"

    # Opportunistic embedding is now handled inside core.search.search_zotero.

    return [TextContent(type="text", text=text)]


async def _handle_search_by_doi(args: dict) -> list[TextContent]:
    """Search Zotero by DOI — instant via SQLite, works across all libraries."""
    doi = args["doi"]

    # Try SQLite first (instant)
    if zotero_sqlite.sqlite_config.available:
        result = await zotero_sqlite.search_by_doi(doi)
        if result:
            text = f"Found in Zotero (via SQLite):\n\n"
            text += f"Title: {result.title or 'Untitled'}\n"
            text += f"DOI: {result.DOI}\n"
            text += f"Library: {result.libraryName}"
            if result.libraryType == "group":
                text += " (group library)"
            text += "\n"
            text += f"Type: {result.itemType or '?'}\n"
            text += f"Date: {result.date}\n"

            if result.creators:
                names = [c.display_name for c in result.creators[:5]]
                text += f"Authors: {', '.join(n for n in names if n)}\n"

            if result.abstractNote:
                text += f"\nAbstract:\n{result.abstractNote}\n"

            if result.DOI:
                text += f"\n→ fetch_fulltext(doi=\"{result.DOI}\") to read full text\n"
            return [TextContent(type="text", text=text)]

    # Fallback to DOI index
    item = await zotero.find_item_by_doi(doi)
    if item:
        data = item.get("data", item)
        text = f"Found in Zotero:\n\n"
        text += f"Title: {data.get('title', 'Untitled')}\n"
        text += f"DOI: {data.get('DOI', doi)}\n"
        return [TextContent(type="text", text=text)]

    return [TextContent(
        type="text",
        text=f"DOI '{doi}' not found in any Zotero library.\n"
             "Use search_papers to find it in external databases.",
    )]


async def _handle_list_libraries(args: dict) -> list[TextContent]:
    """List all Zotero libraries (user + groups)."""
    if not zotero_sqlite.sqlite_config.available:
        return [TextContent(
            type="text",
            text="SQLite access not configured. Set ZOTERO_SQLITE_PATH to your zotero.sqlite file.\n"
                 "Default location: ~/Zotero/zotero.sqlite",
        )]

    try:
        from .core import libraries as core_libraries
    except ImportError:
        from academic_mcp.core import libraries as core_libraries

    libraries = await core_libraries.list_libraries()
    if not libraries:
        return [TextContent(type="text", text="No libraries found in the database.")]

    text = f"Zotero Libraries ({len(libraries)} total):\n\n"
    for lib in libraries:
        icon = "📚" if lib.type == "group" else "👤"
        text += f"  {icon} {lib.name}\n"
        text += f"     Type: {lib.type}\n"
        text += f"     Items: {lib.itemCount}\n"
        if lib.groupID:
            text += f"     Group ID: {lib.groupID}\n"
        text += "\n"

    return [TextContent(type="text", text=text)]


async def _handle_refresh_zotero_index(args: dict) -> list[TextContent]:
    """Rebuild the DOI -> item key index from Zotero."""
    try:
        from .core import libraries as core_libraries
    except ImportError:
        from academic_mcp.core import libraries as core_libraries

    from . import zotero_api_mirror
    mirror_text = ""
    if zotero_api_mirror.enabled():
        try:
            await mcp_tasks.report_progress("Refreshing the Zotero Web API mirror")
            summary = await zotero_api_mirror.sync(reconcile=bool(args.get("force_rebuild", False)) or None)
            changed = {p: c for p, c in summary.get("libraries", {}).items()
                       if any(v for k, v in c.items() if k != "reconciled")}
            mirror_text = (
                f"Zotero library copy (Web API): updated in {summary.get('seconds')}s; "
                + (", ".join(f"{p}: {c}" for p, c in changed.items()) or "no changes")
                + ("; errors: " + json.dumps(summary["errors"]) if summary.get("errors") else "")
                + "\n"
            )
        except Exception as e:
            mirror_text = f"Zotero library copy (Web API): FAILED — {e}\n"

    if (task := mcp_tasks.current_task.get()) and task.cancelled():
        return []
    await mcp_tasks.report_progress("Rebuilding the Zotero DOI index")
    result = await core_libraries.refresh_zotero_index()
    status = result.connections

    text = mirror_text + f"Zotero DOI index rebuilt: {result.doi_count} DOIs indexed.\n"
    text += f"Index cached to: {result.index_path}\n"

    # The FTS5 mirror backs lexical search, so a "refresh the index" request
    # should refresh it too. Incremental, so this is cheap when nothing changed.
    try:
        from . import lexical_index
    except ImportError:
        from academic_mcp import lexical_index
    try:
        if task and task.cancelled():
            return []
        await mcp_tasks.report_progress("Refreshing the lexical index")
        lex = await lexical_index.sync(force_rebuild=bool(args.get("force_rebuild", False)))
        text += (
            f"Lexical (FTS5) index: {lex['count']} items "
            f"({lex['indexed']} updated, {lex['deleted']} removed, "
            f"{lex['elapsed_sec']}s)\n"
        )
    except lexical_index.LexicalIndexUnavailable as e:
        text += f"Lexical (FTS5) index: skipped — {e}\n"
    except Exception as e:
        logger.warning("Lexical index refresh failed: %s", e)
        text += f"Lexical (FTS5) index: FAILED — {e}\n"

    text += "\nConnection status:\n"
    for backend, info in status.items():
        configured = info.get("configured", False)
        reachable = info.get("reachable", False)
        marker = "OK" if reachable else ("FAILED" if configured else "not configured")
        text += f"  {backend}: {marker}"
        if info.get("host"):
            text += f" ({info['host']})"
        if info.get("path"):
            text += f" ({info['path']})"
        if info.get("total_items"):
            text += f" — {info['total_items']} items"
        if info.get("groups"):
            text += f", {info['groups']} group libraries"
        text += "\n"

    if result.sqlite_active:
        text += "\n✓ SQLite backend active — fastest path for search and DOI lookup.\n"
        text += "  Searches ALL libraries (user + groups) automatically.\n"

    if not status.get("local_api", {}).get("reachable") and result.local_enabled:
        text += "\nLocal API not reachable. Make sure:\n"
        text += "  - Zotero 7/8 is running\n"
        text += "  - Settings > Advanced > 'Allow other applications...' is checked\n"
        if result.local_host != "localhost":
            text += f"  - SSH tunnel is open: ssh -L {result.local_port}:localhost:{result.local_port} user@{result.local_host}\n"
        else:
            text += "  - For remote Zotero: set ZOTERO_LOCAL_HOST and SSH tunnel port 23119\n"

    return [TextContent(type="text", text=text)]



# ---------------------------------------------------------------------------
# search_in_corpus
# ---------------------------------------------------------------------------

async def _handle_search_in_corpus(args: dict) -> list[TextContent]:
    try:
        from .core import in_corpus
    except ImportError:
        from academic_mcp.core import in_corpus

    query = (args.get("query") or "").strip()
    dois = args.get("dois") or []
    if not query or not dois:
        return [TextContent(type="text", text="search_in_corpus needs both 'query' and 'dois'.")]

    result = await in_corpus.search_in_corpus(
        query=query,
        dois=dois,
        limit=max(1, min(int(args.get("limit", 10)), 50)),
        max_passages=max(1, min(int(args.get("max_passages", 3)), 10)),
    )

    if not result.papers:
        text = f"No passages matched '{query}' across {result.searched} cached paper(s).\n"
        if result.not_cached:
            text += (
                f"\n{len(result.not_cached)} DOI(s) are not in the text cache. "
                "Fetch them first with batch_sections:\n"
                + json.dumps(result.not_cached) + "\n"
            )
        return [TextContent(type="text", text=text)]

    text = (
        f"Passages for '{query}' across {result.searched} cached paper(s), "
        f"best first:\n" + "=" * 60 + "\n\n"
    )

    for i, paper in enumerate(result.papers, 1):
        heading = paper.title or paper.doi
        text += f"[{i}] {heading}\n"
        text += f"    DOI: {paper.doi}  |  best score: {paper.score:.2f}"
        text += f"  |  literal term hits: {paper.total_hits}\n\n"
        for passage in paper.passages:
            section = f" — §{passage.section}" if passage.section else ""
            text += f"    ❝ {passage.snippet.strip()} ❞\n"
            text += (
                f"      (chars {passage.char_start}–{passage.char_end}{section}, "
                f"score {passage.score:.2f})\n\n"
            )
        text += (
            f"    → fetch_fulltext(doi=\"{paper.doi}\", mode=\"range\", "
            f"range_start={paper.passages[0].char_start}, "
            f"range_end={paper.passages[0].char_end}) for the surrounding text.\n\n"
        )

    if result.not_cached:
        text += "─" * 60 + "\n"
        text += (
            f"{len(result.not_cached)} DOI(s) skipped — not in the text cache. "
            "Fetch with batch_sections, then re-run:\n"
        )
        text += json.dumps(result.not_cached) + "\n"

    return [TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# discover_related
# ---------------------------------------------------------------------------

async def _handle_discover_related(args: dict) -> list[TextContent]:
    try:
        from .core import discover
    except ImportError:
        from academic_mcp.core import discover

    seed_dois = args.get("seed_dois") or []
    if not seed_dois:
        return [TextContent(type="text", text="discover_related needs at least one seed DOI.")]

    await mcp_tasks.report_progress(f"Walking the citation graph for {len(seed_dois)} seed papers")
    result = await discover.discover_related(
        seed_dois=seed_dois,
        limit=max(1, min(int(args.get("limit", 25)), 50)),
        exclude_dois=args.get("exclude_dois"),
    )

    if result.error:
        return [TextContent(type="text", text=f"discover_related: {result.error}")]

    if not result.items:
        return [TextContent(
            type="text",
            text=(
                f"No related works found for {len(result.seeds)} seed(s). "
                "The seeds may be too recent to have accumulated citations, or "
                "absent from OpenAlex's citation graph."
            ),
        )]

    text = (
        f"{len(result.items)} works related to {len(result.seeds)} seed paper(s), "
        f"ranked by citation-graph proximity:\n"
    )
    if result.unresolved_seeds:
        text += f"[unresolved seeds: {', '.join(result.unresolved_seeds)}]\n"
    text += "=" * 60 + "\n\n"

    for i, item in enumerate(result.items):
        badges = []
        if item.in_zotero:
            badges.append("★ IN ZOTERO")
        badge_str = f"  [{', '.join(badges)}]" if badges else ""
        text += f"[{i}] {item.title}{badge_str}\n"
        text += f"    Authors: {_authors_str(item.authors)}\n"
        if item.year:
            text += f"    Year: {item.year}  |  Citations: {item.cited_by_count}\n"
        if item.venue:
            text += f"    Venue: {item.venue}\n"
        if item.doi:
            text += f"    DOI: {item.doi}\n"
        text += f"    Why: {'; '.join(item.reasons()) or 'graph proximity'}"
        text += f"  (score {item.score:.3f})\n"

        if item.abstract:
            abstract = item.abstract
            if len(abstract) > 400:
                abstract = abstract[:400] + "..."
            text += f"\n    {abstract}\n"

        text += "\n    → "
        if item.doi and item.in_zotero:
            text += f"In your library. fetch_fulltext(doi=\"{item.doi}\", mode=\"sections\")"
        elif item.doi:
            text += (
                f"fetch_fulltext(doi=\"{item.doi}\", mode=\"sections\") to read, or "
                f"zotero_save_items to add it to your library."
            )
        else:
            text += "No DOI — search by title to retrieve."
        text += "\n\n"

    _dois = [i.doi for i in result.items if i.doi]
    if _dois:
        text += "─" * 60 + "\n"
        text += "To exclude these from a follow-up call, pass as exclude_dois:\n"
        text += json.dumps(_dois) + "\n"

    return [TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# zotero_save_items
# ---------------------------------------------------------------------------

async def _handle_zotero_save_items(args: dict) -> list[TextContent]:
    try:
        from .core import zotero_save
    except ImportError:
        from academic_mcp.core import zotero_save

    items = args.get("items") or []
    result = await zotero_save.save_items(items, task=mcp_tasks.current_task.get())

    if result.error:
        return [TextContent(type="text", text=f"zotero_save_items: {result.error}")]

    text = (
        f"Saved {result.saved}, skipped {result.skipped}, failed {result.failed} "
        f"of {len(result.items)} item(s).\n" + "=" * 60 + "\n\n"
    )
    from . import ledger
    for item in result.items:
        if item.status in ("saved", "skipped") and item.zotero_key:
            ledger.note_zotero_saved(doi=item.doi, title=item.title, item_key=item.zotero_key,
                                     status=item.status + (f": {item.reason}" if item.reason else ""),
                                     newly_saved=item.status == "saved")
        marker = {"saved": "✓", "skipped": "•", "failed": "✗"}.get(item.status, "?")
        text += f"{marker} {item.title or item.doi or '(untitled)'}\n"
        if item.zotero_key:
            text += f"    Zotero key: {item.zotero_key}\n"
        if item.reason:
            text += f"    {item.reason}\n"

    if result.saved:
        text += (
            "\nThe semantic and lexical indexes will pick these up on their next "
            "background sync; run refresh_zotero_index to force it now.\n"
        )

    return [TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# export_citations
# ---------------------------------------------------------------------------

async def _handle_export_citations(args: dict) -> list[TextContent]:
    try:
        from .core import export
    except ImportError:
        from academic_mcp.core import export

    dois = args.get("dois") or []
    fmt = args.get("format") or "bibtex"
    if not dois:
        return [TextContent(type="text", text="export_citations needs at least one DOI.")]

    try:
        rendered, unresolved = await export.citations_for_dois(dois, fmt)
    except ValueError as e:
        return [TextContent(type="text", text=str(e))]

    if not rendered:
        return [TextContent(
            type="text",
            text=f"None of the {len(dois)} DOI(s) could be resolved to metadata.",
        )]

    text = rendered
    if unresolved:
        text += (
            f"\n\n% {len(unresolved)} DOI(s) could not be resolved and were omitted: "
            + ", ".join(unresolved)
        )
    return [TextContent(type="text", text=text)]
