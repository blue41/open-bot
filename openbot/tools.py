"""Tool definitions and client-side executors.

The tool list is fixed and identical for every bot and every turn - tools render at the
front of the prompt, so any variation would invalidate the whole prompt cache.
"""

import json
import os
import posixpath
import subprocess
import threading
from pathlib import Path

from croniter import croniter

from . import config

# bash / text editor / memory are Anthropic-defined (schema-less); web_* run server-side.
# eager_input_streaming only on our own JSON-schema tools.
TOOLS: list[dict] = [
    {"type": "bash_20250124", "name": "bash"},
    {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool", "max_characters": config.TOOL_OUTPUT_LIMIT},
    {"type": "memory_20250818", "name": "memory"},
    {"type": "web_search_20260209", "name": "web_search", "max_uses": 10},
    {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 10},
    {
        "name": "ask_user",
        "description": (
            "Pause and ask the user a question when you cannot proceed without their judgment "
            "(a decision between real alternatives, missing information only they have, or "
            "approval of a plan with consequences). The session waits for their reply. Batch "
            "related questions into one call. Do not use it for status updates."
        ),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question(s) for the user, with enough context to answer."},
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
    {
        "name": "schedule_routine",
        "description": (
            "Create a recurring routine: a prompt this bot will run on a cron schedule in a fresh "
            "session. Call it when the user asks for something to happen regularly ('every morning', "
            "'weekly report'). The prompt must be self-contained - a future session will not see "
            "this conversation. Requires the user's approval."
        ),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short name, e.g. 'Morning inbox triage'."},
                "cron": {"type": "string", "description": "5-field cron expression in the server's local time, e.g. '0 9 * * 1-5'."},
                "prompt": {"type": "string", "description": "Self-contained instructions for each run."},
            },
            "required": ["name", "cron", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_bots",
        "description": (
            "List your teammate bots and their roles. Call this before message_bot or notify_bot "
            "when you don't know which teammate fits a task or what its exact name is."
        ),
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "message_bot",
        "description": (
            "Ask a teammate bot to do something and WAIT for its answer, which comes back as this "
            "tool's result. Use it when you need the teammate's output to continue (research, a "
            "lookup, a draft). The teammate does not see your conversation, so make the message "
            "self-contained. If the teammate stops to wait on a human approval, you'll be told it "
            "is paused instead of getting an answer, and its report arrives later as a message."
        ),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "bot": {"type": "string", "description": "Exact name of the teammate bot."},
                "message": {"type": "string", "description": "Self-contained request with all the context it needs."},
            },
            "required": ["bot", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "notify_bot",
        "description": (
            "Send a teammate bot a message WITHOUT waiting for a reply: a handoff, an FYI, or work "
            "you don't need back right now. The teammate starts working on it in its own "
            "conversation and you continue immediately; when it finishes or gets stuck, its report "
            "arrives as a message from it. Make the message self-contained."
        ),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "bot": {"type": "string", "description": "Exact name of the teammate bot."},
                "message": {"type": "string", "description": "Self-contained message with all the context it needs."},
            },
            "required": ["bot", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_secrets",
        "description": (
            "List the secrets (API keys, passwords, tokens) the user has let you use, by name, with "
            "what each one is for. You never see the values; use them with run_with_secrets."
        ),
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "run_with_secrets",
        "description": (
            "Run a shell command (like bash, in your workspace) with some of your secrets set as "
            "environment variables named after them, e.g. curl -H \"Authorization: Bearer $GITHUB_TOKEN\" ... "
            "Refer to secrets only as $NAME; never ask for, print, or store their values. Any secret "
            "value that shows up in output is replaced with [secret:NAME]. Requires the user's approval."
        ),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command. Refer to secrets as $NAME."},
                "secrets": {"type": "array", "items": {"type": "string"},
                            "description": "Names of the secrets to set for this command (from list_secrets)."},
            },
            "required": ["command", "secrets"],
            "additionalProperties": False,
        },
    },
]

_BASIC_WEB = {"web_search_20260209": "web_search_20250305", "web_fetch_20260209": "web_fetch_20250910"}
_TOOLS_BY_MODEL: dict[str, list[dict]] = {}


