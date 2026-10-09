"""FastAPI server: REST + SSE for the web UI (and any future native client), plus the scheduler.

The UI has no notion of sessions. It shows bots (one DM each) and group chats. Session-level
events from the agent are fanned out to channels: 'bot:<id>' (a bot's DM plus its delegated and
routine work), 'group:<id>' (every member's group transcript), and 'sidebar' (status changes).
"""

import asyncio
import contextlib
import hmac
import json
import logging
import os
import socket
from collections import Counter
from datetime import datetime
from pathlib import Path

from croniter import croniter
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import config, tls, tools
from .browser_host import find_own_chrome, host as browser_host, screencast
from .connectors import PRESETS, SECRET_PLACEHOLDER, manager as connectors
from .vault import SecretError, normalize_domain, vault
from .agent import Agent
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("openbot.server")

STATIC = Path(__file__).parent / "static"

if config.migrate_legacy_db():
    log.info("moved %s to %s (app renamed to Open Bot)", config.LEGACY_DB_NAME, config.DB_PATH.name)
store = Store(config.DB_PATH)
subscribers: dict[str, set[asyncio.Queue]] = {}
main_loop: asyncio.AbstractEventLoop | None = None
_session_meta_cache: dict[str, tuple] = {}

SIDEBAR_EVENTS = {"status", "pending", "pending_resolved", "group_message"}


def _session_meta(session_id: str) -> tuple | None:
    meta = _session_meta_cache.get(session_id)
    if meta is None:
        s = store.get_session(session_id)
        if not s:
            return None
        bot = store.get_bot(s["bot_id"])
        meta = (s["bot_id"], bot["name"] if bot else "", s["origin"], s["group_id"])
        _session_meta_cache[session_id] = meta
    return meta


# ---- where an approval shows up -------------------------------------------------------
# A bot that a teammate asked for something (a delegation) may stop for the user's approval.
# The card shows in that bot's own chat AND in every chat up the chain of requests, so it's
# where the user asked for the work (e.g. Commander's chat, or the group), not only in Scout's.
def _place(s: dict) -> str:
    return f"group:{s['group_id']}" if s["origin"] == "group" and s.get("group_id") else f"bot:{s['bot_id']}"


def _approval_chain(session_id: str) -> list[dict]:
    """The session and its ancestors (parent_session links), nearest first."""
    chain, seen = [], set()
    s = store.get_session(session_id)
    while s and s["id"] not in seen and len(chain) < 10:
        chain.append(s)
        seen.add(s["id"])
        s = store.get_session(s["parent_session"]) if s.get("parent_session") else None
    return chain


def _approval_places(session_id: str) -> list[str]:
    places = []
    for s in _approval_chain(session_id):
        if _place(s) not in places:
            places.append(_place(s))
    return places


def _enrich_pending(p: dict) -> dict:
    """Who is asking, for whom, and where the user asked: what an approval card needs."""
    chain = _approval_chain(p["session_id"])
    if not chain:
        return p
    own = chain[0]
    bot = store.get_bot(own["bot_id"]) or {}
    root = chain[-1]
    requester = store.get_bot(chain[1]["bot_id"]) if len(chain) > 1 else None
    return {**p, "bot": bot.get("name", ""), "bot_id": own["bot_id"], "origin": own["origin"],
            "requested_by": requester["name"] if requester else None,
            "task": own["title"] if own["origin"] in ("delegation", "routine") else None,
            "home": _place(root), "places": _approval_places(p["session_id"]),
            "summary": tools.describe_call(p["tool_name"], p["tool_input"]) if p["kind"] == "approval" else p["reason"]}


def _pending_for(place: str) -> list[dict]:
    items = [_enrich_pending(p) for p in store.list_pending()]
    return sorted((p for p in items if place in p.get("places", ())), key=lambda p: p["created_at"])


def publish(key: str, event: dict) -> None:
    """Thread-safe fan-out from agent threads to SSE subscribers of every channel the event belongs to."""
    if main_loop is None:
        return
    targets = [(key, event)]
    if key.startswith("ses_"):
        meta = _session_meta(key)
        if meta:
            bot_id, bot_name, origin, group_id = meta
            tagged = {**event, "session_id": key, "bot_id": bot_id, "bot": bot_name, "origin": origin}
            own = f"group:{group_id}" if origin == "group" else f"bot:{bot_id}"
            if event.get("type") in ("pending", "pending_resolved"):
                # Approvals also go to every chat up the chain of requests (see _approval_places).
                if event.get("type") == "pending":
                    tagged["item"] = _enrich_pending(event["item"])
                for place in _approval_places(key) or [own]:
                    targets.append((place, {**tagged, "place": place}))
            else:
                targets.append((own, tagged))
    if event.get("type") in SIDEBAR_EVENTS:
        targets.append(("sidebar", {"type": "sidebar"}))
    for channel, ev in targets:
        for q in list(subscribers.get(channel, ())):
            main_loop.call_soon_threadsafe(q.put_nowait, ev)


