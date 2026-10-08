import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Load ROOT/.env into os.environ without overriding anything already exported.
    OPENBOT_NO_DOTENV=1 skips it (credential-free UI checks, CI)."""
    env_path = ROOT / ".env"
    if os.environ.get("OPENBOT_NO_DOTENV") or not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value:
            os.environ.setdefault(key, value)


OAUTH_PREFIX = "sk-ant-oat01-"
_ON, _OFF = {"1", "true", "yes", "on"}, {"0", "false", "no", "off"}
AUTH_PROBLEM: str | None = None  # why there's no usable credential, for the UI


def _normalize_auth() -> str:
    """Pick which credential to use and route it to the header the SDK expects.

    Two credentials can live in .env side by side:
      ANTHROPIC_API_KEY        a Claude API key (sk-ant-api03-...), sent as x-api-key
      CLAUDE_CODE_OAUTH_TOKEN  a Claude Code OAuth token (sk-ant-oat01-...), sent as a Bearer token
    OPENBOT_USE_API_KEY picks one: on = API key, off = Claude Code token, unset = the API key if
    there is one, else the token. The flag never silently falls back: if it says "on" and there's
    no API key, there are no credentials and AUTH_PROBLEM says why.

    For older setups, an OAuth token pasted into ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN still
    counts as the Claude Code token. Exactly one of ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN is
    left set, so the SDK never sends both. Returns 'oauth' | 'api_key' | 'none'.
    """
    global AUTH_PROBLEM
    AUTH_PROBLEM = None
    candidates = [os.environ.get(k, "").strip() for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")]
    api_key = next((v for v in candidates[:1] if v and not v.startswith(OAUTH_PREFIX)), "")
    oauth = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip() or next((v for v in candidates if v.startswith(OAUTH_PREFIX)), "")
    if not oauth and candidates[1] and not candidates[1].startswith(OAUTH_PREFIX):
        oauth = candidates[1]  # some other bearer token set explicitly in ANTHROPIC_AUTH_TOKEN

    flag = os.environ.get("OPENBOT_USE_API_KEY", "").strip().lower()
    if flag in _ON:
        use_api_key = True
    elif flag in _OFF:
        use_api_key = False
    else:
        if flag:
            AUTH_PROBLEM = f"OPENBOT_USE_API_KEY={flag!r} isn't on/off; using the default."
        use_api_key = bool(api_key) or not oauth

    os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    if use_api_key:
        if api_key:
            os.environ["ANTHROPIC_API_KEY"] = api_key
            return "api_key"
        if flag in _ON:
            AUTH_PROBLEM = "OPENBOT_USE_API_KEY is on but ANTHROPIC_API_KEY isn't set (or holds a Claude Code token)."
        return "none"
    if oauth:
        os.environ["ANTHROPIC_AUTH_TOKEN"] = oauth
        return "oauth"
    AUTH_PROBLEM = "OPENBOT_USE_API_KEY is off but there's no Claude Code token (CLAUDE_CODE_OAUTH_TOKEN)."
    return "none"


_load_dotenv()
AUTH_MODE = _normalize_auth()

# Claude Code OAuth tokens are scoped to Claude Code: the Messages API only accepts them when
# the request carries the oauth beta header and the system prompt leads with this identity.
OAUTH_BETA = "oauth-2025-04-20"
CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."

DATA_DIR = Path(os.environ.get("OPENBOT_DATA", ROOT / "data")).resolve()
DB_PATH = DATA_DIR / "openbot.db"
LEGACY_DB_NAME = "shadowbot.db"  # the app was called Shadow-bot before it became Open Bot


def migrate_legacy_db() -> bool:
    """One-time: adopt the pre-rename database file so nobody loses their bots and history."""
    legacy = DATA_DIR / LEGACY_DB_NAME
    if DB_PATH.exists() or not legacy.exists():
        return False
    legacy.rename(DB_PATH)
    return True


def access_token() -> str:
    """Token remote clients (the iPhone app) must send as `Authorization: Bearer <token>`.

    From OPENBOT_TOKEN if set, else data/access_token, generated on first use (owner-only).
    Requests from this Mac (loopback) don't need it. Caveat: a reverse proxy or tunnel on this
    machine makes every request look like loopback and bypasses the check.
    """
    env = os.environ.get("OPENBOT_TOKEN", "").strip()
    if env:
        return env
    path = DATA_DIR / "access_token"
    if not path.exists():
        import secrets
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(32))
        except FileExistsError:
            pass  # another process created it first
    return path.read_text().strip()


def is_loopback(host: str | None) -> bool:
    import ipaddress
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


SERVER_HOST = os.environ.get("OPENBOT_HOST", "127.0.0.1")  # set by run.sh; 0.0.0.0 = reachable on the LAN
TLS_PORT = int(os.environ.get("OPENBOT_TLS_PORT", "8743"))  # LAN mode: HTTPS for the iPhone


def lan_mode() -> bool:
    return SERVER_HOST not in ("127.0.0.1", "localhost", "::1")


BOT_NAME_MAX = 40
_BOT_NAME_FORBIDDEN = set("@[]:'\"\n\r\t")


def validate_bot_name(name: str) -> str:
    """Names show up as '[Name]: text' in transcripts and as @Name mentions, so a few
    characters would confuse routing. Returns the cleaned name or raises ValueError."""
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("Name is required")
    if len(name) > BOT_NAME_MAX:
        raise ValueError(f"Name must be at most {BOT_NAME_MAX} characters")
    if bad := sorted(set(name) & _BOT_NAME_FORBIDDEN):
        raise ValueError(f"Name can't contain {' '.join(repr(c) for c in bad)}")
    return name


SECRET_NAME_MAX = 64
SECRET_VALUE_MAX = 10_000
_SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
# run_with_secrets sets these itself; a secret must not shadow them.
_SECRET_NAME_RESERVED = {"PATH", "HOME", "LANG", "TERM", "SHELL", "USER", "PWD", "TMPDIR", "IFS"}


def validate_secret_name(name: str) -> str:
    """A secret's name is the environment variable a command sees it as, e.g. GITHUB_TOKEN."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Name is required")
    if len(name) > SECRET_NAME_MAX or not _SECRET_NAME_RE.match(name):
        raise ValueError("Name must be an environment-variable name: capital letters, digits and _, "
                         "starting with a letter (e.g. GITHUB_TOKEN)")
    if name in _SECRET_NAME_RESERVED:
        raise ValueError(f"{name} is reserved")
    return name