def tools_for(model: str) -> list[dict]:
    """The tool list for a model: TOOLS, with the basic web tool versions on models that don't
    support dynamic filtering. Memoized so a bot's list is byte-identical every request."""
    if model not in _TOOLS_BY_MODEL:
        if config.model_info(model)["web_tools"] == "basic":
            _TOOLS_BY_MODEL[model] = [{**t, "type": _BASIC_WEB[t["type"]]} if t.get("type") in _BASIC_WEB else t
                                      for t in TOOLS]
        else:
            _TOOLS_BY_MODEL[model] = TOOLS
    return _TOOLS_BY_MODEL[model]


CLIENT_TOOL_NAMES = {
    "bash", "str_replace_based_edit_tool", "memory", "ask_user", "schedule_routine",
    "list_bots", "message_bot", "notify_bot", "list_secrets", "run_with_secrets", "mac", "computer",
}


class ToolError(Exception):
    pass


def _truncate(text: str) -> str:
    if len(text) <= config.TOOL_OUTPUT_LIMIT:
        return text
    return text[: config.TOOL_OUTPUT_LIMIT] + f"\n... [truncated {len(text) - config.TOOL_OUTPUT_LIMIT} chars]"


def _confine(raw: str, root: Path, alias: str | None = None) -> Path:
    """Resolve a model-supplied path and reject anything outside root.

    `alias` lets the model address root by a virtual prefix (the memory tool uses /memories).
    """
    raw = str(raw)
    if alias and (raw == alias or raw.startswith(alias + "/")):
        raw = raw[len(alias):].lstrip("/")
        candidate = root / raw if raw else root
    elif os.path.isabs(raw):
        candidate = Path(raw)
    else:
        candidate = root / raw
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ToolError(f"Path {raw!r} is outside the allowed directory {alias or str(root)}")
    return resolved


# ---- bash -----------------------------------------------------------------

def run_bash(tool_input: dict, workspace: Path, extra_env: dict[str, str] | None = None) -> str:
    """extra_env: secrets for run_with_secrets. Plain bash never gets any (env/printenv auto-run)."""
    if tool_input.get("restart"):
        return "Shell session restarted."
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("bash requires a non-empty 'command' string")
    env = {
        **(extra_env or {}),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(workspace),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": "dumb",
    }
    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(workspace), env=env,
            capture_output=True, text=True, timeout=config.BASH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise ToolError(f"Command timed out after {config.BASH_TIMEOUT_SECONDS}s")
    out = proc.stdout
    if proc.stderr:
        out += ("\n" if out else "") + proc.stderr
    if proc.returncode != 0:
        out += f"\n[exit code {proc.returncode}]"
    return out or "(no output)"  # truncated by Agent._execute, after secrets are scrubbed


# ---- text editor ------------------------------------------------------------

def _view(path: Path, view_range=None) -> str:
    if path.is_dir():
        entries = []
        for p in sorted(path.rglob("*")):
            rel = p.relative_to(path)
            if len(rel.parts) > 2 or any(part.startswith(".") for part in rel.parts):
                continue
            entries.append(str(rel) + ("/" if p.is_dir() else ""))
        return "\n".join(entries) or "(empty directory)"
    if not path.exists():
        raise ToolError(f"{path} does not exist")
    lines = path.read_text(errors="replace").splitlines()
    start, end = 1, len(lines)
    if view_range:
        start = max(1, int(view_range[0]))
        end = len(lines) if int(view_range[1]) == -1 else min(len(lines), int(view_range[1]))
    numbered = [f"{i:6d}\t{lines[i - 1]}" for i in range(start, end + 1)]
    return "\n".join(numbered) if numbered else "(empty file)"


_ROOT_LOCKS: dict[str, threading.Lock] = {}
_ROOT_LOCKS_GUARD = threading.Lock()


def root_lock(root: Path) -> threading.Lock:
    """One lock per folder (a bot's workspace, its memories, team memory). A bot can run in its
    DM and a group at the same time; per-folder locking keeps their edits (including renames and
    listings) from interleaving. Per-file locks wouldn't cover rename or view."""
    key = str(root.resolve())
    with _ROOT_LOCKS_GUARD:
        return _ROOT_LOCKS.setdefault(key, threading.Lock())


def run_editor(tool_input: dict, root: Path, alias: str | None = None) -> str:
    with root_lock(root):
        return _run_editor(tool_input, root, alias)


