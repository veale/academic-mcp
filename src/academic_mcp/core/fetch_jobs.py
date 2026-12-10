"""Coalesced research jobs with bounded response waits, not retrieval deadlines.

A disconnected client or an elapsed response budget never cancels acquisition.
Individual network/parse operations retain their own resource safety limits.
"""

import asyncio
import os
import time
import hashlib
import json
from contextvars import ContextVar

from ..mcp_tasks import current_task

_jobs = {}
_progress = {}
_REPORT_SECONDS = 300
_semaphore = None
_stage = ContextVar("fetch_job_stage", default=None)


def report_stage(message):
    if state := _stage.get():
        state["stage"] = message


def request_key(kind, arguments):
    payload = json.dumps(arguments, sort_keys=True, default=str)
    return kind + ":" + hashlib.sha256(payload.encode()).hexdigest()


def status(key):
    state = _progress.get(key.lower().strip())
    job = _jobs.get(key.lower().strip())
    if not state or not job:
        return None
    now = time.monotonic()
    return {"id": key, "state": "complete" if job[0].done() else ("running" if state["started"] is not None else "queued"),
            "elapsed_seconds": round(now - state["queued"], 1), "message": describe(key)}


async def finish_write(work):
    """Let an in-flight Zotero write finish before releasing a cancelled fetch."""
    state = _stage.get()
    if not state or state["legacy"]:
        return await work
    job = asyncio.create_task(work)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise


async def wait_for_result(key, factory, wait_seconds=None):
    """Join the coalesced job using the caller's response policy."""
    key = key.lower().strip()
    if ctx := current_task.get():
        job = get_or_start(key, factory, managed=True)
        state = _progress[key]
        state["waiters"] += 1
        try:
            while not job.done():
                await asyncio.wait({job}, timeout=2)
                if not job.done() and ctx.tool != "batch_sections":
                    await ctx.report(describe(key, include_stage=True))
        finally:
            state["waiters"] -= 1
            if not job.done() and not state["legacy"] and not state["waiters"]:
                _jobs.pop(key, None)
                _progress.pop(key, None)
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
    else:
        job = get_or_start(key, factory)
        budget = float(os.getenv("FETCH_RESPONSE_WAIT_SECONDS", "25")) if wait_seconds is None else float(wait_seconds)
        if budget <= 0:
            # Explicit zero means the caller wants a comprehensive blocking wait.
            await asyncio.shield(job)
        else:
            await asyncio.wait({job}, timeout=budget)
    if not job.done():
        return False, None
    result = job.result()
    # A returned result has been collected. Subsequent explicit refreshes or
    # retries must run again; successful acquisition will use the disk cache.
    if _jobs.get(key, (None,))[0] is job:
        _jobs.pop(key, None)
        _progress.pop(key, None)
    if isinstance(result, Exception):
        raise result
    return True, result


def describe(doi, *, include_stage=False):
    """Human-readable state of a running job: queued or running, and for how long."""
    state = _progress.get(doi.lower().strip())
    if not state:
        return ""
    now = time.monotonic()
    if state.get("started") is None:
        return f"queued behind other fetches for {now - state['queued']:.0f}s"
    elapsed = now - state["started"]
    if include_stage and (stage := state.get("stage")):
        return f"{stage} ({elapsed:.0f}s)"
    return f"running for {elapsed:.0f}s; retrieval continues until its sources finish"


def get_or_start(doi, factory, *, acquire_slot=True, managed=False):
    global _semaphore
    key = doi.lower().strip()
    existing = _jobs.get(key)
    # A finished job's outcome (including its failure reason) is what a
    # retrying caller needs to see; only start over once it is stale.
    if existing and (not existing[0].done() or time.monotonic() - existing[1] < _REPORT_SECONDS):
        if not managed:
            _progress[key]["legacy"] = True
        return existing[0]
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(4)

    state = {"queued": time.monotonic(), "started": None, "waiters": 0, "legacy": not managed}
    _progress[key] = state

    async def run():
        async def work():
            state["started"] = time.monotonic()
            token = _stage.set(state)
            try:
                return await factory()
            except Exception as exc:
                # Store an outcome rather than leaving an unobserved task
                # exception when the client has already received partial data.
                return exc
            finally:
                _stage.reset(token)
        if not acquire_slot:
            return await work()
        async with _semaphore:
            return await work()

    task = asyncio.create_task(run())
    _jobs[key] = (task, time.monotonic())

    def finished(_):
        if _jobs.get(key, (None,))[0] is task:
            _jobs[key] = (task, time.monotonic())
        for old, (job, stamp) in list(_jobs.items()):
            if job.done() and time.monotonic() - stamp > 600:
                _jobs.pop(old, None)
                _progress.pop(old, None)

    task.add_done_callback(finished)
    return task