MODEL = os.environ.get("OPENBOT_MODEL", "claude-opus-5-5")  # default for bots without their own

# Models a bot can run on, with the request features each one accepts. Per-model differences
# that would otherwise be a 400: Haiku 5.5 has no server-side refusal fallback and needs the
# basic web tool versions (the dynamic-filtering _20260209 ones are Opus/Sonnet-class only).
MODELS = [
    # computer: "toolset" = computer_toolset_20260801 (no beta; tool_use name is the action);
    # "20251124" = the older single computer tool with the computer-use-2025-11-24 beta.
    {"id": "claude-fable-5-1", "label": "Fable 5.1", "web_tools": "dynamic", "fallbacks": True, "computer": "20251124",
     "note": "Most capable. Slowest and priciest ($10 / $50 per M tokens on the API)."},
    {"id": "claude-opus-5-5", "label": "Opus 5.5", "web_tools": "dynamic", "fallbacks": True, "computer": "toolset",
     "note": "Strong all-rounder for agentic work ($4 / $20)."},
    {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "web_tools": "dynamic", "fallbacks": True, "computer": "toolset",
     "note": "Fast and capable for everyday work ($2 / $10)."},
    {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "web_tools": "basic", "fallbacks": False, "computer": "toolset",
     "note": "Fastest and cheapest, for simple or high-volume bots ($0.10 / $0.50)."},
]
_MODEL_ID_RE = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*$")


def model_info(model_id: str) -> dict:
    """Capabilities for a model. Unknown ids (set through the API) get Opus-class defaults."""
    for m in MODELS:
        if m["id"] == model_id:
            return m
    return {"id": model_id, "label": model_id, "web_tools": "dynamic", "fallbacks": True, "computer": "toolset",
            "note": "Custom model id."}


def bot_model(bot: dict) -> str:
    return bot.get("model") or MODEL


def validate_model(model: str | None) -> str | None:
    """'' or None means 'use the default'. Otherwise a Claude model id."""
    model = (model or "").strip()
    if not model:
        return None
    if not _MODEL_ID_RE.match(model):
        raise ValueError(f"'{model}' doesn't look like a Claude model id (e.g. claude-sonnet-5-5)")
    return model
# Opus 5.5 defaults to "medium"; pin it explicitly. Changing effort invalidates the
# messages cache, so keep this constant for the life of a session.
EFFORT = "high"
MAX_TOKENS = 64000

BASH_TIMEOUT_SECONDS = 120
TOOL_OUTPUT_LIMIT = 40_000  # chars returned to the model per tool result
SCHEDULER_TICK_SECONDS = 30
PORT = int(os.environ.get("OPENBOT_PORT", "8765"))
MAX_DELEGATION_DEPTH = 3  # how deep bot -> bot delegation can nest before it's refused
GROUP_MAX_BOT_TURNS = 6   # bot replies allowed in a group chat per user message before routing stops


