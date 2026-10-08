# Open Bot

Self-hosted, always-on agent harness in Python (inspired by Grok Bot): persistent bots that work
in a sandboxed workspace, remember across sessions, run routines on a schedule, and pause for
human approval on consequential actions. Web UI over a REST + SSE API; the API is the contract
for future native clients.

## Run

```bash
./run.sh start | stop | restart | status | logs   # background server, pid in data/server.pid, log in data/server.log
```
Always run it in the background. A foreground uvicorn started with Claude Code's `!` blocks
every later `!` command ("A shell command is already running").
Credentials come from `.env` (API key or Claude Code OAuth token, see Auth below). Tests:
`.venv/bin/pytest` (no API calls; the model call is faked). Preview via `.claude/launch.json`:
`openbot` is the real server (reads `.env`); `openbot-ui-check` runs on :8766 with
`OPENBOT_NO_DOTENV=1` and a scratch data dir, for checking the UI without credentials.

## Layout

- `openbot/agent.py` — the loop. `Agent.run(session_id)` drains the inbox, streams turns,
  stores the full `response.content`, dispatches tool calls through `policy.py`, and either
  loops, pauses (`awaiting_approval` / `awaiting_user`), or goes `idle`. `Agent.deliver()` is the
  only way new text enters a transcript. `Agent.resolve()` finishes a pause. Group routing lives
  here too (`create_group`, `post_to_group`, `_group_broadcast`).
- `openbot/tools.py` — fixed tool list + client-side executors (bash, editor, memory,
  `ask_user`, `schedule_routine`, `list_bots`, `message_bot`, `notify_bot`). `web_search` /
  `web_fetch` are server tools.
- `openbot/policy.py` — approval allowlist.
- `openbot/store.py` — SQLite; transcripts, inbox, pending approvals, staged tool results,
  groups + group log, routines.
- `openbot/server.py` — FastAPI routes, channel SSE fan-out, 30s scheduler tick.
- `openbot/static/index.html` — vanilla JS UI implementing `design/Shadow Redesign.dc.html`
  option **2a** (inline replies) with **2b's main-bot card** (exported from Claude Design;
  `design/support.js` is only the canvas runtime, not app code). Palette and type come from the
  design (Hanken Grotesk + JetBrains Mono; warm near-black). Bots are square monogram tiles,
  with a hue hashed from the name. The view is state-driven: `view` + `ui` + `live` → `render()`;
  never append DOM that a re-render would drop (notices go in `ui.notices`). `buildItems()` folds
  an agent turn (assistant + tool_result messages) into one reply: reasoning toggle, "Ran N
  steps" with tool | arg | result rows (paired by tool_use_id; "waiting for you" when a pending
  row references the step), handoff pills, then text. Older `chat` sessions go into the EARLIER
  row; delegation/routine sessions are inline dividers that expand to a read-only thread.

## Product model (the user's choices)

- **No sessions in the UI.** Like Grok Bot: the sidebar is **Main** (one main bot, `is_main`),
  **Specialists**, and **Groups**. Each bot has exactly one DM. The `sessions` table still
  exists as internal storage for transcripts; never surface it as navigation.
- **Session origins:** `dm` (one per bot, created lazily; the newest legacy `chat` is adopted),
  `group` (one per member per group), `delegation` (from `message_bot`/`notify_bot`),
  `routine`, and legacy `chat`. Non-DM, non-group work appears in the bot's DM as expandable
  activity cards, and its approvals surface there too.
- **Main bot**: exactly one (`Store.set_main_bot`). It leads any group it's in (`lead_bot_id`),
  so unaddressed group messages go to it; otherwise the first member leads. Fresh installs get
  one named "Chief" (`ensure_main_bot`). **Never look a bot up by a hard-coded name**: every bot,
  main included, can be renamed.
- **Naming**: the app is **Open Bot** (package `openbot`, env prefix `OPENBOT_`). Bots are named
  by the user. `config.validate_bot_name` forbids `@ [ ] : ' "` and newlines, since names
  appear as `[Name]: text` and `@Name`. `Agent.update_bot` renames: it rebuilds the prompt
  unless `prompt_custom`, and appends a context-only note to every group the bot is in (plus a
  system line in the group log). Past transcript text keeps the old name (append-only).
  `ensure_main_bot` re-runs `refresh_prompt` for every bot on startup, so template edits
  propagate (one cache miss each).
