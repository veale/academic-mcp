"""Tasks extension store, negotiation and research workflow over MCP."""

import asyncio
import json
import re
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent

from academic_mcp import browser_acquisition, mcp_tasks, server, text_cache
from academic_mcp.auth import wrap_app
from academic_mcp.config import config
from academic_mcp.core import fetch_jobs


def without_ledger(result):
    """A tool result with its research-ledger line removed (each call has its own ledger)."""
    import copy
    result = copy.deepcopy(result)
    for item in result.get("content", []):
        if item.get("type") == "text":
            item["text"] = re.sub(r"\n\nledger: L-[\w-]{12}( \([^)]*\))?$", "", item["text"])
    return result


@pytest.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_tasks, "GRACE_SECONDS", 0.1)
    async with mcp_tasks.TaskStore(tmp_path / "tasks.sqlite").run() as store:
        yield store


async def wait_for_status(store, task_id, status):
    async with asyncio.timeout(3):
        while (result := await store.get("alice", task_id))["status"] != status:
            await asyncio.sleep(0.01)
    return result


async def test_inline_and_completed_tool_error(store):
    result = {"resultType": "complete", "content": [], "isError": True, "structuredContent": {"value": 7}}
    work = AsyncMock(return_value=result)
    assert await store.submit("alice", "batch_search", "hash", work) == result

    release = asyncio.Event()

    async def slow():
        await mcp_tasks.report_progress("Processing 2/5 papers")
        await release.wait()
        return result

    task = await store.submit("alice", "batch_search", "hash", slow)
    task_id = task["taskId"]
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", task_id)
    assert task["resultType"] == "task" and "content" not in task
    assert task["status"] == "working"
    assert task["statusMessage"] == "Processing 2/5 papers"
    assert task["createdAt"] and task["lastUpdatedAt"] and task["ttlMs"] >= 5_400_000
    assert task["pollIntervalMs"] == 2000
    assert (await store.get("alice", task_id))["resultType"] == "complete"
    release.set()
    completed = await wait_for_status(store, task_id, "completed")
    assert completed["result"] == result
    assert completed["statusMessage"] == "Completed with a tool error"
    await store.cancel("alice", task_id)
    assert (await store.get("alice", task_id)) == completed


async def test_cancel_before_start_and_during_work(store):
    never_runs = AsyncMock()
    async with store.slots["index"]:
        queued = await store.submit("alice", "semantic_index_rebuild", "hash", never_runs,
                                    group="index", interruptible=False)
        await store.cancel("alice", queued["taskId"])
    assert (await store.get("alice", queued["taskId"]))["status"] == "cancelled"
    never_runs.assert_not_awaited()

    cleaned = asyncio.Event()

    async def slow():
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    running = await store.submit("alice", "fetch_document", "hash", slow)
    async with mcp_tasks.TaskStore(store.path).run() as other_worker:
        await other_worker.cancel("alice", running["taskId"])
        await asyncio.wait_for(cleaned.wait(), 2)
        cancelled = await other_worker.get("alice", running["taskId"])
        assert cancelled["status"] == "cancelled" and "result" not in cancelled


async def test_protocol_failure_and_owner_isolation(store):
    async def fail():
        raise MCPError(code=-32603, message="Protocol failure", data={"cause": "test"})

    result = await store.submit("alice", "find_pdf_urls", "hash", fail)
    assert result["status"] == "failed"
    task_id = result["taskId"]
    failed = await store.get("alice", task_id)
    assert failed["error"] == {"code": -32603, "message": "Protocol failure", "data": {"cause": "test"}}
    for owner, ident in [("bob", task_id), ("alice", "unknown")]:
        for operation, args in [(store.get, ()), (store.cancel, ()), (store.update, ({},))]:
            with pytest.raises(MCPError) as error:
                await operation(owner, ident, *args)
            assert error.value.error.code == -32602