agent = Agent(store, publish)

DEFAULT_ROLE = "Chief of staff: takes requests from the user, does general work, and delegates to specialist teammates when one fits better."


DEFAULT_MAIN_NAME = "Chief"  # fresh installs only; rename it in the UI


def ensure_main_bot() -> dict:
    """Guarantee exactly one main bot, and bring every template-built prompt up to date.

    Bots are identified by id, never by name, so renaming (including the main bot) is safe.
    """
    main = store.get_main_bot()
    if not main:
        bots = store.list_bots()
        if bots:
            store.set_main_bot(bots[0]["id"])
        else:
            bot = store.create_bot(DEFAULT_MAIN_NAME, "placeholder", role=DEFAULT_ROLE)
            store.set_main_bot(bot["id"])
        main = store.get_main_bot()
    if not main.get("role"):
        store.set_bot_role(main["id"], DEFAULT_ROLE)
    for bot in store.list_bots():
        agent.refresh_prompt(bot)  # no-op unless the template, name, or role changed
    return store.get_main_bot()


async def scheduler_loop() -> None:
    while True:
        try:
            for routine in store.due_routines(datetime.now().isoformat(timespec="seconds")):
                session = agent.fire_routine(routine)
                log.info("routine %s fired -> session %s", routine["name"], session["id"])
                asyncio.get_running_loop().run_in_executor(None, agent.run, session["id"])
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        await asyncio.sleep(config.SCHEDULER_TICK_SECONDS)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()
    if (n := store.reset_stale_running()):
        log.info("reset %d conversation(s) left 'running' by the previous process", n)
    ensure_main_bot()
    task = asyncio.create_task(scheduler_loop())
    yield
    task.cancel()
    browser_host.stop_all()


app = FastAPI(title="Open Bot", lifespan=lifespan)


class TokenGate:
    """Requests from this Mac pass; anything else (the iPhone app on the LAN) must send
    `Authorization: Bearer <access token>`. Plain ASGI so SSE streams aren't wrapped.
    A reverse proxy/tunnel on this machine would make all traffic look like loopback."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            client = scope.get("client")
            if not config.is_loopback(client[0] if client else None):
                auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
                token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
                if not token or not hmac.compare_digest(token.encode(), config.access_token().encode()):
                    await JSONResponse({"detail": "Missing or invalid access token"}, status_code=401)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(TokenGate)


def _lan_addresses() -> list[str]:
    """This Mac's LAN address(es), for pairing. The UDP connect sends no packets."""
    addrs = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1: never routed, just picks the outbound interface
            addrs.append(s.getsockname()[0])
    except OSError:
        pass
    return [a for a in addrs if not a.startswith("127.")]


# ---- schemas ------------------------------------------------------------------
class BotIn(BaseModel):
    name: str
    role: str = ""
    model: str | None = None          # None or "" = the default model
    system_prompt: str | None = None  # full override; normally built from the template + role
    autonomy: str = "supervised"


class BotPatch(BaseModel):
    name: str | None = None
    role: str | None = None
    model: str | None = None          # "" resets to the default model
    autonomy: str | None = None
    is_main: bool | None = None
    mac_control: bool | None = None   # may operate this Mac (apps + screen control)


class MessageIn(BaseModel):
    text: str


class GroupIn(BaseModel):
    name: str
    bot_ids: list[str]


class DecisionIn(BaseModel):
    decision: str  # approve | deny


class AnswerIn(BaseModel):
    text: str


class RoutineIn(BaseModel):
    bot_id: str
    name: str
    cron: str
    prompt: str


class EnabledIn(BaseModel):
    enabled: bool


def _bot_or_404(bot_id: str) -> dict:
    bot = store.get_bot(bot_id)
    if not bot:
        raise HTTPException(404, "No such bot")
    return bot


def _group_or_404(group_id: str) -> dict:
    group = store.get_group(group_id)
    if not group:
        raise HTTPException(404, "No such group")
    return group