- **Legacy DB**: `data/shadowbot.db` (pre-rename) is moved to `data/openbot.db` once, at
  server startup (`config.migrate_legacy_db`). It is never run on import, so tests can't move
  real data.

## Design decisions (don't "fix" these)

- **Manual loop, not the SDK tool runner.** Sessions must stop at an approval, survive HTTP
  round-trips and process restarts, and resume from the persisted transcript. A runner
  generator can't be serialized, and the Python runner doesn't auto-resume `pause_turn`.
- **Transcripts are append-only.** Opus 5.5 binds thinking blocks to the conversation; editing
  earlier history invalidates them. Approvals, denials, answers, and scheduled wakeups all
  append. Never rewrite a stored turn. Store `response.content` whole (`exclude_none`).
- **One user message carries all tool_results for a turn.** Results are staged in
  `staged_results` until every gated call in that turn resolves, then flushed together in
  tool_use order.
- **Prompt cache hygiene.** Tool list is fixed and identical for every bot. System prompt is
  frozen per bot (workspace path is static) with an explicit `cache_control`; top-level
  `cache_control` covers the tail. No timestamps in `system` — scheduled runs put the time in
  the user message. `cache_read_input_tokens` is logged per turn; zero after turn 1 is a bug.
- **Per-bot models.** `bots.model` (NULL = `config.MODEL`, overridable with `OPENBOT_MODEL`).
  All request shaping lives in `Agent._request_kwargs(bot, messages)`. Per-model differences
  live in one table, `config.MODELS`: `web_tools` ("dynamic" = `web_*_20260209`, "basic" =
  `web_search_20250305` / `web_fetch_20250910`) and `fallbacks` (Haiku 5.5 has no server-side
  refusal fallback). Add a model there, not with `if model ==` branches. `tools.tools_for(model)`
  is memoized so each bot's tool list is byte-identical every request. Unknown model ids set via
  the API get Opus-class defaults. Switching a bot's model costs one cache miss; earlier
  thinking blocks are silently ignored by the new model (not an error). Caveat, not verified
  against the API: switching a bot to Haiku after it used dynamic web tools leaves those result
  blocks in its history.
- **Request shape** (current Opus/Sonnet/Fable/Haiku): `thinking: adaptive` (never
  `disabled`/`budget_tokens`), explicit `output_config.effort`, `tool_choice` auto only, streaming
  with `max_tokens=64000`, beta `compact-2026-01-12` (+ `server-side-fallback-2026-07-01` and
  `fallbacks="default"` only where `config.use_fallbacks(model)`). `eager_input_streaming` only
  on the JSON-schema tools.
- **Auth (`config.py`).** `_load_dotenv()` reads `.env` (no override of exported vars);
  `_normalize_auth()` sets `AUTH_MODE`. Two credentials can coexist: `ANTHROPIC_API_KEY` (API key)
  and `CLAUDE_CODE_OAUTH_TOKEN`; `OPENBOT_USE_API_KEY` on/off picks one (unset = API key if
  present). It never falls back silently; a missing choice sets `AUTH_PROBLEM` (shown in
  `/api/health` and the UI). Exactly one of `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` is left in
  the environment so the SDK can't send both. A Claude Code OAuth token (`sk-ant-oat01-…`) is sent as a
  Bearer token (`ANTHROPIC_AUTH_TOKEN`), never `x-api-key`; even if pasted into
  `ANTHROPIC_API_KEY` it is re-routed and the `x-api-key` var is cleared. OAuth requests add the
  `oauth-2025-04-20` beta, **prepend the Claude Code identity system block** (required — these
  tokens are scoped to Claude Code), and drop `fallbacks` (unsupported on that token). An API key
  keeps the full `server-side-fallback` path. The bot's own prompt stays the last (cached) system
  block in both modes. Note: a Claude Code subscription token metered through the user's plan.
- **Approval is an allowlist**, not a denylist: a bash command auto-runs only when it is one
  read-only executable with no shell operators. `schedule_routine` is always gated.
- **Path confinement**: every editor/memory path is resolved and checked with `is_relative_to`
  against the bot's directory. The memory tool addresses its dir as `/memories`.
- **Terminology: "bot", not "agent".** The user's choice. A bot = name + role + frozen system
  prompt + autonomy. Conversations (the `sessions` table) are a bot's threads. Don't
  introduce "agent" in user-facing text or tool names.
