"""Lazy MCP gateway.

The agent only starts this process and `uri-assistant-self`. The other
servers stay in `.cursor/mcp-catalog.json` until the model asks for one.

Tools:
  mcp_load(server) -> that server's tools (name, description, inputSchema)
  mcp_call(server, tool, arguments) -> the tool result. Starts the server
  if it is not already running.

Reliability design
------------------
Each lazy child MCP server runs inside its own dedicated ``asyncio.Task``
(``_ServerWorker``) that owns BOTH ``__aenter__`` and ``__aexit__`` of
``stdio_client`` and ``ClientSession``. That avoids ``anyio`` cross-task
``CancelScope`` crashes when the agent issues parallel ``mcp_call`` requests
or when a child crashes and needs to be evicted and restarted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
CALL_TIMEOUT_SECONDS = 120


def _setup_gateway_logging() -> None:
    if log.handlers:
        return
    data_dir = Path(os.environ.get("BOT_DATA_DIR", str(REPO_ROOT / "bot" / "data")))
    if not data_dir.is_absolute():
        data_dir = REPO_ROOT / data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            data_dir / "mcp_gateway.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        fh.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
        )
        log.addHandler(fh)
        log.setLevel(logging.INFO)
        log.propagate = False
    except OSError:
        pass


def _read_timeout(seconds: float):
    """Mac's mcp client wants a timedelta. The VM's wants seconds as a float."""
    annotation = str(ClientSession.__init__.__annotations__.get("read_timeout_seconds", ""))
    if "timedelta" in annotation:
        return timedelta(seconds=seconds)
    return seconds


_INHERIT = (
    "HOME",
    "PATH",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "NODE_PATH",
    "SSL_CERT_FILE",
    "USER",
    "LOGNAME",
    "SHELL",
)

server: Server = Server("mcp-gateway")


def _catalog_path() -> Path:
    raw = os.environ.get("MCP_CATALOG_PATH", "").strip()
    if raw:
        return Path(raw)
    return REPO_ROOT / ".cursor" / "mcp-catalog.json"


def read_catalog() -> dict[str, dict]:
    path = _catalog_path()
    data = json.loads(path.read_text() or "{}")
    servers = data.get("servers") or {}
    if not isinstance(servers, dict):
        raise RuntimeError(f"mcp catalog has no servers object: {path}")
    return servers


def _child_env(spec: dict) -> dict[str, str]:
    env = {key: os.environ[key] for key in _INHERIT if os.environ.get(key)}
    for key, value in (spec.get("env") or {}).items():
        env[str(key)] = str(value)
    return env


def _tool_payload(tool) -> dict:
    return {
        "name": tool.name,
        "description": tool.description or "",
        "inputSchema": tool.inputSchema,
    }


def _result_text(result) -> str:
    parts: list[str] = []
    for block in result.content or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
            continue
        dumper = getattr(block, "model_dump", None)
        parts.append(json.dumps(dumper(), ensure_ascii=False) if dumper else str(block))
    body = "\n".join(parts).strip() or "{}"
    if result.isError:
        return "ERROR: " + body
    return body


class _ServerWorker:
    """Owns one child MCP server inside a single dedicated asyncio.Task."""

    def __init__(self, name: str, spec: dict) -> None:
        self.name = name
        self.spec = spec
        self._queue: asyncio.Queue[tuple[str, tuple[Any, ...], asyncio.Future[Any]] | None] = (
            asyncio.Queue()
        )
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._dead = False
        self._task = asyncio.create_task(self._run(), name=f"mcp-worker-{name}")

    @property
    def alive(self) -> bool:
        return not self._dead and not self._task.done()

    async def wait_ready(self) -> None:
        await self._ready

    async def request(self, op: str, *args: Any) -> Any:
        if not self.alive:
            raise RuntimeError(f"server {self.name!r} is no longer running")
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        await self._queue.put((op, args, fut))
        return await fut

    async def stop(self) -> None:
        self._dead = True
        if not self._task.done():
            await self._queue.put(None)
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, Exception):
                self._task.cancel()
                try:
                    await self._task
                except BaseException:
                    pass

    async def _run(self) -> None:
        command = self.spec.get("command")
        if not command:
            err = RuntimeError(f"{self.name} has no command")
            if not self._ready.done():
                self._ready.set_exception(err)
            self._dead = True
            return

        stack = AsyncExitStack()
        try:
            params = StdioServerParameters(
                command=str(command),
                args=[str(arg) for arg in (self.spec.get("args") or [])],
                env=_child_env(self.spec),
                cwd=self.spec.get("cwd") or str(REPO_ROOT),
            )
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(
                ClientSession(
                    read, write, read_timeout_seconds=_read_timeout(CALL_TIMEOUT_SECONDS)
                )
            )
            await session.initialize()
            log.info("started child MCP server=%s", self.name)
            if not self._ready.done():
                self._ready.set_result(None)

            while True:
                item = await self._queue.get()
                if item is None:
                    break
                op, args, fut = item
                if fut.cancelled():
                    continue
                try:
                    if op == "load":
                        result = await session.list_tools()
                        tools = list(result.tools)
                        cursor = getattr(result, "nextCursor", None)
                        while cursor:
                            result = await session.list_tools(cursor)
                            tools.extend(result.tools)
                            cursor = getattr(result, "nextCursor", None)
                        val: Any = [_tool_payload(tool) for tool in tools]
                    elif op == "call":
                        tool_name, tool_args = args
                        res = await session.call_tool(tool_name, tool_args)
                        val = _result_text(res)
                    else:
                        raise RuntimeError(f"unknown op {op!r}")
                    if not fut.done():
                        fut.set_result(val)
                except BaseException as exc:
                    if not fut.done():
                        fut.set_exception(exc)
                    # If the transport broke (EOF / ClosedResourceError / BrokenPipe),
                    # exit the worker loop so the pool will respawn cleanly on next call.
                    exc_name = type(exc).__name__
                    if isinstance(exc, (BrokenPipeError, ConnectionError, EOFError)) or (
                        "Closed" in exc_name or "Broken" in exc_name or "EndOfStream" in exc_name
                    ):
                        log.warning("child MCP %s transport died (%s); stopping worker", self.name, exc_name)
                        break
        except BaseException as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
            else:
                log.warning("child MCP %s worker exited with %s: %s", self.name, type(exc).__name__, _safe_error(exc))
        finally:
            self._dead = True
            # Fail any queued waiters cleanly
            while not self._queue.empty():
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item is not None:
                    _, _, fut = item
                    if not fut.done():
                        fut.set_exception(RuntimeError(f"server {self.name!r} closed"))
            try:
                await stack.aclose()
            except BaseException as exc:
                log.debug("error closing child MCP %s stack: %s", self.name, type(exc).__name__)


class McpPool:
    """One isolated worker task per child MCP server, with automatic crash recovery."""

    def __init__(self) -> None:
        self._workers: dict[str, _ServerWorker] = {}
        self._start_lock = asyncio.Lock()

    async def close(self) -> None:
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            try:
                await worker.stop()
            except Exception:
                log.exception("mcp gateway: failed to stop %s", worker.name)

    async def _evict(self, name: str, worker: _ServerWorker) -> None:
        async with self._start_lock:
            if self._workers.get(name) is worker:
                self._workers.pop(name, None)
        try:
            await worker.stop()
        except Exception:
            pass

    async def _get(self, name: str) -> _ServerWorker:
        catalog = read_catalog()
        if name not in catalog:
            known = ", ".join(sorted(catalog)) or "(none)"
            raise RuntimeError(f"unknown server {name!r}. Known: {known}")
        async with self._start_lock:
            worker = self._workers.get(name)
            if worker is not None and not worker.alive:
                self._workers.pop(name, None)
                worker = None
            if worker is None:
                worker = _ServerWorker(name, catalog[name])
                try:
                    await worker.wait_ready()
                except BaseException:
                    await worker.stop()
                    raise
                self._workers[name] = worker
        return worker

    async def _run_with_retry(self, name: str, op: str, *args: Any) -> Any:
        last_exc: BaseException | None = None
        for attempt in range(2):
            worker = await self._get(name)
            try:
                return await worker.request(op, *args)
            except Exception as exc:
                last_exc = exc
                should_retry = attempt == 0 and (
                    not worker.alive
                    or isinstance(exc, (BrokenPipeError, ConnectionError, EOFError))
                    or any(tok in type(exc).__name__ for tok in ("Closed", "Broken", "EndOfStream", "Timeout"))
                )
                if should_retry:
                    log.warning(
                        "mcp gateway: %s.%s failed (%s); restarting child server and retrying once",
                        name, op, type(exc).__name__,
                    )
                    await self._evict(name, worker)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def load(self, name: str) -> list[dict]:
        t0 = time.monotonic()
        tools = await self._run_with_retry(name, "load")
        log.info("load server=%s tools=%d (%.2fs)", name, len(tools), time.monotonic() - t0)
        return tools

    async def call(self, name: str, tool: str, arguments: dict | None) -> str:
        t0 = time.monotonic()
        body = await self._run_with_retry(name, "call", tool, arguments or {})
        log.info(
            "call server=%s tool=%s ok chars=%d (%.2fs)",
            name, tool, len(body), time.monotonic() - t0,
        )
        return body


pool = McpPool()


def _text(body: str) -> list[TextContent]:
    return [TextContent(type="text", text=body)]


def _safe_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"[:500]
    try:
        for spec in read_catalog().values():
            for value in (spec.get("env") or {}).values():
                secret = str(value)
                if len(secret) >= 6 and secret in text:
                    text = text.replace(secret, "[redacted]")
    except Exception:
        return type(exc).__name__
    return text


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="mcp_load",
            description=(
                "Start one MCP server and return its tools: name, description, "
                "and inputSchema. Pass a server name from the prompt list. "
                "Load only the server this message needs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "server": {"type": "string", "description": "Server name, such as aliexpress."},
                },
                "required": ["server"],
            },
        ),
        Tool(
            name="mcp_call",
            description=(
                "Call one tool on one MCP server. Starts that server if it is "
                "not running, so you can skip mcp_load when you already know "
                "the tool name. arguments is that tool's input object."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "server": {"type": "string"},
                    "tool": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["server", "tool"],
            },
        ),
    ]


def _policy_database_id() -> str:
    return os.environ.get("NOTION_TASKS_DATABASE_ID", "").strip()


def _refuse_tasks_only(server_name: str, tool: str, arguments: dict | None):
    """Return an error string when this turn's chat may not make the call."""
    from .tool_policy import TASKS_ONLY, assess_gateway_request, tasks_only_enabled

    if not tasks_only_enabled():
        return None
    gate = assess_gateway_request(
        server_name,
        tool,
        arguments or {},
        policy=TASKS_ONLY,
        database_id=_policy_database_id(),
    )
    if not gate.allowed:
        return gate.reason or "refused"
    if gate.check_page_id:
        from .notion_tasks import page_in_tasks_database

        if not page_in_tasks_database(gate.check_page_id, _policy_database_id()):
            return "that page is not in the Tasks database"
    return None


