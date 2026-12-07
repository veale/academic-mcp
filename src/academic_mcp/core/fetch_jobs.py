"""Coalesced research jobs with bounded response waits, not retrieval deadlines.

A disconnected client or an elapsed response budget never cancels acquisition.
Individual network/parse operations retain their own resource safety limits.
"""

import asyncio
import os
import time
import hashlib
import json

_jobs = {}
_progress = {}
_REPORT_SECONDS = 300
_semaphore = None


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


async def wait_for_result(key, factory, wait_seconds=None):
    """Return (finished, outcome), keeping the job alive after a response timeout."""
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


def describe(doi):
    """Human-readable state of a running job: queued or running, and for how long."""
    state = _progress.get(doi.lower().strip())
    if not state:
        return ""
    now = time.monotonic()
    if state.get("started") is None:
        return f"queued behind other fetches for {now - state['queued']:.0f}s"
    elapsed = now - state["started"]
    return f"running for {elapsed:.0f}s; retrieval continues until its sources finish"


def get_or_start(doi, factory, *, acquire_slot=True):
    global _semaphore
    key = doi.lower().strip()
    existing = _jobs.get(key)
    # A finished job's outcome (including its failure reason) is what a
    # retrying caller needs to see; only start over once it is stale.
    if existing and (not existing[0].done() or time.monotonic() - existing[1] < _REPORT_SECONDS):
        return existing[0]
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(4)

    _progress[key] = {"queued": time.monotonic(), "started": None}

    async def run():
        async def work():
            _progress[key]["started"] = time.monotonic()
            try:
                return await factory()
            except Exception as exc:
                # Store an outcome rather than leaving an unobserved task
                # exception when the client has already received partial data.
                return exc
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