async def test_input_update_and_ttl(store):
    prompt = {"method": "elicitation/create", "params": {"message": "Example"}}
    async with store.db() as conn:
        now = time.time()
        await conn.execute(
            """INSERT INTO mcp_tasks
               (id,owner,worker,tool,args_hash,status,message,created,updated,expires,poll_ms,input_requests)
               VALUES ('input','alice',?,'example','hash','input_required','Awaiting input',?,?,?,?,?)""",
            (store.worker_id, now, now, now + 60, 2000, json.dumps({"a": prompt, "b": prompt})),
        )
    assert (await store.get("alice", "input"))["inputRequests"] == {"a": prompt, "b": prompt}
    assert await store.update("alice", "input", {"a": {"action": "accept"}, "unknown": {}}) == {}
    assert (await store.get("alice", "input"))["inputRequests"] == {"b": prompt}
    await store.update("alice", "input", {"a": {"action": "decline"}, "b": {"action": "cancel"}})
    assert (await store.get("alice", "input"))["status"] == "working"
    async with store.db() as conn:
        row = await store.row(conn, "alice", "input")
        assert json.loads(row["input_responses"]) == {"a": {"action": "accept"}, "b": {"action": "cancel"}}
        await conn.execute("UPDATE mcp_tasks SET expires=0 WHERE id='input'")
    with pytest.raises(MCPError) as error:
        await store.get("alice", "input")
    assert error.value.error.code == -32602
    await store.sweep()
    async with store.db() as conn:
        assert not await conn.execute_fetchall("SELECT id FROM mcp_tasks")


async def test_restart_recovers_dead_worker_and_keeps_completed_results(store):
    async with store.db() as conn:
        now = time.time()
        (store.workers_dir / "dead-worker").touch()
        await conn.executemany(
            """INSERT INTO mcp_tasks
               (id,owner,worker,tool,args_hash,status,message,created,updated,expires,poll_ms,result)
               VALUES (?,'alice',?,'batch_search','hash',?,?, ?,?,?,2000,?)""",
            [
                ("busy", "dead-worker", "working", "Running", now, now, now + 60, None),
                ("saved", "dead-worker", "completed", "Done", now, now, now + 60, '{"content":[]}'),
                ("live", store.worker_id, "working", "Running", now, now, now + 60, None),
            ],
        )
    async with mcp_tasks.TaskStore(store.path).run() as restarted:
        failed = await restarted.get("alice", "busy")
        assert failed["status"] == "failed" and "restart" in failed["statusMessage"]
        assert failed["error"]["code"] == -32603
        assert (await restarted.get("alice", "saved"))["result"] == {"content": []}
        assert (await restarted.get("alice", "live"))["status"] == "working"


async def test_workers_can_initialize_the_same_new_store_concurrently(tmp_path):
    async def open_store():
        async with mcp_tasks.TaskStore(tmp_path / "shared.sqlite").run():
            pass

    await asyncio.gather(*(open_store() for _ in range(5)))


@pytest.fixture
async def wire(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "pdf_cache_dir", tmp_path)
    monkeypatch.setattr(mcp_tasks, "GRACE_SECONDS", 0.15)
    monkeypatch.setenv("BROWSER_ACQUISITION_DIR", str(tmp_path / "browser"))
    monkeypatch.setenv("BROWSER_WORKER_TOKEN", "worker-key")
    monkeypatch.setenv("MCP_API_KEY", "mcp-test-key")
    manager = StreamableHTTPSessionManager(app=server.server, json_response=False, stateless=False)
    ready = asyncio.Event()
    stopping = asyncio.Event()

    async def run_manager():
        async with manager.run():
            ready.set()
            await stopping.wait()

    lifespan = asyncio.create_task(run_manager())
    try:
        await asyncio.wait_for(ready.wait(), 3)
        async with httpx.AsyncClient(
            base_url="http://academic.test",
            transport=httpx.ASGITransport(app=wrap_app(manager.handle_request)),
            headers={"Authorization": "Bearer mcp-test-key", "Accept": "application/json, text/event-stream"},
        ) as client:
            yield client
    finally:
        stopping.set()
        await lifespan


