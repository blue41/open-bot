"""SQLite persistence. Transcripts are append-only lists of raw API content blocks."""

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    system_prompt TEXT NOT NULL,
    autonomy TEXT NOT NULL DEFAULT 'supervised',
    created_at TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    is_main INTEGER NOT NULL DEFAULT 0,
    prompt_custom INTEGER NOT NULL DEFAULT 0,  -- 1 = hand-written prompt; never regenerate it
    model TEXT,                                -- NULL = use the default model (config.MODEL)
    mac_control INTEGER NOT NULL DEFAULT 0     -- 1 = may operate this Mac (mac tool + screen control)
);
-- A "session" is internal storage for one transcript. The UI never lists them: each bot has
-- exactly one 'dm', each group member has one 'group' session, and 'delegation' / 'routine' /
-- legacy 'chat' sessions show up as activity in the bot's DM.
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    origin TEXT NOT NULL,          -- 'dm' | 'group' | 'delegation' | 'routine' | 'chat' (legacy)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    parent_session TEXT,           -- the session that delegated this one, if any
    depth INTEGER NOT NULL DEFAULT 0,
    group_id TEXT                  -- set for origin='group'
);
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    lead_bot_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- What the group chat shows. Each member bot's own transcript lives in its group session.
CREATE TABLE IF NOT EXISTS group_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    speaker TEXT NOT NULL,         -- bot name, 'You', or 'system'
    bot_id TEXT,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- Messages waiting to be appended to a transcript at a safe point (see Agent.deliver).
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    text TEXT NOT NULL,
    trigger INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS pending (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    tool_use_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,            -- 'approval' | 'question'
    tool_name TEXT NOT NULL,
    tool_input TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,          -- 'pending' | 'approved' | 'denied' | 'answered'
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS staged_results (
    session_id TEXT NOT NULL,
    tool_use_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    content TEXT NOT NULL,
    is_error INTEGER NOT NULL DEFAULT 0,
    is_json INTEGER NOT NULL DEFAULT 0,        -- content is a JSON list of blocks (e.g. a screenshot)
    PRIMARY KEY (session_id, tool_use_id)
);
CREATE TABLE IF NOT EXISTS routines (
    id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cron TEXT NOT NULL,
    prompt TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run TEXT,
    last_run TEXT,
    created_at TEXT NOT NULL
);
-- MCP connectors. secret is stored here (data/ is gitignored) and never returned by the API.
CREATE TABLE IF NOT EXISTS connectors (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,              -- 'stdio' | 'http'
    url TEXT,
    command TEXT,
    args TEXT NOT NULL DEFAULT '[]',
    env TEXT NOT NULL DEFAULT '{}',
    headers TEXT NOT NULL DEFAULT '{}',
    secret TEXT,
    secret_command TEXT,
    browser INTEGER NOT NULL DEFAULT 0,  -- a web browser: one per bot, and can type saved logins
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_connectors (
    bot_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    PRIMARY KEY (bot_id, connector_id)
);
-- Secrets: names and grants only. Values live in the macOS Keychain (openbot/vault.py).
CREATE TABLE IF NOT EXISTS secrets (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,       -- also the env var name, e.g. GITHUB_TOKEN
    description TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',  -- for website logins; shown to bots (the value is the password)
    domains TEXT NOT NULL DEFAULT '[]', -- sites it may be typed into, e.g. ["github.com"]
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_secrets (
    bot_id TEXT NOT NULL,
    secret_id TEXT NOT NULL,
    PRIMARY KEY (bot_id, secret_id)
);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created."""
        secret_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(secrets)").fetchall()}
        if "username" not in secret_cols:
            self.conn.execute("ALTER TABLE secrets ADD COLUMN username TEXT NOT NULL DEFAULT ''")
        if "domains" not in secret_cols:
            self.conn.execute("ALTER TABLE secrets ADD COLUMN domains TEXT NOT NULL DEFAULT '[]'")
        con_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(connectors)").fetchall()}
        if "browser" not in con_cols:
            self.conn.execute("ALTER TABLE connectors ADD COLUMN browser INTEGER NOT NULL DEFAULT 0")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(sessions)").fetchall()}
        if "parent_session" not in cols:
            self.conn.execute("ALTER TABLE sessions ADD COLUMN parent_session TEXT")
        if "depth" not in cols:
            self.conn.execute("ALTER TABLE sessions ADD COLUMN depth INTEGER NOT NULL DEFAULT 0")
        if "group_id" not in cols:
            self.conn.execute("ALTER TABLE sessions ADD COLUMN group_id TEXT")
        bot_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(bots)").fetchall()}
        if "role" not in bot_cols:
            self.conn.execute("ALTER TABLE bots ADD COLUMN role TEXT NOT NULL DEFAULT ''")
        if "is_main" not in bot_cols:
            self.conn.execute("ALTER TABLE bots ADD COLUMN is_main INTEGER NOT NULL DEFAULT 0")
        if "prompt_custom" not in bot_cols:
            self.conn.execute("ALTER TABLE bots ADD COLUMN prompt_custom INTEGER NOT NULL DEFAULT 0")
        if "model" not in bot_cols:
            self.conn.execute("ALTER TABLE bots ADD COLUMN model TEXT")
        if "mac_control" not in bot_cols:
            self.conn.execute("ALTER TABLE bots ADD COLUMN mac_control INTEGER NOT NULL DEFAULT 0")
        staged_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(staged_results)").fetchall()}
        if "is_json" not in staged_cols:
            self.conn.execute("ALTER TABLE staged_results ADD COLUMN is_json INTEGER NOT NULL DEFAULT 0")

    # ---- helpers -----------------------------------------------------------
    def _rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def _row(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def _exec(self, sql: str, params: tuple = ()) -> None:
        with self.lock:
            self.conn.execute(sql, params)
            self.conn.commit()

    # ---- bots --------------------------------------------------------------
    def create_bot(self, name: str, system_prompt: str, autonomy: str = "supervised", role: str = "",
                   model: str | None = None) -> dict:
        bot = {
            "id": new_id("bot"),
            "name": name,
            "system_prompt": system_prompt,
            "autonomy": autonomy,
            "created_at": now_iso(),
            "role": role,
            "model": model,
        }
        self._exec(
            "INSERT INTO bots (id, name, system_prompt, autonomy, created_at, role, model) VALUES (?,?,?,?,?,?,?)",
            (bot["id"], name, system_prompt, autonomy, bot["created_at"], role, model),
        )
        return bot

    def set_bot_prompt(self, bot_id: str, system_prompt: str, custom: bool | None = None) -> None:
        if custom is None:
            self._exec("UPDATE bots SET system_prompt=? WHERE id=?", (system_prompt, bot_id))
        else:
            self._exec("UPDATE bots SET system_prompt=?, prompt_custom=? WHERE id=?",
                       (system_prompt, 1 if custom else 0, bot_id))

    def set_bot_name(self, bot_id: str, name: str) -> None:
        self._exec("UPDATE bots SET name=? WHERE id=?", (name, bot_id))

    def set_bot_model(self, bot_id: str, model: str | None) -> None:
        self._exec("UPDATE bots SET model=? WHERE id=?", (model, bot_id))

    def set_bot_role(self, bot_id: str, role: str) -> None:
        self._exec("UPDATE bots SET role=? WHERE id=?", (role, bot_id))

    def get_bot(self, bot_id: str) -> dict | None:
        return self._row("SELECT * FROM bots WHERE id=?", (bot_id,))

    def get_bot_by_name(self, name: str) -> dict | None:
        return self._row("SELECT * FROM bots WHERE name=?", (name,))

    def list_bots(self) -> list[dict]:
        return self._rows("SELECT * FROM bots ORDER BY is_main DESC, created_at")

    def get_main_bot(self) -> dict | None:
        return self._row("SELECT * FROM bots WHERE is_main=1 ORDER BY created_at LIMIT 1")

    def set_main_bot(self, bot_id: str) -> None:
        with self.lock:
            self.conn.execute("UPDATE bots SET is_main=0")
            self.conn.execute("UPDATE bots SET is_main=1 WHERE id=?", (bot_id,))
            self.conn.commit()

    def set_bot_mac_control(self, bot_id: str, on: bool) -> None:
        self._exec("UPDATE bots SET mac_control=? WHERE id=?", (1 if on else 0, bot_id))

    def set_bot_autonomy(self, bot_id: str, autonomy: str) -> None:
        self._exec("UPDATE bots SET autonomy=? WHERE id=?", (autonomy, bot_id))

    # ---- sessions ----------------------------------------------------------
    def create_session(
        self, bot_id: str, title: str, origin: str = "chat",
        parent_session: str | None = None, depth: int = 0, group_id: str | None = None,
    ) -> dict:
        ts = now_iso()
        session = {
            "id": new_id("ses"),
            "bot_id": bot_id,
            "title": title,
            "status": "idle",
            "origin": origin,
            "created_at": ts,
            "updated_at": ts,
            "parent_session": parent_session,
            "depth": depth,
            "group_id": group_id,
        }
        cols = ("id", "bot_id", "title", "status", "origin", "created_at", "updated_at",
                "parent_session", "depth", "group_id")
        self._exec(
            f"INSERT INTO sessions ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            tuple(session[k] for k in cols),
        )
        return session

    def get_session(self, session_id: str) -> dict | None:
        return self._row("SELECT * FROM sessions WHERE id=?", (session_id,))

    def list_sessions(self, bot_id: str | None = None) -> list[dict]:
        if bot_id:
            return self._rows("SELECT * FROM sessions WHERE bot_id=? ORDER BY updated_at DESC", (bot_id,))
        return self._rows("SELECT * FROM sessions ORDER BY updated_at DESC")

    def set_session_status(self, session_id: str, status: str) -> None:
        self._exec("UPDATE sessions SET status=?, updated_at=? WHERE id=?", (status, now_iso(), session_id))

    def reset_stale_running(self) -> int:
        """After a restart nothing is actually running; clear 'running' left by a killed process."""
        with self.lock:
            cur = self.conn.execute("UPDATE sessions SET status='idle' WHERE status='running'")
            self.conn.commit()
            return cur.rowcount

    def busy_sessions(self) -> list[dict]:
        return self._rows("SELECT * FROM sessions WHERE status IN ('running','awaiting_approval','awaiting_user')")

    def set_session_title(self, session_id: str, title: str) -> None:
        self._exec("UPDATE sessions SET title=? WHERE id=?", (title, session_id))

    def get_or_create_dm(self, bot_id: str) -> dict:
        """The bot's single direct-message thread. On first use, adopt its most recent legacy chat."""
        with self.lock:
            dm = self._row("SELECT * FROM sessions WHERE bot_id=? AND origin='dm' LIMIT 1", (bot_id,))
            if dm:
                return dm
            # Most recently active = newest message (timestamps only have 1s resolution).
            legacy = self._row(
                "SELECT s.* FROM sessions s WHERE s.bot_id=? AND s.origin='chat' "
                "ORDER BY COALESCE((SELECT MAX(m.id) FROM messages m WHERE m.session_id = s.id), 0) DESC, "
                "s.created_at DESC LIMIT 1", (bot_id,))
            if legacy:
                self._exec("UPDATE sessions SET origin='dm' WHERE id=?", (legacy["id"],))
                return self.get_session(legacy["id"])
            return self.create_session(bot_id, "Direct messages", origin="dm")

    def get_dm(self, bot_id: str) -> dict | None:
        """The bot's DM if it exists (doesn't create or adopt one)."""
        return self._row("SELECT * FROM sessions WHERE bot_id=? AND origin='dm' LIMIT 1", (bot_id,))

    def last_group_entry(self, group_id: str) -> dict | None:
        return self._row("SELECT * FROM group_log WHERE group_id=? ORDER BY id DESC LIMIT 1", (group_id,))

    def bot_activity(self, bot_id: str) -> list[dict]:
        """Work a bot did outside its DM: teammate requests, routine runs, and older chats."""
        rows = self._rows(
            "SELECT * FROM sessions WHERE bot_id=? AND origin IN ('delegation','routine','chat') ORDER BY created_at",
            (bot_id,))
        for r in rows:
            r["summary"] = self.last_assistant_text(r["id"])[:400]
        return rows

    def bot_session_ids(self, bot_id: str, include_groups: bool = False) -> list[str]:
        sql = "SELECT id FROM sessions WHERE bot_id=?" + ("" if include_groups else " AND origin!='group'")
        return [r["id"] for r in self._rows(sql, (bot_id,))]

    # ---- groups --------------------------------------------------------------
    def create_group(self, name: str, bot_ids: list[str], lead_bot_id: str) -> dict:
        group = {"id": new_id("grp"), "name": name, "lead_bot_id": lead_bot_id, "created_at": now_iso()}
        self._exec("INSERT INTO groups (id, name, lead_bot_id, created_at) VALUES (?,?,?,?)",
                   (group["id"], name, lead_bot_id, group["created_at"]))
        for bot_id in bot_ids:
            self.create_session(bot_id, f"Group: {name}", origin="group", group_id=group["id"])
        return group

    def bot_group_ids(self, bot_id: str) -> list[str]:
        return [r["group_id"] for r in self._rows(
            "SELECT DISTINCT group_id FROM sessions WHERE bot_id=? AND origin='group'", (bot_id,))]

    def get_group(self, group_id: str) -> dict | None:
        return self._row("SELECT * FROM groups WHERE id=?", (group_id,))

    def list_groups(self) -> list[dict]:
        return self._rows("SELECT * FROM groups ORDER BY created_at")

    def group_members(self, group_id: str) -> list[dict]:
        """One row per member: the bot's fields plus `session_id` and `status` of its group session."""
        return self._rows(
            "SELECT b.*, s.id AS session_id, s.status AS status FROM sessions s JOIN bots b ON b.id = s.bot_id "
            "WHERE s.group_id=? AND s.origin='group' ORDER BY s.created_at",
            (group_id,))

    def append_group_log(self, group_id: str, speaker: str, text: str, bot_id: str | None = None) -> dict:
        ts = now_iso()
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO group_log (group_id, speaker, bot_id, text, created_at) VALUES (?,?,?,?,?)",
                (group_id, speaker, bot_id, text, ts))
            self.conn.commit()
        return {"id": cur.lastrowid, "group_id": group_id, "speaker": speaker, "bot_id": bot_id, "text": text, "created_at": ts}

    def get_group_log(self, group_id: str) -> list[dict]:
        return self._rows("SELECT * FROM group_log WHERE group_id=? ORDER BY id", (group_id,))

    # ---- inbox ---------------------------------------------------------------
    def enqueue_inbox(self, session_id: str, text: str, trigger: bool = True) -> None:
        self._exec("INSERT INTO inbox (session_id, text, trigger, created_at) VALUES (?,?,?,?)",
                   (session_id, text, 1 if trigger else 0, now_iso()))

    def drain_inbox(self, session_id: str) -> list[dict]:
        with self.lock:
            rows = self._rows("SELECT * FROM inbox WHERE session_id=? ORDER BY id", (session_id,))
            self.conn.execute("DELETE FROM inbox WHERE session_id=?", (session_id,))
            self.conn.commit()
        return rows

    def inbox_has_trigger(self, session_id: str) -> bool:
        return self._row("SELECT 1 FROM inbox WHERE session_id=? AND trigger=1 LIMIT 1", (session_id,)) is not None

    # ---- messages (append-only) --------------------------------------------
    def append_message(self, session_id: str, role: str, content: Any) -> dict:
        ts = now_iso()
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO messages (session_id, role, content, created_at) VALUES (?,?,?,?)",
                (session_id, role, json.dumps(content), ts),
            )
            self.conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (ts, session_id))
            self.conn.commit()
            msg_id = cur.lastrowid
        return {"id": msg_id, "session_id": session_id, "role": role, "content": content, "created_at": ts}

    def get_messages(self, session_id: str) -> list[dict]:
        rows = self._rows("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,))
        for r in rows:
            r["content"] = json.loads(r["content"])
        return rows

    def api_messages(self, session_id: str) -> list[dict]:
        """Transcript in the exact shape the Messages API expects."""
        return [{"role": r["role"], "content": r["content"]} for r in self.get_messages(session_id)]

    def last_assistant_blocks(self, session_id: str) -> list:
        """Content blocks of the most recent assistant message (to answer its tool calls)."""
        row = self._row("SELECT content FROM messages WHERE session_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
                        (session_id,))
        content = json.loads(row["content"]) if row else []
        return content if isinstance(content, list) else []

    def last_message_id(self, session_id: str) -> int:
        row = self._row("SELECT MAX(id) AS m FROM messages WHERE session_id=?", (session_id,))
        return (row and row["m"]) or 0

    def assistant_text_since(self, session_id: str, after_id: int) -> str:
        """All assistant text written after message `after_id` - what a bot said during one run."""
        parts = []
        for r in self._rows("SELECT * FROM messages WHERE session_id=? AND id>? AND role='assistant' ORDER BY id",
                            (session_id, after_id)):
            for b in json.loads(r["content"]):
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                    parts.append(b["text"].strip())
        return "\n\n".join(parts)

    def last_assistant_text(self, session_id: str) -> str:
        """The text of the most recent assistant turn that has any (a bot's final answer)."""
        for r in reversed(self.get_messages(session_id)):
            if r["role"] != "assistant" or not isinstance(r["content"], list):
                continue
            text = "\n".join(
                b.get("text", "") for b in r["content"] if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if text:
                return text
        return ""

    # ---- pending approvals / questions -------------------------------------
    def create_pending(
        self, session_id: str, tool_use_id: str, position: int, kind: str,
        tool_name: str, tool_input: dict, reason: str,
    ) -> dict:
        item = {
            "id": new_id("pnd"),
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "position": position,
            "kind": kind,
            "tool_name": tool_name,
            "tool_input": tool_input,
            "reason": reason,
            "status": "pending",
            "created_at": now_iso(),
            "resolved_at": None,
        }
        self._exec(
            "INSERT INTO pending (id, session_id, tool_use_id, position, kind, tool_name, tool_input, reason, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (item["id"], session_id, tool_use_id, position, kind, tool_name, json.dumps(tool_input), reason, "pending", item["created_at"]),
        )
        return item

    def get_pending(self, pending_id: str) -> dict | None:
        row = self._row("SELECT * FROM pending WHERE id=?", (pending_id,))
        if row:
            row["tool_input"] = json.loads(row["tool_input"])
        return row

    def list_pending(self, session_id: str | None = None, only_open: bool = True) -> list[dict]:
        sql = "SELECT * FROM pending WHERE 1=1"
        params: list = []
        if session_id:
            sql += " AND session_id=?"
            params.append(session_id)
        if only_open:
            sql += " AND status='pending'"
        sql += " ORDER BY created_at"
        rows = self._rows(sql, tuple(params))
        for r in rows:
            r["tool_input"] = json.loads(r["tool_input"])
        return rows

    def resolve_pending(self, pending_id: str, status: str) -> None:
        self._exec("UPDATE pending SET status=?, resolved_at=? WHERE id=?", (status, now_iso(), pending_id))

    # ---- staged tool results -----------------------------------------------
    def stage_result(self, session_id: str, tool_use_id: str, position: int, content: str | list,
                     is_error: bool = False) -> None:
        """content is text, or a list of content blocks (text/image) such as a screenshot."""
        is_json = not isinstance(content, str)
        self._exec(
            "INSERT OR REPLACE INTO staged_results (session_id, tool_use_id, position, content, is_error, is_json) "
            "VALUES (?,?,?,?,?,?)",
            (session_id, tool_use_id, position, json.dumps(content) if is_json else content, 1 if is_error else 0,
             1 if is_json else 0),
        )

    def pop_staged(self, session_id: str) -> list[dict]:
        with self.lock:
            rows = self._rows("SELECT * FROM staged_results WHERE session_id=? ORDER BY position", (session_id,))
            self.conn.execute("DELETE FROM staged_results WHERE session_id=?", (session_id,))
            self.conn.commit()
        for r in rows:
            if r.pop("is_json", 0):
                r["content"] = json.loads(r["content"])
        return rows

    # ---- connectors ------------------------------------------------------------
    _CONNECTOR_JSON = ("args", "env", "headers")

    def _connector(self, row: dict | None) -> dict | None:
        if row:
            for k in self._CONNECTOR_JSON:
                row[k] = json.loads(row[k] or ("[]" if k == "args" else "{}"))
        return row

    def create_connector(self, spec: dict) -> dict:
        c = {"id": new_id("con"), "name": spec["name"], "kind": spec["kind"], "url": spec.get("url"),
             "command": spec.get("command"), "args": spec.get("args") or [], "env": spec.get("env") or {},
             "headers": spec.get("headers") or {}, "secret": spec.get("secret") or None,
             "secret_command": spec.get("secret_command") or None, "browser": 1 if spec.get("browser") else 0,
             "enabled": 1, "created_at": now_iso()}
        self._exec(
            "INSERT INTO connectors (id, name, kind, url, command, args, env, headers, secret, secret_command, browser, enabled, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c["id"], c["name"], c["kind"], c["url"], c["command"], json.dumps(c["args"]), json.dumps(c["env"]),
             json.dumps(c["headers"]), c["secret"], c["secret_command"], c["browser"], 1, c["created_at"]))
        return self.get_connector(c["id"])

    def get_connector(self, connector_id: str) -> dict | None:
        return self._connector(self._row("SELECT * FROM connectors WHERE id=?", (connector_id,)))

    def list_connectors(self) -> list[dict]:
        return [self._connector(r) for r in self._rows("SELECT * FROM connectors ORDER BY created_at")]

    def update_connector(self, connector_id: str, fields: dict) -> None:
        allowed = {"name", "kind", "url", "command", "args", "env", "headers", "secret", "secret_command", "browser", "enabled"}
        sets, vals = [], []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                vals.append(json.dumps(v) if k in self._CONNECTOR_JSON else v)
        if sets:
            self._exec(f"UPDATE connectors SET {', '.join(sets)} WHERE id=?", (*vals, connector_id))

    def delete_connector(self, connector_id: str) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM bot_connectors WHERE connector_id=?", (connector_id,))
            self.conn.execute("DELETE FROM connectors WHERE id=?", (connector_id,))
            self.conn.commit()

    def bot_connectors(self, bot_id: str, enabled_only: bool = True) -> list[dict]:
        sql = ("SELECT c.* FROM connectors c JOIN bot_connectors bc ON bc.connector_id = c.id WHERE bc.bot_id=?"
               + (" AND c.enabled=1" if enabled_only else "") + " ORDER BY c.name")
        return [self._connector(r) for r in self._rows(sql, (bot_id,))]

    def connector_bot_ids(self, connector_id: str) -> list[str]:
        return [r["bot_id"] for r in self._rows("SELECT bot_id FROM bot_connectors WHERE connector_id=?", (connector_id,))]

    def set_bot_connectors(self, bot_id: str, connector_ids: list[str]) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM bot_connectors WHERE bot_id=?", (bot_id,))
            self.conn.executemany("INSERT INTO bot_connectors (bot_id, connector_id) VALUES (?,?)",
                                  [(bot_id, c) for c in dict.fromkeys(connector_ids)])
            self.conn.commit()

    def set_connector_bots(self, connector_id: str, bot_ids: list[str]) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM bot_connectors WHERE connector_id=?", (connector_id,))
            self.conn.executemany("INSERT INTO bot_connectors (bot_id, connector_id) VALUES (?,?)",
                                  [(b, connector_id) for b in dict.fromkeys(bot_ids)])
            self.conn.commit()

    # ---- secrets (names and grants; values are in the Keychain) -----------------
    @staticmethod
    def _secret(row: dict | None) -> dict | None:
        if row:
            row["domains"] = json.loads(row.get("domains") or "[]")
        return row

    def create_secret(self, name: str, description: str = "", username: str = "", domains: list[str] | None = None) -> dict:
        sid, ts = new_id("sec"), now_iso()
        self._exec("INSERT INTO secrets (id, name, description, username, domains, created_at, updated_at) "
                   "VALUES (?,?,?,?,?,?,?)", (sid, name, description, username, json.dumps(domains or []), ts, ts))
        return self.get_secret(sid)

    def get_secret(self, secret_id: str) -> dict | None:
        return self._secret(self._row("SELECT * FROM secrets WHERE id=?", (secret_id,)))

    def get_secret_by_name(self, name: str) -> dict | None:
        return self._secret(self._row("SELECT * FROM secrets WHERE name=?", (name,)))

    def list_secrets(self) -> list[dict]:
        return [self._secret(r) for r in self._rows("SELECT * FROM secrets ORDER BY name")]

    def update_secret(self, secret_id: str, fields: dict) -> None:
        sets, vals = [], []
        for k in ("name", "description", "username", "domains"):
            if k in fields:
                sets.append(f"{k}=?")
                vals.append(json.dumps(fields[k]) if k == "domains" else fields[k])
        sets.append("updated_at=?")
        vals.append(now_iso())
        self._exec(f"UPDATE secrets SET {', '.join(sets)} WHERE id=?", (*vals, secret_id))

    def delete_secret(self, secret_id: str) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM bot_secrets WHERE secret_id=?", (secret_id,))
            self.conn.execute("DELETE FROM secrets WHERE id=?", (secret_id,))
            self.conn.commit()

    def bot_secrets(self, bot_id: str) -> list[dict]:
        return [self._secret(r) for r in self._rows("SELECT s.* FROM secrets s JOIN bot_secrets bs ON bs.secret_id = s.id "
                                                    "WHERE bs.bot_id=? ORDER BY s.name", (bot_id,))]

    def secret_bot_ids(self, secret_id: str) -> list[str]:
        return [r["bot_id"] for r in self._rows("SELECT bot_id FROM bot_secrets WHERE secret_id=?", (secret_id,))]

    def set_secret_bots(self, secret_id: str, bot_ids: list[str]) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM bot_secrets WHERE secret_id=?", (secret_id,))
            self.conn.executemany("INSERT INTO bot_secrets (bot_id, secret_id) VALUES (?,?)",
                                  [(b, secret_id) for b in dict.fromkeys(bot_ids)])
            self.conn.commit()

    # ---- routines ----------------------------------------------------------
    def create_routine(self, bot_id: str, name: str, cron: str, prompt: str, next_run: str) -> dict:
        routine = {
            "id": new_id("rtn"),
            "bot_id": bot_id,
            "name": name,
            "cron": cron,
            "prompt": prompt,
            "enabled": 1,
            "next_run": next_run,
            "last_run": None,
            "created_at": now_iso(),
        }
        self._exec(
            "INSERT INTO routines (id, bot_id, name, cron, prompt, enabled, next_run, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (routine["id"], bot_id, name, cron, prompt, 1, next_run, routine["created_at"]),
        )
        return routine

    def list_routines(self, bot_id: str | None = None) -> list[dict]:
        if bot_id:
            return self._rows("SELECT * FROM routines WHERE bot_id=? ORDER BY created_at", (bot_id,))
        return self._rows("SELECT * FROM routines ORDER BY created_at")

    def get_routine(self, routine_id: str) -> dict | None:
        return self._row("SELECT * FROM routines WHERE id=?", (routine_id,))

    def due_routines(self, now: str) -> list[dict]:
        return self._rows("SELECT * FROM routines WHERE enabled=1 AND next_run IS NOT NULL AND next_run<=?", (now,))

    def mark_routine_run(self, routine_id: str, last_run: str, next_run: str) -> None:
        self._exec("UPDATE routines SET last_run=?, next_run=? WHERE id=?", (last_run, next_run, routine_id))

    def set_routine_enabled(self, routine_id: str, enabled: bool) -> None:
        self._exec("UPDATE routines SET enabled=? WHERE id=?", (1 if enabled else 0, routine_id))

    def delete_routine(self, routine_id: str) -> None:
        self._exec("DELETE FROM routines WHERE id=?", (routine_id,))
