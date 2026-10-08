"""MCP connectors: let bots use outside services (GitHub, files, ...) through MCP servers.

Open Bot runs the MCP *client* itself, so every connector call goes through the same approval
gate as shell commands: tools a server marks read-only run on their own, anything else asks
(unless the bot is on Auto).

Threading: the agent loop runs in plain threads; the MCP SDK is asyncio. One background event
loop owns every connection. Each connector lives in its own long-running task that opens the
transport, keeps the session, and serves calls from a queue, so the async context managers are
entered and exited in the same task. Threads talk to it with run_coroutine_threadsafe and a
timeout: a hung server becomes a tool error, never a hung bot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import subprocess
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("openbot.connectors")

CONNECT_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0
SECRET_PLACEHOLDER = "${SECRET}"
BOT_DIR_PLACEHOLDER = "${BOT_DIR}"  # browser connectors: the bot's own folder (its browser profile)
# Browser connectors: the DevTools endpoint of the bot's own headless Chrome, which Open Bot starts
# (browser_host.py) so the web UI can show it live. Filled in at connect time.
BOT_BROWSER_PLACEHOLDER = "${BOT_BROWSER}"
_NAME_OK = re.compile(r"[^A-Za-z0-9_-]")


def slug(text: str, limit: int) -> str:
    s = _NAME_OK.sub("_", text.strip()).strip("_") or "x"
    return s[:limit]


def wire_name(connector_name: str, tool_name: str) -> str:
    """API tool names must match ^[A-Za-z0-9_-]{1,64}$; MCP tool names can contain anything."""
    prefix = slug(connector_name, 20)
    return f"{prefix}__{slug(tool_name, 64 - len(prefix) - 2)}"


@dataclass
class ConnectorTool:
    wire: str                 # name the model sees, e.g. github__list_issues
    connector_id: str
    connector_name: str
    name: str                 # the MCP server's own tool name
    description: str
    input_schema: dict
    read_only: bool
    per_bot: bool = False     # a browser connector: each bot has its own connection and profile

    def api_def(self) -> dict:
        schema = self.input_schema if isinstance(self.input_schema, dict) else {}
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        desc = f"[{self.connector_name}] {self.description or self.name}"
        return {"name": self.wire, "description": desc[:1024], "input_schema": schema}


@dataclass
class _Conn:
    spec: dict
    queue: asyncio.Queue
    ready: asyncio.Future
    task: asyncio.Task | None = None
    tools: list[ConnectorTool] = field(default_factory=list)
    error: str | None = None


def resolve_secret(spec: dict) -> str:
    """The connector's secret: stored value, or the output of its secret command (e.g. `gh auth token`)."""
    if spec.get("secret"):
        return spec["secret"]
    cmd = (spec.get("secret_command") or "").strip()
    if not cmd:
        return ""
    out = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=20,
                         env={**os.environ, "PATH": os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"})
    if out.returncode != 0:
        raise RuntimeError(f"secret command failed: {out.stderr.strip()[:200]}")
    return out.stdout.strip()


def conn_key(spec: dict, bot_id: str | None) -> str:
    """Browser connectors get one connection per bot (separate cookies and logins); others share one."""
    return f"{spec['id']}:{bot_id or '-'}" if spec.get("browser") else spec["id"]


def for_bot(spec: dict, bot_id: str | None) -> dict:
    """The spec with ${BOT_DIR} filled in. Without a bot (the Test button) it is a scratch folder."""
    if not spec.get("browser"):
        return spec
    from . import config
    base = str(config.DATA_DIR / "bots" / bot_id) if bot_id else str(config.DATA_DIR / "connector-test")
    uses_browser = any(BOT_BROWSER_PLACEHOLDER in str(v) for v in [*(spec.get("args") or []), *(spec.get("env") or {}).values()])
    cdp = ""
    if uses_browser:
        from .browser_host import host
        cdp = host.ensure(Path(base) / "browser")
    sub = lambda v: str(v).replace(BOT_DIR_PLACEHOLDER, base).replace(BOT_BROWSER_PLACEHOLDER, cdp)  # noqa: E731
    return {**spec, "args": [sub(a) for a in spec.get("args") or []],
            "env": {k: sub(v) for k, v in (spec.get("env") or {}).items()}}


def _fill(values: dict, secret: str) -> dict:
    return {k: str(v).replace(SECRET_PLACEHOLDER, secret) for k, v in (values or {}).items()}


def _result_text(result) -> tuple[str, bool]:
    """CallToolResult -> (text, is_error). Non-text content is summarized, not dropped."""
    from mcp.types import CallToolResult
    if not isinstance(result, CallToolResult):
        return (f"The connector returned an unsupported result type ({type(result).__name__}).", True)
    parts = []
    for c in result.content or []:
        t = getattr(c, "type", "")
        if t == "text":
            parts.append(c.text)
        elif t == "image":
            parts.append("[image]")
        elif t == "resource":
            res = getattr(c, "resource", None)
            parts.append(getattr(res, "text", None) or f"[resource {getattr(res, 'uri', '')}]")
        else:
            parts.append(f"[{t or 'content'}]")
    if not parts and result.structured_content is not None:
        parts.append(json.dumps(result.structured_content))
    return ("\n".join(parts) or "(no output)", bool(result.is_error))


class ConnectorManager:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="mcp-connectors", daemon=True)
        self._thread.start()
        self._conns: dict[str, _Conn] = {}
        self._lock = threading.Lock()
        self._by_wire: dict[str, ConnectorTool] = {}

    # ---- lifecycle (call from any thread) --------------------------------------
    def _submit(self, coro, timeout: float):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def ensure(self, spec: dict, bot_id: str | None = None, timeout: float = CONNECT_TIMEOUT) -> list[ConnectorTool]:
        """Connect if needed and return the connector's tools. Raises on failure."""
        key, spec = conn_key(spec, bot_id), for_bot(spec, bot_id)
        with self._lock:
            conn = self._conns.get(key)
            if conn and (conn.spec != spec or conn.error):  # settings changed or it died: reconnect
                self._close_key_locked(key)
                conn = None
            if conn is None:
                conn = self._submit(self._start(spec), 5)
                self._conns[key] = conn
        try:
            tools = asyncio.run_coroutine_threadsafe(self._await_ready(conn), self.loop).result(timeout)
        except Exception as e:
            with self._lock:
                if self._conns.get(key) is conn:
                    self._close_key_locked(key)
            raise RuntimeError(f"Couldn't connect to {spec['name']}: {_short(e)}") from e
        with self._lock:
            for t in tools:
                self._by_wire[t.wire] = t
        return tools

    def close(self, connector_id: str) -> None:
        with self._lock:
            self._close_locked(connector_id)

    def _close_locked(self, connector_id: str) -> None:
        """Close every connection of a connector (one per bot for a browser)."""
        for key in [k for k in self._conns if k == connector_id or k.startswith(connector_id + ":")]:
            self._close_key_locked(key)
        self._by_wire = {k: v for k, v in self._by_wire.items() if v.connector_id != connector_id}

    def _close_key_locked(self, key: str) -> None:
        conn = self._conns.pop(key, None)
        if conn:
            self.loop.call_soon_threadsafe(conn.queue.put_nowait, None)

    def _conns_of(self, connector_id: str) -> list[_Conn]:
        return [c for k, c in self._conns.items() if k == connector_id or k.startswith(connector_id + ":")]

    def status(self, connector_id: str) -> dict:
        conns = self._conns_of(connector_id)
        if not conns:
            return {"connected": False, "tools": 0, "error": None}
        ok = [c for c in conns if c.ready.done() and c.error is None]
        if ok:
            return {"connected": True, "tools": len(ok[0].tools), "error": None}
        return {"connected": False, "tools": 0, "error": next((c.error for c in conns if c.error), None)}

    def owns(self, wire: str) -> bool:
        return "__" in wire and wire in self._by_wire

    def tool(self, wire: str) -> ConnectorTool | None:
        return self._by_wire.get(wire)

    def call(self, wire: str, args: dict, bot_id: str | None = None, timeout: float = CALL_TIMEOUT,
             tool_name: str | None = None) -> tuple[str, bool]:
        """Call a connector tool for a bot. tool_name calls another tool of the same connector
        (the browser URL check before typing a saved login)."""
        t = self._by_wire.get(wire)
        if not t:
            return (f"Connector tool {wire!r} isn't available (the connector may have disconnected).", True)
        conn = self._conns.get(f"{t.connector_id}:{bot_id or '-'}" if t.per_bot else t.connector_id)
        if not conn:
            return (f"{t.connector_name} is not connected.", True)
        try:
            result = asyncio.run_coroutine_threadsafe(self._call(conn, tool_name or t.name, args), self.loop).result(timeout)
        except TimeoutError:
            return (f"{t.connector_name} didn't answer within {int(timeout)}s.", True)
        except Exception as e:
            return (f"{t.connector_name} error: {_short(e)}", True)
        return _result_text(result)

    # ---- inside the event loop ---------------------------------------------------
    async def _start(self, spec: dict) -> _Conn:
        conn = _Conn(spec=spec, queue=asyncio.Queue(), ready=self.loop.create_future())
        conn.task = asyncio.create_task(self._serve(conn))
        return conn

    async def _await_ready(self, conn: _Conn) -> list[ConnectorTool]:
        return await asyncio.shield(conn.ready)

    async def _call(self, conn: _Conn, name: str, args: dict):
        fut = self.loop.create_future()
        await conn.queue.put((name, args, fut))
        return await fut

    async def _serve(self, conn: _Conn) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        spec = conn.spec
        try:
            async with AsyncExitStack() as stack:
                secret = await asyncio.to_thread(resolve_secret, spec)
                if spec["kind"] == "stdio":
                    base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "USER")}
                    # Apps launched from Finder get a bare PATH; add where docker/npx/uvx usually live.
                    extra = [d for d in ("/opt/homebrew/bin", "/usr/local/bin") if d not in base.get("PATH", "").split(":")]
                    base["PATH"] = ":".join(filter(None, [base.get("PATH", "/usr/bin:/bin"), *extra]))
                    env = {**base,
                           **_fill(spec.get("env") or {}, secret)}
                    params = StdioServerParameters(command=spec["command"], args=list(spec.get("args") or []), env=env)
                    read, write = await stack.enter_async_context(stdio_client(params, errlog=_DEVNULL))
                else:
                    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
                    http = await stack.enter_async_context(create_mcp_http_client(headers=_fill(spec.get("headers") or {}, secret)))
                    read, write = await stack.enter_async_context(streamable_http_client(spec["url"], http_client=http))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                listed = await session.list_tools()
                tools = []
                for t in listed.tools:
                    ann = t.annotations
                    tools.append(ConnectorTool(
                        wire=wire_name(spec["name"], t.name), connector_id=spec["id"], connector_name=spec["name"],
                        name=t.name, description=t.description or "", input_schema=t.input_schema or {},
                        read_only=bool(ann and ann.read_only_hint), per_bot=bool(spec.get("browser"))))
                conn.tools = tools
                conn.ready.set_result(tools)
                while True:
                    item = await conn.queue.get()
                    if item is None:
                        break
                    name, args, fut = item
                    try:
                        res = await session.call_tool(name, args)
                        if not fut.done():
                            fut.set_result(res)
                    except Exception as e:  # noqa: BLE001 - becomes a tool error result
                        if not fut.done():
                            fut.set_exception(e)
        except BaseException as e:  # noqa: BLE001 - surface any startup/transport failure to callers
            conn.error = _short(e)
            log.warning("connector %s stopped: %s", spec.get("name"), conn.error)
            if not conn.ready.done():
                conn.ready.set_exception(RuntimeError(conn.error))
            while not conn.queue.empty():  # fail anything still waiting
                item = conn.queue.get_nowait()
                if item and not item[2].done():
                    item[2].set_exception(RuntimeError(conn.error))
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise


