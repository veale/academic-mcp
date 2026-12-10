"""Durable task handles for the MCP Tasks extension."""

import asyncio
import fcntl
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

import aiosqlite
from mcp.shared.exceptions import MCPError
from mcp.types import DiscoverResult, RequestParams
from pydantic import Field

from .config import config

logger = logging.getLogger(__name__)
EXTENSION = "io.modelcontextprotocol/tasks"
PROTOCOL = "2026-07-28"
CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
ACTIVE = ("working", "input_required")
GRACE_SECONDS = 1.5
RETENTION_SECONDS = 3600
# Concurrent jobs, execution budget in seconds, poll interval in milliseconds.
WORKLOADS = {
    "research": (3, 1800, 2000),
    "retrieval": (3, 1800, 2000),
    "browser": (12, 86400, 10000),
    "index": (1, 7 * 86400, 15000),
}


class TaskParams(RequestParams):
    task_id: str = Field(alias="taskId", min_length=1, max_length=128)


class UpdateParams(TaskParams):
    input_responses: dict = Field(alias="inputResponses")


def supports_tasks(ctx):
    capabilities = (ctx.meta or {}).get(CLIENT_CAPABILITIES)
    extensions = capabilities.get("extensions") if isinstance(capabilities, dict) else None
    return (
        ctx.protocol_version == PROTOCOL
        and isinstance(extensions, dict)
        and isinstance(extensions.get(EXTENSION), dict)
    )


def require_tasks(ctx):
    if ctx.protocol_version != PROTOCOL:
        raise MCPError(code=-32601, message="Method not found")
    if not supports_tasks(ctx):
        raise MCPError(
            code=-32021, message="Missing required client capability",
            data={"requiredCapabilities": {"extensions": {EXTENSION: {}}}},
        )


def owner(ctx):
    if ctx.request is None:
        return "local-stdio"
    return ctx.request.scope.get("academic_mcp.task_owner", "local-http")


def _check_task_request(ctx, params):
    require_tasks(ctx)
    if ctx.request is not None and ctx.request.headers.get("Mcp-Name") != params.task_id:
        raise MCPError(code=-32602, message="Mcp-Name must match taskId")
    return owner(ctx)


async def _get_rpc(ctx, params):
    return await ctx.lifespan_context.get(_check_task_request(ctx, params), params.task_id)


async def _update_rpc(ctx, params):
    return await ctx.lifespan_context.update(
        _check_task_request(ctx, params), params.task_id, params.input_responses,
    )


async def _cancel_rpc(ctx, params):
    return await ctx.lifespan_context.cancel(_check_task_request(ctx, params), params.task_id)


def register(server):
    async def discover(ctx, params):
        return DiscoverResult(
            supported_versions=[PROTOCOL],
            capabilities=server.get_capabilities(
                protocol_version=ctx.protocol_version, extensions={**server.extensions, EXTENSION: {}},
            ),
            instructions=server.instructions,
        )

    server.add_request_handler("server/discover", RequestParams, discover)
    server.add_request_handler("tasks/get", TaskParams, _get_rpc)
    server.add_request_handler("tasks/update", UpdateParams, _update_rpc)
    server.add_request_handler("tasks/cancel", TaskParams, _cancel_rpc)


def unknown_task():
    return MCPError(code=-32602, message="Unknown or expired task")


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds")


class TaskContext:
    def __init__(self, store, task_id, tool, *, interruptible):
        self.store = store
        self.task_id = task_id
        self.tool = tool
        self.interruptible = interruptible
        self.started = False
        self.stop = threading.Event()
        self._progress_lock = asyncio.Lock()

    def cancelled(self):
        return self.stop.is_set()

    async def report(self, message):
        async with self._progress_lock:
            if not self.cancelled():
                await self.store.report(self.task_id, message)


current_task: ContextVar[TaskContext | None] = ContextVar("academic_mcp_task", default=None)


async def report_progress(message):
    if ctx := current_task.get():
        await ctx.report(message)