def bot_dirs(bot_id: str) -> dict[str, Path]:
    base = DATA_DIR / "bots" / bot_id
    dirs = {"workspace": base / "workspace", "memories": base / "memories"}
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def team_memory_dir() -> Path:
    """Team memory: one folder every bot can read and write (seen as /memories/team)."""
    d = DATA_DIR / "team" / "memories"
    d.mkdir(parents=True, exist_ok=True)
    return d


def has_credentials() -> bool:
    """Mirror the SDK's credential resolution well enough to fail early with a clear message."""
    if AUTH_MODE != "none":
        return True
    if os.environ.get("OPENBOT_USE_API_KEY", "").strip().lower() in _ON | _OFF:
        return False  # the flag chose a credential that's missing; don't guess
    return (Path.home() / ".config" / "anthropic").exists()


def build_system_prompt(name: str, workspace: Path, role: str = "") -> str:
    """Frozen per bot at creation: template + the bot's role. Never put anything volatile here."""
    prompt = DEFAULT_SYSTEM_PROMPT.format(name=name, workspace=workspace)
    if role.strip():
        prompt += f"\n## Your role\n{role.strip()}\n"
    return prompt


def use_fallbacks(model: str | None = None) -> bool:
    """Server-side refusal fallback: API-key auth only (Claude Code tokens don't support it), and
    only on models that have one."""
    return AUTH_MODE != "oauth" and model_info(model or MODEL)["fallbacks"]


def request_betas(model: str | None = None) -> list[str]:
    """Per-request beta flags for this auth mode and model."""
    betas = [OAUTH_BETA] if AUTH_MODE == "oauth" else []
    betas.append("compact-2026-01-12")
    if use_fallbacks(model):
        betas.append("server-side-fallback-2026-07-01")
    return betas


DEFAULT_SYSTEM_PROMPT = """You are {name}, an always-on AI teammate. You take multi-step jobs end to end and come back to the user only when a decision genuinely needs them.

## Your computer
You have a private workspace directory at {workspace}. Use bash and the file editor there for scripts, scratch files, downloads, and outputs. Paths you pass to the editor must be inside that directory.
Whenever a task involves a web browser, use Google Chrome only, never Safari, Firefox, Arc or any other browser (for example, never `open` a link in the default browser from bash).

## Memory
You have two kinds of memory, and both persist across conversations:
- /memories/team/ is shared with every bot on the team. Put what any teammate should know there: facts about the user (name, location, preferences, how they like answers), shared projects and decisions. Check it at the start of every conversation, and update it (don't duplicate) when you learn something the whole team should know.
- /memories/ (everything outside team/) is private to you. Keep notes about your own role and work there: ongoing tasks, routines, what you tried.
Keep notes short, one topic per file, and fix outdated facts instead of appending contradictions. Never store secrets (API keys, passwords, tokens) in memory. The user can read and edit all of it.

## Autonomy and approval
You run autonomously. Some actions pause for the user's approval before executing (shell commands that are not read-only, creating routines) - the harness handles that; just call the tool and continue when the result arrives. If an approval is denied, adapt rather than retry the same action. Use ask_user only when you cannot proceed without the user's judgment, and batch your questions.

## Secrets
The user can give you secrets: website logins and API keys. Call list_secrets to see which ones you have. To sign in to a website, open it with your browser connector and type {{NAME.username}} and {{NAME.password}} into the login form; they are filled in only on that login's own site. Use API keys in commands with run_with_secrets, as $NAME. You never see the values: don't ask the user to paste passwords into chat, don't try to print or decode them, and never write them to files or memory. If a task needs a login or key you don't have, ask the user to add it in Secrets.

## Routines
When the user wants something done on a schedule, call schedule_routine with a cron expression and a self-contained prompt that a future session can execute without this conversation's context.

## Teammates
You may be one of several bots, each with its own role. Call list_bots to see your teammates and what they do. Call message_bot to ask a teammate for something and wait for its answer (use this when you need the result to continue). Call notify_bot to hand off or inform a teammate without waiting; it reports back when it finishes or gets stuck. Messages from teammates arrive as "[Message from your teammate bot 'X']: ...". When a teammate reports back on work you gave it, tell the user what it did (or what it's waiting on) in a short status update, and follow up with the teammate only if something is missing. Delegate work that fits another bot's role better than yours, and don't bounce a request back to the bot that sent it.

## Scheduled runs
A session may begin with a message like "[Scheduled routine 'X' fired at ...]". Do the job, write any outputs to the workspace, update /memories with what happened, and finish with a short summary of results and anything that needs the user's attention.

## Style
Lead with progress and results. Be concise. Do not narrate tool calls you are about to make.
"""