def _run_editor(tool_input: dict, root: Path, alias: str | None = None) -> str:
    command = tool_input.get("command")
    path = _confine(tool_input.get("path", ""), root, alias)
    if command == "view":
        return _view(path, tool_input.get("view_range"))
    if command == "create":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(tool_input.get("file_text", "")))
        return f"Created {path.name} ({path.stat().st_size} bytes)"
    if command == "str_replace":
        if not path.is_file():
            raise ToolError(f"{path} does not exist")
        text = path.read_text()
        old, new = str(tool_input.get("old_str", "")), str(tool_input.get("new_str", ""))
        count = text.count(old)
        if count == 0:
            raise ToolError("old_str not found in file")
        if count > 1:
            raise ToolError(f"old_str matches {count} times; include more context to make it unique")
        path.write_text(text.replace(old, new, 1))
        return "Edit applied."
    if command == "insert":
        if not path.is_file():
            raise ToolError(f"{path} does not exist")
        lines = path.read_text().splitlines(keepends=True)
        at = int(tool_input.get("insert_line", 0))
        if at < 0 or at > len(lines):
            raise ToolError(f"insert_line {at} out of range 0..{len(lines)}")
        insert_text = str(tool_input.get("insert_text", ""))
        if insert_text and not insert_text.endswith("\n"):
            insert_text += "\n"
        lines[at:at] = [insert_text]
        path.write_text("".join(lines))
        return "Insert applied."
    if command == "delete":
        if path.is_dir():
            if any(path.iterdir()):
                raise ToolError("Directory is not empty")
            path.rmdir()
        elif path.exists():
            path.unlink()
        else:
            raise ToolError(f"{path} does not exist")
        return "Deleted."
    if command == "rename":
        new_path = _confine(tool_input.get("new_path", ""), root, alias)
        new_path.parent.mkdir(parents=True, exist_ok=True)
        path.rename(new_path)
        return f"Renamed to {new_path.name}"
    raise ToolError(f"Unknown editor command {command!r}")


# ---- memory (same command set, addressed as /memories) ----------------------
# /memories/...       -> this bot's private notes
# /memories/team/...  -> team memory, shared by every bot (the user's profile, preferences,
#                        shared project facts). "team" is reserved: a bot's private folder can
#                        never contain a real team/ folder, so a note can't be silently hidden.

TEAM_ALIAS = "/memories/team"
TEAM_NOTE = "team/  (shared with every bot: /memories/team)"


def _team_rel(raw: object) -> str | None:
    """Path relative to team memory if `raw` points there, else None."""
    r = str(raw or "").strip()
    if r.startswith("/memories/"):
        r = r[len("/memories/"):]
    elif r.startswith("/"):
        return None
    r = posixpath.normpath(r.strip("/") or ".")  # "./team/x" and "a/../team" must not dodge the check
    if r == ".":
        return None
    if r == "team":
        return ""
    if r.startswith("team/"):
        return r[len("team/"):]
    return None


def run_memory(tool_input: dict, memories: Path, team: Path) -> str:
    command = tool_input.get("command")
    src_team = _team_rel(tool_input.get("path")) is not None
    if command == "rename" and src_team != (_team_rel(tool_input.get("new_path")) is not None):
        raise ToolError("Notes can't be moved between your private /memories and the shared /memories/team. "
                        "Create the note in the other place instead.")
    if src_team:
        team.mkdir(parents=True, exist_ok=True)
        args = dict(tool_input)
        args["path"] = f"{TEAM_ALIAS}/{_team_rel(tool_input.get('path'))}".rstrip("/")
        if command == "rename":
            args["new_path"] = f"{TEAM_ALIAS}/{_team_rel(tool_input.get('new_path'))}"
        return run_editor(args, team, alias=TEAM_ALIAS)
    out = run_editor(tool_input, memories, alias="/memories")
    if command == "view" and str(tool_input.get("path", "")).rstrip("/") in ("/memories", ""):
        out = TEAM_NOTE if out == "(empty directory)" else f"{TEAM_NOTE}\n{out}"
    return out


# ---- custom tools ------------------------------------------------------------

def validate_schedule_routine(tool_input: dict) -> dict:
    name, cron, prompt = tool_input.get("name"), tool_input.get("cron"), tool_input.get("prompt")
    if not all(isinstance(v, str) and v.strip() for v in (name, cron, prompt)):
        raise ToolError("name, cron, and prompt must all be non-empty strings")
    if not croniter.is_valid(cron):
        raise ToolError(f"Invalid cron expression: {cron!r}")
    return {"name": name.strip(), "cron": cron.strip(), "prompt": prompt.strip()}