async def rpc(client, method, params=None, *, capability=True, token=None, route=None):
    params = {} if params is None else dict(params)
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": mcp_tasks.PROTOCOL,
        mcp_tasks.CLIENT_CAPABILITIES: {"extensions": {mcp_tasks.EXTENSION: {}}} if capability else {},
    }
    headers = {"MCP-Protocol-Version": mcp_tasks.PROTOCOL, "Mcp-Method": method}
    if name := route or params.get("name") or params.get("taskId"):
        headers["Mcp-Name"] = name
    if token is not None:
        headers["Authorization"] = token
    return await client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
    })


async def wait_for_wire(client, task_id, predicate):
    async with asyncio.timeout(6):
        while True:
            result = (await rpc(client, "tasks/get", {"taskId": task_id})).json()["result"]
            if predicate(result):
                return result
            await asyncio.sleep(0.02)


async def test_http_negotiation_and_result_parity(wire, monkeypatch):
    discover = (await rpc(wire, "server/discover", capability=False)).json()["result"]
    assert discover["supportedVersions"] == [mcp_tasks.PROTOCOL]
    assert discover["capabilities"]["extensions"] == {mcp_tasks.EXTENSION: {}, "io.modelcontextprotocol/ui": {}}

    tool_result = CallToolResult(
        content=[TextContent(type="text", text="test")],
        structured_content={"papers": ["10.1000/example"]},
        is_error=True,
    )
    pending = asyncio.Event()

    async def batch(_):
        await mcp_tasks.report_progress("Searching previously retrieved papers")
        await pending.wait()
        return tool_result

    monkeypatch.setattr(server, "_handle_batch_search", batch)
    params = {"name": "batch_search", "arguments": {"dois": ["10.1000/example"], "terms": ["test"]}}
    # Each call opts in separately. Discovery and an earlier tool call do not opt in for it.
    response = await rpc(wire, "tools/call", params)
    assert response.status_code == 200 and "Mcp-Session-Id" not in response.headers
    task = response.json()["result"]
    assert task["resultType"] == "task"
    task_params = {"taskId": task["taskId"]}
    denied = await rpc(wire, "tasks/get", task_params, token="")
    assert denied.status_code == 401
    missing = (await rpc(wire, "tasks/get", task_params, capability=False)).json()["error"]
    assert missing["code"] == -32021
    assert missing["data"]["requiredCapabilities"] == {"extensions": {mcp_tasks.EXTENSION: {}}}
    assert (await rpc(wire, "tasks/get", task_params, route="wrong")).json()["error"]["code"] == -32602

    pending.set()
    inline = (await rpc(wire, "tools/call", params, capability=False)).json()["result"]
    completed = await wait_for_wire(wire, task["taskId"], lambda t: t["status"] == "completed")
    assert "ledger: L-" in inline["content"][0]["text"]
    assert without_ledger(completed["result"]) == without_ledger(inline) and inline["isError"]
    assert without_ledger((await rpc(wire, "tools/call", params)).json()["result"]) == without_ledger(inline)


async def test_browser_task_allows_other_research_and_uses_existing_queue(wire):
    params = {"name": "browser_acquisition", "arguments": {"action": "request", "doi": "10.1000/browser"}}
    task = (await rpc(wire, "tools/call", params)).json()["result"]
    assert task["resultType"] == "task"
    work = await browser_acquisition.claim("test-desktop")
    assert "mcp_task" not in work
    await browser_acquisition.report(work["id"], work["lease"], "needs_login", "University login required")
    progress = await wait_for_wire(wire, task["taskId"], lambda t: "University login required" in t["statusMessage"])
    assert progress["status"] == "working"
    assert "inputRequests" not in progress

    # A cached-text analysis completes while the publisher browser is still waiting.
    text_cache.put_cached("10.1000/context", "research finds new research methods", "test", [])
    other = {"name": "batch_search", "arguments": {"dois": ["10.1000/context"], "terms": ["research"]}}
    result = (await rpc(wire, "tools/call", other)).json()["result"]
    assert result["resultType"] == "complete"
    assert "10.1000/context — 2 mentions" in result["content"][0]["text"]

    conn = await browser_acquisition.db()
    try:
        await conn.execute("UPDATE jobs SET result=? WHERE id=?", ('{"content_ready":true}', work["id"]))
        await conn.commit()
    finally:
        await conn.close()
    await browser_acquisition.report(work["id"], work["lease"], "complete", "Article retrieved")
    complete = await wait_for_wire(wire, task["taskId"], lambda t: t["status"] == "completed")
    assert json.loads(complete["result"]["content"][0]["text"])["state"] == "complete"