def _arguments(raw) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise RuntimeError("arguments must be an object")


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        server_name = str(arguments.get("server") or "").strip()
        if not server_name:
            return _text("ERROR: server is required")
        if name == "mcp_load":
            refused = _refuse_tasks_only(server_name, "", None)
            if refused:
                return _text("ERROR: " + refused)
            tools = await pool.load(server_name)
            from .tool_policy import filter_notion_tools, tasks_only_enabled

            if tasks_only_enabled():
                tools = filter_notion_tools(tools, database_id=_policy_database_id())
            return _text(json.dumps({"server": server_name, "tools": tools}, ensure_ascii=False))
        if name == "mcp_call":
            tool = str(arguments.get("tool") or "").strip()
            if not tool:
                return _text("ERROR: tool is required")
            call_args = _arguments(arguments.get("arguments"))
            refused = _refuse_tasks_only(server_name, tool, call_args)
            if refused:
                return _text("ERROR: " + refused)
            body = await pool.call(server_name, tool, call_args)
            return _text(body)
        return _text(f"ERROR: unknown tool {name}")
    except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        safe = _safe_error(exc)
        log.warning("call_tool %s failed: %s", name, safe)
        return _text("ERROR: " + safe)


async def _main() -> None:
    _setup_gateway_logging()
    log.info("mcp-gateway starting (catalog=%s)", _catalog_path())
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        await pool.close()
        log.info("mcp-gateway stopped")


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