- **Bot-to-bot messaging** (`Agent._message_bot`). `message_bot` creates a conversation on the
  target (`origin='delegation'`, `parent_session`, `depth+1`), runs it to completion **on the
  caller's thread**, and returns the target's final text as the tool result. `notify_bot` does
  the same but starts the run on a daemon thread and returns at once. `list_bots` shows
  teammates with roles. Depth past `MAX_DELEGATION_DEPTH` is refused, so two bots can't ping-pong
  forever. Re-entrancy is safe because every hop is a *new* conversation with its own lock.
  Messaging is not approval-gated; the target's own tool calls still go through its policy.
  **Report-back**: after every run of a delegation conversation, `_after_run` → `_report_back`
  delivers `[Message from your teammate bot 'X']: Update on the task… done / paused / error` plus
  the run's text to `parent_session` (trigger=True), so the delegator wakes and gives the user a
  status update. Skipped while a `message_bot` caller is blocked on that run (`Agent._awaited`),
  since it gets the answer as its tool result; a `message_bot` that came back paused reports later.
  The UIs strip the trailing `(Report back: …)` instruction from the peer card.
- **Schema migrations** live in `Store._migrate()` (ALTER TABLE ADD COLUMN when missing). Add
  new columns there as well as in `SCHEMA`, so existing `data/` databases keep working. Don't
  index a migrated column in `SCHEMA` (it runs before `_migrate`).
- **Inbox, not direct appends.** User and peer text goes through `Agent.deliver()` into the
  `inbox` table; `run()` appends it at a safe point. Appending while a turn's tool calls are
  unanswered breaks the API's tool_use→tool_result pairing. `run()` never drains while the
  conversation is paused — **paused means open `pending` rows (`Agent._paused`), not the
  status string**, which still says `awaiting_*` when `resolve()` calls `run()` to resume. It
  re-checks the inbox before releasing its lock, and
  `_repair_dangling_tool_use` answers orphaned tool calls (max_tokens cut-off, refusal, crash)
  with error results before new text. `trigger=False` items are context only: they wait and
  are appended, in order, the next time the bot runs.
- **Group chats = N per-bot transcripts + one display log** (`group_log`). Every message is
  delivered as `"[Speaker]: text"` to every other member; only addressed bots are triggered
  (@Name, @everyone/@all, else the lead for user messages). A bot's reply is everything it said
  during one run (`assistant_text_since`), posted by `_after_run`. Bot→bot mentions are capped
  at `GROUP_MAX_BOT_TURNS` per user message, then a system notice. Each member's first message
  is a framing note telling it how the group works; bots hand off with @Name in groups, and
  `message_bot` stays the DM/delegation mechanism. Keep both: don't unify them.
