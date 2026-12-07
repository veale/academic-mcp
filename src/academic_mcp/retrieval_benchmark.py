"""Run repeatable retrieval cases and record quality, navigation and latency.

Run inside the configured server environment for representative library results.
Live cases can take several minutes; no aggregate deadline cancels acquisition.
PDF/article caches may be populated, but automatic imports, prewarming and
desktop handoffs are disabled during this standalone benchmark process.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time


def search_metrics(hits, case):
    expected = {d.lower() for d in case.get("expected_dois", [])}
    ranks = [i for i, h in enumerate(hits, 1) if h.doi and h.doi.lower() in expected]
    if case.get("expected_title"):
        ranks += [i for i, h in enumerate(hits, 1) if case["expected_title"].casefold() == h.title.casefold()]
    if case.get("expect_empty"):
        return {"passed": not hits, "result_count": len(hits)}
    return {"passed": bool(ranks), "reciprocal_rank": 1 / min(ranks) if ranks else 0,
            "expected_doi_recall": len({h.doi.lower() for h in hits if h.doi} & expected) / len(expected) if expected else None,
            "result_count": len(hits)}


async def run_case(case, live=False):
    from . import identity
    from .core import search, fetch, in_article
    from .core.types import ArticleId

    started = time.perf_counter()
    row = {"id": case["id"], "kind": case["kind"]}
    try:
        kind = case["kind"]
        if kind in {"search", "fetch"} and not live:
            return {**row, "skipped": "requires --live; uses external sources and may populate caches"}
        if kind == "search":
            diagnostics = {}
            hits = await search.search_papers(**{k: case[k] for k in (
                "query", "semantic_query", "source", "venue", "domain_hint", "limit") if k in case}, diagnostics=diagnostics)
            # Evaluate the same two lists the interfaces show, not the overfetch pool.
            limit = case.get("limit", 10)
            shown = [h for h in hits if h.in_zotero][:limit] + [h for h in hits if not h.in_zotero][:limit]
            row.update(search_metrics(shown, case), diagnostics=diagnostics,
                       hits=[{"doi": h.doi, "title": h.title, "venue": h.venue} for h in shown])
        elif kind == "fetch":
            result = await fetch.fetch_article(ArticleId(**{k: case[k] for k in ("doi", "isbn", "url") if k in case}), mode="sections")
            row.update(passed=bool(result.word_count and not result.error), word_count=result.word_count,
                       sections=len(result.available_sections), identity=result.identity, warnings=result.content_warnings,
                       error=result.error, source=result.source, manual_review=case.get("manual_review", False))
            expected = case.get("expected_title")
            if expected:
                from . import text_cache
                article = text_cache.get_cached(result.doi)
                check = identity.check_identity(article.text if article else result.text, expected,
                                                expected_doi=case.get("doi"))
                row["identity"] = check.to_dict()
                row["passed"] = row["passed"] and check.status == identity.PASS
        elif kind == "passage":
            try:
                result = await in_article.search_in_article(case["doi"], [case["query"]])
            except LookupError:
                return {**row, "skipped": "article is not cached; run its fetch case with --live first"}
            matches = [m for term in result.term_results for m in term.matches]
            row.update(passed=bool(matches), passages=len(matches),
                       offsets=[(m.char_start, m.char_end) for m in matches])
        elif kind == "identity":
            check = identity.check_identity(case["text"], case["title"], expected_doi=case["doi"])
            row.update(passed=check.status == case["expected_status"], identity=check.to_dict())
        else:
            raise ValueError(f"Unknown benchmark kind: {kind}")
    except Exception as exc:
        row.update(passed=False, error=f"{type(exc).__name__}: {exc}")
    row["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    return row


async def run(cases, live=False):
    from .config import config
    from .http_client import aclose_all
    old_import, old_prewarm = config.auto_import_to_zotero, config.prewarm_enabled
    old_acquisition = os.environ.get("BROWSER_ACQUISITION_ENABLED")
    config.auto_import_to_zotero = config.prewarm_enabled = False
    os.environ["BROWSER_ACQUISITION_ENABLED"] = "false"
    results = []
    try:
        for case in cases:
            row = await run_case(case, live)
            results.append(row)
            print(f"{case['id']}: {'skipped' if 'skipped' in row else 'passed' if row['passed'] else 'failed'}", flush=True)
    finally:
        config.auto_import_to_zotero, config.prewarm_enabled = old_import, old_prewarm
        if old_acquisition is None:
            os.environ.pop("BROWSER_ACQUISITION_ENABLED", None)
        else:
            os.environ["BROWSER_ACQUISITION_ENABLED"] = old_acquisition
        await aclose_all()
    return {"ran_at": datetime.now(timezone.utc).isoformat(), "live": live, "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("benchmarks/retrieval_cases.json"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--only", help="Comma-separated case ids")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text())
    if args.only:
        requested = set(args.only.split(","))
        known = {c["id"] for c in cases}
        if requested - known:
            parser.error(f"Unknown cases: {sorted(requested - known)}")
        cases = [c for c in cases if c["id"] in requested]
    report = asyncio.run(run(cases, args.live))
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    raise SystemExit(int(any(not c.get("passed", True) for c in report["cases"])))


if __name__ == "__main__":
    main()
