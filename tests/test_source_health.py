"""The health check reports failures, skips and timeouts, and files each failure once."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from academic_mcp import feedback, source_health  # noqa: E402


@pytest.fixture
def probes(monkeypatch):
    async def ok():
        return "fine"

    async def broken():
        raise RuntimeError("HTTP 401")

    async def empty():
        assert [], "empty result"

    async def unconfigured():
        raise source_health.Skip("not set")

    async def slow():
        await asyncio.sleep(5)

    monkeypatch.setattr(source_health, "QUICK", {
        "good": ok, "auth": broken, "empty": empty, "absent": unconfigured})
    monkeypatch.setattr(source_health, "FULL", {"slow": slow})
    return monkeypatch


async def test_quick_run_classifies_each_probe(probes):
    results = {r.name: r for r in await source_health.run()}
    assert set(results) == {"good", "auth", "empty", "absent"}  # slow probes only on full
    assert results["good"].status == "ok"
    assert results["auth"].status == "fail" and "HTTP 401" in results["auth"].detail
    assert results["empty"].status == "fail" and "empty result" in results["empty"].detail
    assert results["absent"].status == "skipped"
    report = source_health.format_report(list(results.values()))
    assert report.startswith("2 of 4 pathways failing: auth, empty")


async def test_timeout_is_a_failure(probes):
    probes.setattr(source_health, "_run_one", _with_timeout(source_health._run_one, 0.05))
    results = await source_health.run(only=["slow"])
    assert [(r.name, r.status) for r in results] == [("slow", "fail")]
    assert "timed out" in results[0].detail


def _with_timeout(run_one, seconds):
    async def wrapped(name, probe, timeout):
        return await run_one(name, probe, seconds)
    return wrapped


async def test_each_failure_is_filed_once(probes, tmp_path, monkeypatch):
    monkeypatch.setenv("FEEDBACK_DB_PATH", str(tmp_path / "fb.sqlite3"))
    results = await source_health.run()
    first = source_health.file_failures(results)
    assert len(first) == 2
    assert source_health.file_failures(results) == []  # still open: not filed again
    item = feedback.get(first[0])
    assert item["tool_name"] == "source_health"
    assert item["summary"].startswith("Health check: ")
    feedback.update(first[0], "resolved", "fixed")
    assert len(source_health.file_failures(results)) == 1  # fails again after a fix