def _public_bot(bot: dict) -> dict:
    out = {k: v for k, v in bot.items() if k != "system_prompt"}
    out["effective_model"] = config.bot_model(bot)  # its own model, or the default
    return out


# ---- basics ---------------------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "model": config.MODEL, "default_model": config.MODEL,
            "has_credentials": config.has_credentials(), "auth_mode": config.AUTH_MODE,
            "auth_problem": config.AUTH_PROBLEM}


@app.get("/api/pairing")
def pairing(request: Request):
    """What the iPhone app needs to connect. Only answers requests from this Mac."""
    if not config.is_loopback(request.client.host if request.client else None):
        raise HTTPException(403, "Pairing info is only available on this Mac")
    lan = config.lan_mode()
    return {"token": config.access_token(), "port": config.TLS_PORT, "lan_enabled": lan,
            "urls": [f"https://{a}:{config.TLS_PORT}" for a in _lan_addresses()] if lan else [],
            "cert_sha256": tls.fingerprint() if lan else None}


@app.get("/api/models")
def models():
    """Models a bot can use. `default` is what bots without their own model run on."""
    return {"default": config.MODEL,
            "models": [{k: m[k] for k in ("id", "label", "note")} for m in config.MODELS]}


@app.post("/api/preflight")
async def preflight():
    """One-shot auth check: makes a tiny real API call and reports whether it authenticated."""
    return await asyncio.get_running_loop().run_in_executor(None, agent.preflight)


@app.get("/api/sidebar")
def sidebar():
    """Everything the sidebar shows: bots (main first) and groups, with busy/needs-you badges."""
    bot_pending, group_pending = Counter(), Counter()
    needs_you = [_enrich_pending(p) for p in store.list_pending()]
    for p in needs_you:  # a badge on every chat where the card shows
        for place in p.get("places", ()):
            kind, pid = place.split(":", 1)
            (group_pending if kind == "group" else bot_pending)[pid] += 1
    bot_busy, group_busy = set(), set()
    for s in store.busy_sessions():
        if s["status"] == "running":
            (group_busy if s["origin"] == "group" else bot_busy).add(s["group_id"] or s["bot_id"])
    bots = []
    for b in store.list_bots():
        dm = store.get_dm(b["id"])
        bots.append({**_public_bot(b), "pending": bot_pending[b["id"]], "busy": b["id"] in bot_busy,
                     "routines": sum(1 for r in store.list_routines(b["id"]) if r["enabled"]),
                     "last": (store.last_assistant_text(dm["id"]) if dm else "")[:160]})
    groups = []
    for g in store.list_groups():
        members = store.group_members(g["id"])
        last = store.last_group_entry(g["id"])
        groups.append({**g, "members": [m["name"] for m in members],
                       "last": (last["text"] if last["speaker"] == "system" else f"{last['speaker']}: {last['text']}")[:160]
                               if last else "",
                       "pending": group_pending[g["id"]], "busy": g["id"] in group_busy})
    return {"bots": bots, "groups": groups,
            "needs_you": [{k: p.get(k) for k in ("id", "kind", "bot", "bot_id", "requested_by", "summary", "home", "created_at")}
                          for p in needs_you]}


@app.get("/api/events")
async def events(channel: str):
    """SSE stream for one channel: 'bot:<id>', 'group:<id>', or 'sidebar'."""
    q: asyncio.Queue = asyncio.Queue()
    subscribers.setdefault(channel, set()).add(q)

    async def gen():
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=20)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            subscribers.get(channel, set()).discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---- operating this Mac --------------------------------------------------------------
@app.get("/api/mac")
def mac_status():
    """Whether the server process may see the screen and click/type (macOS privacy settings)."""
    from . import macos
    perms = macos.permissions()
    return {**perms, "process": _responsible_app()}