@pytest.mark.parametrize("shared", [False, True])
async def test_browser_cancel_releases_only_exclusive_queue_job(wire, shared):
    params = {"name": "browser_acquisition", "arguments": {"action": "request", "doi": "10.1000/cancel"}}
    task = (await rpc(wire, "tools/call", params)).json()["result"]
    work = await browser_acquisition.claim("test-desktop")
    if shared:
        legacy = (await rpc(wire, "tools/call", params, capability=False)).json()["result"]
        assert json.loads(legacy["content"][0]["text"])["id"] == work["id"]

    ack = (await rpc(wire, "tasks/cancel", {"taskId": task["taskId"]})).json()["result"]
    assert ack["resultType"] == "complete"
    await wait_for_wire(wire, task["taskId"], lambda t: t["status"] == "cancelled")
    if not shared:
        async with asyncio.timeout(3):
            while (await browser_acquisition.status(work["id"]))["state"] != "cancelled":
                await asyncio.sleep(0.02)
    else:
        assert (await browser_acquisition.status(work["id"]))["state"] == "claimed"


async def test_fulltext_task_waits_past_legacy_budget(wire, monkeypatch):
    monkeypatch.setenv("FETCH_RESPONSE_WAIT_SECONDS", "0.001")
    release = asyncio.Event()

    async def fetch(_):
        fetch_jobs.report_stage("Loading the publisher page in a browser")
        await release.wait()
        return [TextContent(type="text", text="Retrieved full text")]

    monkeypatch.setattr(server, "_fetch_pdf_response", fetch)
    params = {"name": "fetch_fulltext", "arguments": {"doi": "10.1000/slow-wire"}}
    task = (await rpc(wire, "tools/call", params)).json()["result"]
    assert task["resultType"] == "task"
    fallback = (await rpc(wire, "tools/call", params, capability=False)).json()["result"]
    assert "still in progress" in fallback["content"][0]["text"]
    progress = await wait_for_wire(wire, task["taskId"], lambda t: "publisher page" in t["statusMessage"])
    assert progress["status"] == "working"
    release.set()
    complete = await wait_for_wire(wire, task["taskId"], lambda t: t["status"] == "completed")
    assert without_ledger(complete["result"])["content"][0]["text"] == "Retrieved full text"


@pytest.mark.parametrize("shared", [False, True])
async def test_fulltext_cancellation_cleans_up_only_unshared_work(wire, monkeypatch, shared):
    release = asyncio.Event()
    cleaned = asyncio.Event()

    async def fetch(_):
        try:
            await release.wait()
            return [TextContent(type="text", text="Full text is ready")]
        finally:
            cleaned.set()

    monkeypatch.setattr(server, "_fetch_pdf_response", fetch)
    params = {"name": "fetch_fulltext", "arguments": {"doi": f"10.1000/cancel-{shared}"}}
    first = (await rpc(wire, "tools/call", params)).json()["result"]
    if shared:
        second = (await rpc(wire, "tools/call", params)).json()["result"]

    await rpc(wire, "tasks/cancel", {"taskId": first["taskId"]})
    await wait_for_wire(wire, first["taskId"], lambda t: t["status"] == "cancelled")
    if shared:
        assert not cleaned.is_set()
        release.set()
        result = await wait_for_wire(wire, second["taskId"], lambda t: t["status"] == "completed")
        assert without_ledger(result["result"])["content"][0]["text"] == "Full text is ready"
    await asyncio.wait_for(cleaned.wait(), 2)