- **Approvals show where the user asked** (`server._approval_places`). A pending item in a
  delegation session also belongs to every chat up its `parent_session` chain (the requesting
  bot's DM, or the group the request came from). `publish` fans `pending`/`pending_resolved`
  out to all of them; `/api/bots/{id}/dm` and `/api/groups/{id}` list them with `bot`,
  `requested_by`, `task` and `home` (the root chat). `/api/sidebar` adds `needs_you` (each item
  once, across everything); per-chat badges count every chat it shows in.
- **SSE channels**: the agent publishes per session; `server.publish` re-tags and fans out to
  `bot:<id>` (DM + delegations + routines), `group:<id>`, and `sidebar`.

- **MCP connectors** (`connectors.py`): one long-lived `ClientSession` per connector on a
  background event-loop thread, connected lazily on a bot's first turn. Tools are exposed as
  `<Connector>__<tool>` and sorted, so the tool list stays deterministic for the prompt cache.
  Approval comes from the server's `readOnlyHint` (read-only runs; else gated unless Auto).
  Creating/editing/testing/deleting a connector is loopback-only; secrets are never returned.

- **Secrets** (`vault.py`): named API keys/passwords bots *use* but never *see*. SQLite holds
  name (= env var name, `config.validate_secret_name`), description and grants (`bot_secrets`);
  the value is in the macOS Keychain (service per data dir, account = secret id), written and
  read only via `/usr/bin/security` (`-i` on stdin so the value is never on argv; stored as
  `b64:` because `-w` hex-encodes non-ASCII). `OPENBOT_SECRETS_BACKEND=memory` for tests (set in
  `tests/conftest.py`) and `openbot-ui-check`. Bots get `list_secrets` and `run_with_secrets`
  (bash with the named secrets in env), which is **always gated, even on Auto**; plain `bash`
  never gets secrets (`env`/`printenv` are auto-run). `Agent._execute` scrubs every secret value
  (≥4 chars) from **every** tool result before it is staged, since transcripts are append-only;
  encoded copies (base64 etc.) aren't caught, which is why the command needs approval. All
  `/api/secrets` writes, grants included, need loopback **or HTTPS** (the iPhone); values are
  never returned. The Keychain service name hashes `DATA_DIR`, so moving the data dir orphans
  the stored values.
- **Website logins** = a secret with `domains` (+ `username`, shown to bots; the value is the
  password). Bots sign in through a **browser connector** (`connectors.browser=1`, preset
  "Web browser" = Playwright MCP with `--user-data-dir ${BOT_DIR}/browser`). Browser connectors
  are **per bot** (`conn_key`/`for_bot`): one connection and profile per bot, so cookies never
  cross grants. The bot types `{{NAME.password}}` / `{{NAME.username}}`; `Agent._call_connector`
  allows placeholders only in `browser_type.text` and `browser_fill_form.fields[].value`, asks
  the browser for `location.href` (its own `browser_evaluate` call, never a URL remembered from
  earlier results), checks `host_matches` (domain or subdomain), and only then fills the value
  into the outgoing call; the stored tool_use keeps the placeholder. After each browser result a
  one-line hint names a saved login for the current site. Playwright prints `- Page URL` only
  when the page changed, so the check reads the `### Result` value first.
- **HTTPS (LAN mode)**: `run.sh` starts `python -m openbot.serve` (not the uvicorn CLI): HTTP on
  127.0.0.1:PORT always, plus HTTPS on HOST:`OPENBOT_TLS_PORT` (8743) when HOST isn't loopback.
  Nothing on the network is plain HTTP. Two `uvicorn.Server`s, one app; only the first runs the
  lifespan; signals are handled in `serve.main`. Self-signed EC cert in `data/tls/`
  (`tls.ensure_cert`, 825 days); `/api/pairing` returns the https URLs and `cert_sha256`. The apps
  pin it (`CertPinner`: trust on first connect, Keychain, "Forget certificate" in Connection).
  Connectors stay loopback-only even over HTTPS (they configure commands the server runs).

## Roadmap (not built)

Docker sandbox for bash; routine learning from a recorded transcript; editing a bot's role
after creation; native macOS/iOS SwiftUI client over the same API with APNs pushes for
approvals; Slack/Discord adapters.

## Memory

- **Two roots, one tool.** `/memories/...` is the bot's private folder
  (`data/bots/<id>/memories`); `/memories/team/...` is **team memory** shared by every bot
  (`data/team/memories`). Routing lives in `tools.run_memory` via `_team_rel` (paths are
  normalized first, so `./team/x` or `a/../team/x` can't dodge it). `team` is reserved: a private
  folder never gets a real `team/` dir, and `view /memories` lists `team/` as a virtual entry.
  Moving a note between private and team is refused (it crosses a trust boundary).
- **Locking.** `tools.root_lock(root)`: one lock per folder (workspace, private memories, team),
  held by every editor/memory op and the Memory API's writes. Per-file locks wouldn't cover
  rename or listings. A bot can run in its DM and a group at once, so this matters.
- **Memory API** (`/api/memory/{scope}`, `.../file`): scope is exactly `team` or an existing bot
  id (never path-shaped); paths go through `tools._confine`, must be relative, no dotfiles, 200 KB
  cap, UTF-8 only. UI: Memory panel in the web UI (bot header + sidebar "Team memory") and
  `MemorySheet` in the apps (bot header brain button, sidebar menu, `openbot://memory/<scope>`).
- The prompt template tells bots what goes where; template changes reach existing bots via
  `refresh_prompt` at startup (one cache miss each).

## Native apps (`apple/`)

One Xcode project, one multiplatform SwiftUI target (`OpenBot`, macOS 14+ / iOS 17+), hand-written
`project.pbxproj` (objectVersion 77) with a **file-system-synchronized** `OpenBot/` folder: new
Swift files are picked up automatically, never edit the pbxproj to add files. `Config/Info.plist`
lives outside the synced folder on purpose (duplicate-output error otherwise). Swift 5 language
mode. No App Sandbox on macOS (the app runs `run.sh`).

- **Thin client.** Routing, approvals, groups all stay on the server. The only logic ported is
  display folding: `Core/Transcript.swift` mirrors the web UI's `buildItems`. Message content and
  tool inputs decode as `JSONValue` (never per-block structs) so new block types can't crash it.
  Models use explicit CodingKeys (no snake_case strategy: it would rewrite keys inside payloads).
- **Secrets**: `SecretsSheet` ("Logins & keys", sidebar + menu, `openbot://secrets`); values are
  write-only `SecureField`s.
- **Auth.** `TokenGate` middleware: loopback is exempt; anything else needs
  `Authorization: Bearer <token>` (`config.access_token()`, from `OPENBOT_TOKEN` or the generated
  owner-only `data/access_token`). `GET /api/pairing` answers loopback only. The token is never
  put in a URL, including the SSE stream (`URLSession.bytes` sets the header). A reverse proxy or
  tunnel on the same machine would make all traffic look like loopback.
- **LAN mode** = `OPENBOT_HOST=0.0.0.0 ./run.sh start` (adds the HTTPS listener); default stays
  127.0.0.1. The iPhone refuses a non-loopback `http://` address. The Mac app's
  "Allow iPhone on this Wi-Fi" toggle sets it and restarts.
- **Mac**: `MenuBarExtra` (status, start/stop/restart via `ServerController` → `run.sh` with an
  explicit PATH incl. /usr/sbin for lsof, needs-you list, Pair iPhone), local notifications when
  sidebar pending counts rise. **iPhone**: opens on the bot list; no notification prompt (push
  needs APNs, roadmap).
- Dev hooks: `openbot://main|bot/<id>|group/<id>` and launch arg `-OpenBotOpen <same>`.
- Build/check: `xcodebuild -project apple/OpenBot.xcodeproj -scheme OpenBot -destination
  'platform=macOS' build` and `-destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO`.

## Operating this Mac (`macos.py`, `browser_host.py`)

- **Per-bot switch** `bots.mac_control` (default off; turning it on is loopback-only). Bots with it
  get two extra tools from `tools.mac_tools(model)`: `mac` (apps/URLs/files/AppleScript) and the
  computer-use tool. Which computer tool depends on `config.MODELS[...]["computer"]`: 5.5 models
  take `computer_toolset_20260801` (no beta; each tool_use is named after the action and carries
  `toolset_name: "computer"`, and its tool_result **must echo `toolset_name`**); Fable 5.1 takes
  `computer_20251124` + beta `computer-use-2025-11-24`. `_dispatch` normalizes both to
  `name="computer", input={"action": ...}` (pending rows store that shape); `_flush_staged` and
  `_repair_dangling_tool_use` add `toolset_name` from the last assistant turn's blocks.
- **Order matters on a screen.** Within a turn, once a screen action waits for approval or fails,
  later screen actions get an error result instead of running.
- **Approvals**: `macos.LOOK_ACTIONS` (screenshot, zoom, cursor_position, wait, mouse_move,
  scroll) and `mac` list_apps/frontmost_app run freely; everything else is gated unless Auto.
- **Images in results**: `staged_results.is_json` lets a staged result be a list of blocks
  (screenshots, JPEG, scaled to fit 1280x800). Image results skip secret scrubbing. Coordinates
  are screenshot pixels, mapped to screen points (main display only).
- **Permissions**: the server process needs Screen Recording + Accessibility (`/api/mac`); errors
  tell the bot to ask the user instead of retrying. pyobjc (Quartz) posts the input events.
- **Google Chrome is the only browser** (the user's rule). `macos.py`: `open_url` always uses
  Chrome; other browsers (any app Launch Services lists for https, except `com.google.Chrome`) are
  refused by open_app/focus_app/open_file/AppleScript, and screen input is refused while one is
  frontmost. `browser_host` only launches Google Chrome. The prompt template says so too.
- **Live browser**: Open Bot starts each bot's headless Chrome (`--remote-debugging-port=0`,
  profile `data/bots/<id>/browser`) and the Browser connector attaches with
  `--cdp-endpoint ${BOT_BROWSER}`. `/api/bots/{id}/browser/stream` is SSE of CDP screencast
  frames. Leftover Chromes (SingletonLock pid) are stopped on launch; all stop at exit.