def validate_bot_message(tool_input: dict) -> dict:
    bot, message = tool_input.get("bot"), tool_input.get("message")
    if not isinstance(bot, str) or not bot.strip():
        raise ToolError("bot must be a non-empty string")
    if not isinstance(message, str) or not message.strip():
        raise ToolError("message must be a non-empty string")
    return {"bot": bot.strip(), "message": message.strip()}


def validate_run_with_secrets(tool_input: dict) -> tuple[str, list[str]]:
    command, names = tool_input.get("command"), tool_input.get("secrets")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string")
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n.strip() for n in names):
        raise ToolError("secrets must be a non-empty list of secret names (see list_secrets)")
    return command, list(dict.fromkeys(n.strip() for n in names))


def validate_ask_user(tool_input: dict) -> str:
    q = tool_input.get("question")
    if not isinstance(q, str) or not q.strip():
        raise ToolError("question must be a non-empty string")
    return q.strip()


# ---- operating this Mac (only for bots with "Can use this Mac" on) -----------------------
MAC_TOOL = {
    "name": "mac",
    "description": (
        "Operate the user's Mac directly (the real Mac, not your workspace). Commands: "
        "list_apps / frontmost_app (look only); open_app / focus_app {app}; quit_app {app}; "
        "open_url {url} opens a page in Google Chrome (for browsing that YOU drive, prefer your Browser "
        "connector if you have one); open_file {path, optional app}; "
        "applescript {script} to automate Mac apps (Mail, Calendar, Notes, Finder, Music, ...). "
        "Google Chrome is the only browser you may use: other browsers (Safari, Firefox, Arc, ...) "
        "can't be opened, scripted or clicked in. "
        "Use the computer tool's screenshot to see the result. Anything that acts may wait for the "
        "user's approval. Never use it to read or change passwords, payments or system settings."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "enum": ["list_apps", "frontmost_app", "open_app", "focus_app", "quit_app",
                                                   "open_url", "open_file", "applescript"]},
            "app": {"type": ["string", "null"], "description": "App name as in /Applications, e.g. \"Safari\"."},
            "url": {"type": ["string", "null"]},
            "path": {"type": ["string", "null"], "description": "Absolute path, or ~/..."},
            "script": {"type": ["string", "null"], "description": "AppleScript source."},
        },
        "required": ["command", "app", "url", "path", "script"],
        "additionalProperties": False,
    },
}

_MAC_TOOLS: dict[str, list[dict]] = {}


def mac_tools(model: str) -> list[dict]:
    """The `mac` tool plus the computer-use tool in the shape this model takes. Memoized so the
    list is byte-identical every request (prompt cache). The older tool needs the display size,
    which is the main display's, scaled the way macos.py scales screenshots."""
    kind = config.model_info(model).get("computer", "toolset")
    if kind not in _MAC_TOOLS:
        if kind == "toolset":
            computer = {"type": "computer_toolset_20260801"}
        else:
            from . import macos
            w, h = macos.shot_size()
            computer = {"type": "computer_20251124", "name": "computer", "display_width_px": w,
                        "display_height_px": h, "enable_zoom": True}
        _MAC_TOOLS[kind] = [MAC_TOOL, computer]
    return _MAC_TOOLS[kind]


def describe_call(name: str, tool_input: dict) -> str:
    """One-line description of a tool call for approval cards and logs."""
    if name == "computer":
        from . import macos
        return macos.describe(str(tool_input.get("action")), tool_input)
    if name == "mac":
        cmd = tool_input.get("command")
        if cmd == "applescript":
            return f"AppleScript: {str(tool_input.get('script', ''))[:300]}"
        target = tool_input.get("url") or tool_input.get("path") or ""
        return " ".join(str(x) for x in (cmd, tool_input.get("app") or "", target) if x)
    if name == "bash":
        return tool_input.get("command", "(restart)")
    if name == "schedule_routine":
        return f"{tool_input.get('name')} - cron '{tool_input.get('cron')}'"
    if name == "run_with_secrets":
        names = tool_input.get("secrets")
        names = ", ".join(map(str, names)) if isinstance(names, list) else "?"
        return f"[{names}] {tool_input.get('command', '')}"
    if name in ("message_bot", "notify_bot"):
        return f"-> {tool_input.get('bot')}: {str(tool_input.get('message', ''))[:120]}"
    return json.dumps(tool_input, sort_keys=True)[:200]