def _responsible_app() -> str:
    """Which app macOS asks about: the Mac app if it started us, else the terminal."""
    term = os.environ.get("TERM_PROGRAM", "")
    if os.environ.get("OPENBOT_LAUNCHED_BY") == "app":
        return "Open Bot"
    return {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code"}.get(term, term or "the app that started the server")


@app.get("/api/bots/{bot_id}/screen")
def bot_screen(bot_id: str):
    """The bot's most recent screenshot of this Mac (JPEG, base64), for the side panel."""
    _bot_or_404(bot_id)
    shot = agent.last_screen.get(bot_id)
    return {"jpeg": shot[0], "at": shot[1]} if shot else {"jpeg": None, "at": None}


# ---- live browser view ------------------------------------------------------------
def _bot_browser(bot_id: str) -> str | None:
    """The DevTools endpoint of the bot's browser, if one is running: the headless Chrome Open Bot
    started for its Browser connector, else a Chrome the bot started itself in its own folder."""
    bot_dir = config.DATA_DIR / "bots" / bot_id
    return browser_host.endpoint(bot_dir / "browser") or find_own_chrome(bot_dir)


@app.get("/api/bots/{bot_id}/browser")
def bot_browser(bot_id: str):
    _bot_or_404(bot_id)
    return {"running": _bot_browser(bot_id) is not None}


@app.get("/api/bots/{bot_id}/browser/stream")
async def bot_browser_stream(bot_id: str):
    """SSE: the bot's browser as JPEG frames ({"url","title","jpeg"}), plus {"state": ...} notes.
    Waits for the browser to start if the bot hasn't opened it yet. View-only."""
    _bot_or_404(bot_id)

    async def gen():
        stop = asyncio.Event()
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                endpoint = _bot_browser(bot_id)
                if not endpoint:
                    yield f"data: {json.dumps({'state': 'closed'})}\n\n"
                    await asyncio.sleep(2)
                    continue
                yield f"data: {json.dumps({'state': 'open'})}\n\n"
                async for frame in screencast(endpoint, stop):
                    yield f"data: {json.dumps(frame)}\n\n"
                await asyncio.sleep(1)  # browser went away; look again
        finally:
            stop.set()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---- bots -----------------------------------------------------------------------
@app.get("/api/bots")
def list_bots():
    return [_public_bot(b) for b in store.list_bots()]


@app.post("/api/bots")
def create_bot(body: BotIn):
    if body.autonomy not in ("supervised", "autonomous"):
        raise HTTPException(400, "autonomy must be 'supervised' or 'autonomous'")
    try:
        name = config.validate_bot_name(body.name)
        model = config.validate_model(body.model)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if store.get_bot_by_name(name):
        raise HTTPException(409, "A bot with that name exists")
    bot = store.create_bot(name, "placeholder", body.autonomy, role=body.role.strip(), model=model)
    if body.system_prompt:
        store.set_bot_prompt(bot["id"], body.system_prompt, custom=True)
    else:
        agent.refresh_prompt(store.get_bot(bot["id"]))
    publish("sidebar", {"type": "sidebar"})
    return _public_bot(store.get_bot(bot["id"]))


@app.patch("/api/bots/{bot_id}")
def patch_bot(bot_id: str, body: BotPatch, request: Request):
    """Rename a bot (including the main one), change its role, model or autonomy, or make it main.

    Switching model costs one prompt-cache miss. Earlier thinking blocks from the old model are
    simply ignored by the new one (not an error), so the conversation carries on."""
    _bot_or_404(bot_id)
    if body.model is not None:
        try:
            store.set_bot_model(bot_id, config.validate_model(body.model))
        except ValueError as e:
            raise HTTPException(400, str(e))
    if body.autonomy is not None:
        if body.autonomy not in ("supervised", "autonomous"):
            raise HTTPException(400, "autonomy must be 'supervised' or 'autonomous'")
        store.set_bot_autonomy(bot_id, body.autonomy)
    if body.name is not None or body.role is not None:
        try:
            agent.update_bot(bot_id, name=body.name, role=body.role)
        except ValueError as e:
            raise HTTPException(409 if "already exists" in str(e) else 400, str(e))
        _session_meta_cache.clear()  # SSE events carry the bot's display name
    if body.mac_control is not None:
        # Letting a bot drive this Mac is a this-Mac-only decision; turning it off works anywhere.
        if body.mac_control:
            _this_mac_only(request, "Letting a bot operate this Mac can only be turned on from the Mac itself")
        store.set_bot_mac_control(bot_id, body.mac_control)
    if body.is_main:
        store.set_main_bot(bot_id)
    publish("sidebar", {"type": "sidebar"})
    return _public_bot(store.get_bot(bot_id))


@app.get("/api/bots/{bot_id}/dm")
def get_dm(bot_id: str):
    """A bot's page: its DM transcript, open approvals from any of its non-group work, its
    activity (teammate requests, routine runs, older chats), and its routines."""
    bot = _bot_or_404(bot_id)
    dm = store.get_or_create_dm(bot_id)
    return {
        "bot": _public_bot(bot),
        "session": dm,
        "messages": store.get_messages(dm["id"]),
        "pending": _pending_for(f"bot:{bot_id}"),  # its own, plus teammates' on work it asked for
        "activity": store.bot_activity(bot_id),
        "routines": store.list_routines(bot_id),
    }


@app.post("/api/bots/{bot_id}/messages")
async def send_dm(bot_id: str, body: MessageIn):
    _bot_or_404(bot_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Empty message")
    dm = store.get_or_create_dm(bot_id)
    if dm["status"] == "awaiting_user":
        questions = [p for p in store.list_pending(dm["id"]) if p["kind"] == "question"]
        if questions:  # replying while the bot asked something answers the question
            asyncio.get_running_loop().run_in_executor(None, agent.resolve, questions[0]["id"], "answer", text)
            return {"ok": True, "answered": questions[0]["id"]}
    agent.deliver(dm["id"], text)  # queued until the bot is free; never refused
    return {"ok": True}


# ---- groups ---------------------------------------------------------------------
@app.get("/api/groups")
def list_groups():
    return store.list_groups()


@app.post("/api/groups")
def create_group(body: GroupIn):
    name = body.name.strip()
    bot_ids = list(dict.fromkeys(body.bot_ids))
    if not name:
        raise HTTPException(400, "Name is required")
    if len(bot_ids) < 2:
        raise HTTPException(400, "Pick at least two bots")
    for bid in bot_ids:
        _bot_or_404(bid)
    group = agent.create_group(name, bot_ids)
    publish("sidebar", {"type": "sidebar"})
    return group


@app.get("/api/groups/{group_id}")
def get_group(group_id: str):
    group = _group_or_404(group_id)
    members = store.group_members(group_id)
    return {
        "group": group,
        "members": [{"id": m["id"], "name": m["name"], "role": m["role"], "status": m["status"],
                     "model": config.bot_model(m), "lead": m["id"] == group["lead_bot_id"]} for m in members],
        "log": store.get_group_log(group_id),
        "pending": _pending_for(f"group:{group_id}"),
    }


@app.post("/api/groups/{group_id}/messages")
def send_group(group_id: str, body: MessageIn):
    _group_or_404(group_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Empty message")
    return agent.post_to_group(group_id, text)


# ---- internal threads (read-only; shown when an activity card is expanded) -----------
@app.get("/api/sessions/{session_id}")
def get_session(session_id: str):
    session = store.get_session(session_id)
    if not session:
        raise HTTPException(404, "No such conversation")
    return {"session": session, "messages": store.get_messages(session_id), "pending": store.list_pending(session_id)}


# ---- approvals and questions ------------------------------------------------------
@app.get("/api/pending")
def list_all_pending():
    return store.list_pending()


@app.post("/api/pending/{pending_id}")
async def decide(pending_id: str, body: DecisionIn):
    if body.decision not in ("approve", "deny"):
        raise HTTPException(400, "decision must be 'approve' or 'deny'")
    item = store.get_pending(pending_id)
    if not item or item["status"] != "pending":
        raise HTTPException(404, "No such open approval")
    if item["kind"] != "approval":
        raise HTTPException(400, "This item is a question; answer it instead")
    asyncio.get_running_loop().run_in_executor(None, agent.resolve, pending_id, body.decision, None)
    return {"ok": True}


@app.post("/api/pending/{pending_id}/answer")
async def answer(pending_id: str, body: AnswerIn):
    item = store.get_pending(pending_id)
    if not item or item["status"] != "pending" or item["kind"] != "question":
        raise HTTPException(404, "No such open question")
    asyncio.get_running_loop().run_in_executor(None, agent.resolve, pending_id, "answer", body.text)
    return {"ok": True}


# ---- connectors (MCP) -----------------------------------------------------------
MASK = "••••"


def _this_mac_only(request: Request, message: str = "Connectors can only be added or changed on the Mac that runs Open Bot") -> None:
    """Adding or changing a connector configures a command the server will run, so only this Mac
    may do it, never a remote client, even one with the access token."""
    if not config.is_loopback(request.client.host if request.client else None):
        raise HTTPException(403, message)


def _mask_values(d: dict) -> dict:
    # A value written as a ${SECRET} template holds no secret itself; any other value might.
    return {k: (v if SECRET_PLACEHOLDER in str(v) else MASK) for k, v in (d or {}).items()}


def _public_connector(c: dict) -> dict:
    return {"id": c["id"], "name": c["name"], "kind": c["kind"], "url": c["url"], "command": c["command"],
            "args": c["args"], "env": _mask_values(c["env"]), "headers": _mask_values(c["headers"]),
            "secret_set": bool(c["secret"]), "secret_command": c["secret_command"], "browser": bool(c.get("browser")),
            "enabled": bool(c["enabled"]),
            "bot_ids": store.connector_bot_ids(c["id"]), "status": connectors.status(c["id"])}


class ConnectorIn(BaseModel):
    name: str | None = None
    kind: str | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    secret: str | None = None          # None = keep, "" = clear
    secret_command: str | None = None
    browser: bool | None = None
    enabled: bool | None = None
    bot_ids: list[str] | None = None


def _validate_connector(fields: dict, existing: dict | None = None) -> dict:
    merged = {**(existing or {}), **{k: v for k, v in fields.items() if v is not None}}
    name = (merged.get("name") or "").strip()
    if not name or len(name) > 40:
        raise HTTPException(400, "Give the connector a name (up to 40 characters)")
    from .connectors import slug
    others = [c for c in store.list_connectors() if not existing or c["id"] != existing["id"]]
    if any(slug(c["name"], 20).lower() == slug(name, 20).lower() for c in others):
        raise HTTPException(409, "Another connector already uses that name")
    if merged.get("kind") not in ("stdio", "http"):
        raise HTTPException(400, "kind must be 'stdio' (a command) or 'http' (a URL)")
    if merged["kind"] == "http" and not str(merged.get("url") or "").startswith(("http://", "https://")):
        raise HTTPException(400, "Give the connector's URL (http:// or https://)")
    if merged["kind"] == "stdio" and not (merged.get("command") or "").strip():
        raise HTTPException(400, "Give the command that starts the connector")
    fields["name"] = name
    return fields


def _keep_masked(new: dict | None, old: dict) -> dict | None:
    """A client sends masked values back unchanged; keep the stored value for those keys."""
    if new is None:
        return None
    return {k: (old.get(k, "") if v == MASK else v) for k, v in new.items()}


@app.get("/api/connector-presets")
def connector_presets():
    return PRESETS


@app.get("/api/connectors")
def list_connectors():
    return [_public_connector(c) for c in store.list_connectors()]


@app.post("/api/connectors")
def create_connector(body: ConnectorIn, request: Request):
    _this_mac_only(request)
    fields = _validate_connector(body.model_dump())
    c = store.create_connector(fields)
    if body.bot_ids is not None:
        store.set_connector_bots(c["id"], [b for b in body.bot_ids if store.get_bot(b)])
    return _public_connector(store.get_connector(c["id"]))


@app.patch("/api/connectors/{connector_id}")
def update_connector(connector_id: str, body: ConnectorIn, request: Request):
    c = store.get_connector(connector_id)
    if not c:
        raise HTTPException(404, "No such connector")
    changes = body.model_dump(exclude_unset=True)
    bot_ids = changes.pop("bot_ids", None)
    if changes:  # changing how a connector runs: this Mac only
        _this_mac_only(request)
        for key in ("env", "headers"):
            if key in changes:
                changes[key] = _keep_masked(changes[key], c[key]) or {}
        if changes.get("secret", "") is None:
            changes.pop("secret")  # None means keep the stored secret
        elif "secret" in changes:
            changes["secret"] = changes["secret"] or None
        _validate_connector(changes, c)
        store.update_connector(connector_id, changes)
        connectors.close(connector_id)  # reconnect with the new settings on next use
    if bot_ids is not None:  # choosing which bots use it is allowed from the apps too
        store.set_connector_bots(connector_id, [b for b in bot_ids if store.get_bot(b)])
    return _public_connector(store.get_connector(connector_id))


@app.delete("/api/connectors/{connector_id}")
def delete_connector(connector_id: str, request: Request):
    _this_mac_only(request)
    connectors.close(connector_id)
    store.delete_connector(connector_id)
    return {"ok": True}


@app.post("/api/connectors/{connector_id}/test")
async def test_connector(connector_id: str, request: Request):
    _this_mac_only(request)
    c = store.get_connector(connector_id)
    if not c:
        raise HTTPException(404, "No such connector")
    try:
        tools_ = await asyncio.get_running_loop().run_in_executor(None, connectors.ensure, c)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), "tools": []}
    return {"ok": True, "error": None,
            "tools": [{"name": t.name, "wire": t.wire, "read_only": t.read_only, "description": t.description[:200]}
                      for t in sorted(tools_, key=lambda t: t.name)]}


# ---- secrets -------------------------------------------------------------------
# Values go into the Keychain and never come back out through the API. Every change, granting a
# bot included, is this-Mac-only: whoever can grant a secret and approve a command can read it.

class SecretIn(BaseModel):
    name: str | None = None
    description: str | None = None
    username: str | None = None
    domains: list[str] | None = None   # websites a login may be typed into; [] = a key for commands
    value: str | None = None           # None = keep. The password for a login.
    bot_ids: list[str] | None = None


def _secrets_mac_only(request: Request) -> None:
    """Secrets can be changed on this Mac, or from a paired app over HTTPS (LAN mode only serves
    HTTPS off this Mac, so a password typed on the iPhone is encrypted in transit)."""
    if request.url.scheme == "https":
        return
    if not config.is_loopback(request.client.host if request.client else None):
        raise HTTPException(403, "Secrets can only be changed on this Mac or over an encrypted (HTTPS) connection")


def _public_secret(s: dict) -> dict:
    try:
        value_set = vault.get(s["id"]) is not None
    except SecretError:
        value_set = False
    return {"id": s["id"], "name": s["name"], "description": s["description"], "username": s["username"],
            "domains": s["domains"], "value_set": value_set,
            "bot_ids": store.secret_bot_ids(s["id"]), "created_at": s["created_at"], "updated_at": s["updated_at"]}


def _secret_name(name: str, existing_id: str | None = None) -> str:
    try:
        name = config.validate_secret_name(name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    other = store.get_secret_by_name(name)
    if other and other["id"] != existing_id:
        raise HTTPException(409, f"There is already a secret named {name}")
    return name


def _secret_domains(domains: list[str]) -> list[str]:
    try:
        return list(dict.fromkeys(normalize_domain(d) for d in domains if d.strip()))[:20]
    except ValueError as e:
        raise HTTPException(400, str(e))


def _secret_value(value: str) -> str:
    if not value:
        raise HTTPException(400, "Give the secret's value")
    if len(value) > config.SECRET_VALUE_MAX or "\x00" in value:
        raise HTTPException(400, f"The value must be text up to {config.SECRET_VALUE_MAX} characters")
    return value


def _save_value(secret_id: str, value: str) -> None:
    try:
        vault.set(secret_id, value)
    except SecretError as e:
        raise HTTPException(500, str(e))


@app.get("/api/secrets")
def list_secrets():
    return {"backend": vault.backend.name, "secrets": [_public_secret(s) for s in store.list_secrets()]}


@app.post("/api/secrets")
def create_secret(body: SecretIn, request: Request):
    _secrets_mac_only(request)
    name = _secret_name(body.name or "")
    value = _secret_value(body.value or "")
    s = store.create_secret(name, (body.description or "").strip()[:300], (body.username or "").strip()[:200],
                            _secret_domains(body.domains or []))
    try:
        _save_value(s["id"], value)
    except HTTPException:
        store.delete_secret(s["id"])
        raise
    if body.bot_ids is not None:
        store.set_secret_bots(s["id"], [b for b in body.bot_ids if store.get_bot(b)])
    return _public_secret(store.get_secret(s["id"]))


@app.patch("/api/secrets/{secret_id}")
def update_secret(secret_id: str, body: SecretIn, request: Request):
    _secrets_mac_only(request)
    s = store.get_secret(secret_id)
    if not s:
        raise HTTPException(404, "No such secret")
    changes = {}
    if body.name is not None:
        changes["name"] = _secret_name(body.name, secret_id)
    if body.description is not None:
        changes["description"] = body.description.strip()[:300]
    if body.username is not None:
        changes["username"] = body.username.strip()[:200]
    if body.domains is not None:
        changes["domains"] = _secret_domains(body.domains)
    if body.value is not None:
        _save_value(secret_id, _secret_value(body.value))
    store.update_secret(secret_id, changes)
    if body.bot_ids is not None:
        store.set_secret_bots(secret_id, [b for b in body.bot_ids if store.get_bot(b)])
    return _public_secret(store.get_secret(secret_id))


@app.delete("/api/secrets/{secret_id}")
def delete_secret(secret_id: str, request: Request):
    _secrets_mac_only(request)
    if not store.get_secret(secret_id):
        raise HTTPException(404, "No such secret")
    try:
        vault.delete(secret_id)
    except SecretError as e:
        raise HTTPException(500, str(e))
    store.delete_secret(secret_id)
    return {"ok": True}


@app.get("/api/bots/{bot_id}/connectors")
def bot_connectors(bot_id: str):
    _bot_or_404(bot_id)
    return [_public_connector(c) for c in store.bot_connectors(bot_id, enabled_only=False)]


# ---- memory (read and edit what bots remember) -------------------------------------
MEMORY_MAX_BYTES = 200_000


class MemoryWrite(BaseModel):
    path: str
    content: str


def _memory_root(scope: str) -> Path:
    """'team' or an existing bot id. Never a path: a path-shaped scope would be a traversal vector."""
    if scope == "team":
        return config.team_memory_dir()
    if not store.get_bot(scope):
        raise HTTPException(404, "No such bot")
    return config.bot_dirs(scope)["memories"]


def _memory_path(scope: str, path: str) -> tuple[Path, Path]:
    root = _memory_root(scope)
    if (path or "").strip().startswith("/"):
        raise HTTPException(400, "Use a path relative to this memory, like notes.md")
    rel = (path or "").strip().strip("/")
    if not rel or rel.startswith("."):
        raise HTTPException(400, "Give a file path like notes.md")
    if scope != "team" and tools._team_rel(rel) is not None:
        raise HTTPException(400, "'team' is reserved for team memory")
    try:
        return root, tools._confine(rel, root)
    except tools.ToolError:
        raise HTTPException(400, "Path is outside this memory")


@app.get("/api/memory/{scope}")
def list_memory(scope: str):
    root = _memory_root(scope)
    files = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and not any(part.startswith(".") for part in rel.parts):
            st = p.stat()
            files.append({"path": str(rel), "size": st.st_size,
                          "updated_at": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")})
    return {"scope": scope, "files": files}


@app.get("/api/memory/{scope}/file")
def read_memory(scope: str, path: str):
    _, p = _memory_path(scope, path)
    if not p.is_file():
        raise HTTPException(404, "No such note")
    try:
        return {"path": path, "content": p.read_bytes()[:MEMORY_MAX_BYTES].decode("utf-8")}
    except UnicodeDecodeError:
        raise HTTPException(415, "Not a text file")


@app.put("/api/memory/{scope}/file")
def write_memory(scope: str, body: MemoryWrite):
    root, p = _memory_path(scope, body.path)
    data = body.content.encode("utf-8")
    if len(data) > MEMORY_MAX_BYTES:
        raise HTTPException(413, f"Notes are limited to {MEMORY_MAX_BYTES // 1000} KB")
    with tools.root_lock(root):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return {"ok": True, "path": str(p.relative_to(root.resolve()))}


@app.delete("/api/memory/{scope}/file")
def delete_memory(scope: str, path: str):
    root, p = _memory_path(scope, path)
    if not p.is_file():
        raise HTTPException(404, "No such note")
    with tools.root_lock(root):
        p.unlink()
    return {"ok": True}


# ---- routines ---------------------------------------------------------------------
@app.get("/api/routines")
def list_routines(bot_id: str | None = None):
    return store.list_routines(bot_id)


@app.post("/api/routines")
def create_routine(body: RoutineIn):
    _bot_or_404(body.bot_id)
    if not croniter.is_valid(body.cron):
        raise HTTPException(400, "Invalid cron expression")
    next_run = croniter(body.cron, datetime.now()).get_next(datetime).isoformat(timespec="seconds")
    return store.create_routine(body.bot_id, body.name, body.cron, body.prompt, next_run)


@app.post("/api/routines/{routine_id}/run")
async def run_routine_now(routine_id: str):
    routine = store.get_routine(routine_id)
    if not routine:
        raise HTTPException(404, "No such routine")
    session = agent.fire_routine(routine)
    asyncio.get_running_loop().run_in_executor(None, agent.run, session["id"])
    return session


@app.patch("/api/routines/{routine_id}")
def set_routine_enabled(routine_id: str, body: EnabledIn):
    if not store.get_routine(routine_id):
        raise HTTPException(404, "No such routine")
    store.set_routine_enabled(routine_id, body.enabled)
    return store.get_routine(routine_id)


@app.delete("/api/routines/{routine_id}")
def delete_routine(routine_id: str):
    store.delete_routine(routine_id)
    return {"ok": True}