class TaskStore:
    def __init__(self, path):
        self.path = path
        self.worker_id = secrets.token_hex(16)
        self.workers_dir = path.parent / "mcp-task-workers"
        self.running = {}
        self.slots = {name: asyncio.Semaphore(limit) for name, (limit, _, _) in WORKLOADS.items()}

    @asynccontextmanager
    async def db(self):
        async with aiosqlite.connect(self.path, timeout=5) as conn:
            conn.row_factory = aiosqlite.Row
            yield conn
            await conn.commit()

    @asynccontextmanager
    async def run(self):
        self.workers_dir.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        worker_path = self.workers_dir / self.worker_id
        with worker_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            async with self.db() as conn:
                await conn.execute("""CREATE TABLE IF NOT EXISTS mcp_tasks (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, worker TEXT NOT NULL,
                    tool TEXT NOT NULL, args_hash TEXT NOT NULL, status TEXT NOT NULL,
                    message TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                    expires REAL NOT NULL, poll_ms INTEGER NOT NULL,
                    result TEXT, error TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
                    input_requests TEXT NOT NULL DEFAULT '{}',
                    input_responses TEXT NOT NULL DEFAULT '{}'
                )""")
                await conn.execute("CREATE INDEX IF NOT EXISTS mcp_tasks_expires ON mcp_tasks(expires)")
                await conn.execute("CREATE INDEX IF NOT EXISTS mcp_tasks_worker ON mcp_tasks(worker, status)")
            await self.sweep()
            maintenance = asyncio.create_task(self.maintain())
            try:
                yield self
            finally:
                maintenance.cancel()
                await asyncio.gather(maintenance, return_exceptions=True)
                jobs = list(self.running.values())
                for ctx, job in jobs:
                    self.signal(ctx, job)
                await asyncio.gather(*(job for _, job in jobs), return_exceptions=True)
                await self.recover(self.worker_id)
                worker_path.unlink(missing_ok=True)

    async def recover(self, worker_id):
        now = time.time()
        error = json.dumps({"code": -32603, "message": "Academic stopped before the task finished"})
        async with self.db() as conn:
            await conn.execute(
                """UPDATE mcp_tasks SET status='failed', message=?, error=?, updated=?,
                   expires=max(expires, ?) WHERE worker=? AND status IN ('working','input_required')""",
                ("Interrupted by an Academic server restart", error, now, now + RETENTION_SECONDS, worker_id),
            )

    async def sweep(self):
        async with self.db() as conn:
            await conn.execute("DELETE FROM mcp_tasks WHERE expires <= ?", (time.time(),))
            rows = await conn.execute_fetchall(
                "SELECT DISTINCT worker FROM mcp_tasks WHERE status IN ('working','input_required') AND worker!=?",
                (self.worker_id,),
            )
        for (worker_id,) in rows:
            path = self.workers_dir / worker_id
            try:
                with path.open("r") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    await self.recover(worker_id)
                    path.unlink(missing_ok=True)
            except BlockingIOError:
                continue
            except FileNotFoundError:
                await self.recover(worker_id)

    async def maintain(self):
        next_sweep = time.monotonic() + 60
        while True:
            await asyncio.sleep(1)
            try:
                if self.running:
                    async with self.db() as conn:
                        rows = await conn.execute_fetchall(
                            "SELECT id FROM mcp_tasks WHERE worker=? AND cancel_requested=1",
                            (self.worker_id,),
                        )
                    for (task_id,) in rows:
                        if pair := self.running.get(task_id):
                            self.signal(*pair)
                if time.monotonic() >= next_sweep:
                    await self.sweep()
                    next_sweep = time.monotonic() + 60
            except Exception:
                logger.exception("MCP task maintenance failed")

    @staticmethod
    def signal(ctx, job):
        if not ctx.cancelled():
            ctx.stop.set()
            if ctx.interruptible or not ctx.started:
                job.cancel()

    async def report(self, task_id, message):
        async with self.db() as conn:
            await conn.execute(
                "UPDATE mcp_tasks SET message=?, updated=? WHERE id=? AND status='working' AND message!=?",
                (message, time.time(), task_id, message),
            )

    async def row(self, conn, owner, task_id):
        cursor = await conn.execute(
            "SELECT * FROM mcp_tasks WHERE owner=? AND id=? AND expires>?",
            (owner, task_id, time.time()),
        )
        row = await cursor.fetchone()
        if row is None:
            raise unknown_task()
        return row

    async def get(self, owner, task_id, *, initial=False):
        async with self.db() as conn:
            row = await self.row(conn, owner, task_id)
        result = {
            "resultType": "task" if initial else "complete",
            "taskId": row["id"], "status": row["status"], "statusMessage": row["message"],
            "createdAt": timestamp(row["created"]), "lastUpdatedAt": timestamp(row["updated"]),
            "ttlMs": round((row["expires"] - row["created"]) * 1000), "pollIntervalMs": row["poll_ms"],
        }
        if not initial:
            field = {"completed": "result", "failed": "error", "input_required": "inputRequests"}.get(row["status"])
            if field:
                result[field] = json.loads(row["input_requests" if field == "inputRequests" else field])
        return result

    async def update(self, owner, task_id, responses):
        async with self.db() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await self.row(conn, owner, task_id)
            if row["status"] == "input_required":
                pending = json.loads(row["input_requests"])
                accepted = {key: responses[key] for key in pending.keys() & responses.keys()}
                if accepted:
                    answered = json.loads(row["input_responses"])
                    answered.update(accepted)
                    for key in accepted:
                        del pending[key]
                    await conn.execute(
                        """UPDATE mcp_tasks SET input_requests=?, input_responses=?, updated=?,
                           status=?, message=? WHERE id=?""",
                        (json.dumps(pending), json.dumps(answered), time.time(),
                         "input_required" if pending else "working",
                         row["message"] if pending else "Input received", task_id),
                    )
        return {}

    async def cancel(self, owner, task_id):
        async with self.db() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await self.row(conn, owner, task_id)
            if row["status"] in ACTIVE:
                now = time.time()
                await conn.execute(
                    """UPDATE mcp_tasks SET cancel_requested=1, status='cancelled', message='Cancelled',
                       updated=?, expires=max(expires, ?) WHERE id=?""",
                    (now, now + RETENTION_SECONDS, task_id),
                )
        if row["status"] in ACTIVE and (pair := self.running.get(task_id)):
            self.signal(*pair)
        return {}

    async def submit(self, owner, tool, args_hash, work, *, interruptible=True, group="research"):
        task_id = secrets.token_urlsafe(24)
        now = time.time()
        _, timeout, poll_ms = WORKLOADS[group]
        slots = self.slots[group]
        async with self.db() as conn:
            await conn.execute(
                """INSERT INTO mcp_tasks
                   (id,owner,worker,tool,args_hash,status,message,created,updated,expires,poll_ms)
                   VALUES (?,?,?,?,?,'working',?,?,?,?,?)""",
                (task_id, owner, self.worker_id, tool, args_hash, f"Queued: {tool}", now, now,
                 now + timeout + RETENTION_SECONDS, poll_ms),
            )
        ctx = TaskContext(self, task_id, tool, interruptible=interruptible)
        job = asyncio.create_task(self.execute(ctx, tool, work, slots, timeout))
        self.running[task_id] = ctx, job
        job.add_done_callback(lambda _: self.running.pop(task_id, None))
        done, _ = await asyncio.wait({job}, timeout=GRACE_SECONDS)
        if done and not job.cancelled() and (result := job.result()) is not None:
            async with self.db() as conn:
                await conn.execute("DELETE FROM mcp_tasks WHERE id=?", (task_id,))
            return result
        return await self.get(owner, task_id, initial=True)

    async def execute(self, ctx, tool, work, slots, timeout):
        token = current_task.set(ctx)
        try:
            async with asyncio.timeout(timeout):
                async with slots:
                    if ctx.cancelled():
                        return None
                    ctx.started = True
                    await ctx.report(f"Running {tool}")
                    result = await work()
            await self.finish(ctx.task_id, "completed", "Completed with a tool error" if result.get("isError")
                              else "Completed", result=result)
            return result
        except asyncio.CancelledError:
            if not ctx.cancelled() and not asyncio.current_task().cancelling():
                message = "Academic interrupted the underlying operation"
                await self.finish(ctx.task_id, "failed", message, error={"code": -32603, "message": message})
                return None
            raise
        except MCPError as exc:
            await self.finish(ctx.task_id, "failed", exc.error.message, error=exc.error.model_dump(
                mode="json", by_alias=True, exclude_none=True))
        except TimeoutError:
            ctx.stop.set()
            message = "Academic task exceeded its execution limit"
            await self.finish(ctx.task_id, "failed", message, error={"code": -32603, "message": message})
        except Exception:
            logger.exception("MCP task %s failed", ctx.task_id)
            message = "Academic could not finish the task"
            await self.finish(ctx.task_id, "failed", message, error={"code": -32603, "message": message})
        finally:
            current_task.reset(token)

    async def finish(self, task_id, status, message, *, result=None, error=None):
        now = time.time()
        async with self.db() as conn:
            await conn.execute(
                """UPDATE mcp_tasks SET status=?, message=?, updated=?, result=?, error=?,
                   expires=max(expires, ?) WHERE id=? AND status IN ('working','input_required')""",
                (status, message, now, json.dumps(result) if result is not None else None,
                 json.dumps(error) if error is not None else None, now + RETENTION_SECONDS, task_id),
            )


@asynccontextmanager
async def lifespan(_server):
    async with TaskStore(config.pdf_cache_dir / "mcp_tasks.sqlite").run() as store:
        yield store