# stdio_client wants a real file for the server's stderr; keep connector logs out of ours.
_DEVNULL = open(os.devnull, "w")


def _short(e: BaseException) -> str:
    # anyio/taskgroup errors wrap the real cause; show the innermost message.
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return (str(e) or type(e).__name__)[:300]


# Starting points for the "Add connector" form. ${SECRET} is replaced at connect time with the
# connector's secret (a stored token, or the output of its secret command).
PRESETS = [
    {"key": "github", "label": "GitHub (hosted)", "name": "GitHub", "kind": "http",
     "url": "https://api.githubcopilot.com/mcp/", "headers": {"Authorization": "Bearer ${SECRET}"},
     "secret_hint": "A GitHub personal access token, or leave empty and use the command `gh auth token`.",
     "secret_command": "gh auth token",
     "note": "GitHub's hosted MCP server. GitHub documents personal-access-token auth for it."},
    {"key": "github-docker", "label": "GitHub (local, Docker)", "name": "GitHub", "kind": "stdio",
     "command": "docker", "args": ["run", "-i", "--rm", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "ghcr.io/github/github-mcp-server"],
     "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${SECRET}"},
     "secret_hint": "A GitHub personal access token, or use the command `gh auth token`.",
     "secret_command": "gh auth token",
     "note": "Runs GitHub's official MCP server on this Mac. Needs Docker."},
    {"key": "browser", "label": "Web browser", "name": "Browser", "kind": "stdio", "browser": True,
     "command": "npx", "args": ["-y", "@playwright/mcp@0.0.83", "--cdp-endpoint", "${BOT_BROWSER}",
                                "--output-dir", "${BOT_DIR}/browser-output"],
     "secret_hint": "",
     "note": "A web browser bots drive themselves (Playwright). Each bot gets its own browser and "
             "profile, so it stays signed in and never shares another bot's logins. Bots sign in with "
             "the website logins in Secrets. You can watch it live from the bot's Browser panel. Needs Node.js and Google Chrome."},
    {"key": "filesystem", "label": "Folder on this Mac", "name": "Files", "kind": "stdio",
     "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/Users/you/Documents/shared"],
     "secret_hint": "", "note": "Lets bots read and write one folder. Change the last argument to the folder. Needs Node.js."},
    {"key": "custom-stdio", "label": "Custom (command)", "name": "", "kind": "stdio", "command": "", "args": [],
     "secret_hint": "Optional. Use ${SECRET} in an env value to pass it.", "note": "Any MCP server you start with a command."},
    {"key": "custom-http", "label": "Custom (URL)", "name": "", "kind": "http", "url": "", "headers": {},
     "secret_hint": "Optional. Use ${SECRET} in a header value, e.g. Authorization: Bearer ${SECRET}.",
     "note": "Any MCP server reachable over HTTP (streamable HTTP)."},
]


# A single manager for the server process.
manager = ConnectorManager()
