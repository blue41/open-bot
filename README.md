# Open Bot

A self-hosted team of always-on AI bots that runs on your Mac. You create a **main bot** (chief
of staff) and **specialists** with their own roles and models, chat with each one or put them in
**group chats**, and they work in their own sandboxed workspaces. They remember things across
conversations, run routines on a schedule, hand work to each other, and stop to ask you before
doing anything risky.

Use it from the **web UI**, a native **Mac app** (with a menu bar control), or the **iPhone app**
on the same Wi-Fi. Built on Claude.

> **Status: v0.1.0, the first milestone.** It works end to end on one Mac. See [Roadmap](#roadmap).

## Features

- **Bots, not sessions.** Each bot has one continuous chat, like texting a coworker. Message it
  any time. If it's busy, your message waits in a queue until it's free.
- **A main bot plus specialists.** Name them, give each a role, and pick a model per bot (Fable 5.1,
  Opus 5.5, Sonnet 5.5 or Haiku 5.5). Presets include Scout (research), Inbox, Builder and Ops.
- **Bots work together.** They can ask a teammate and wait for the answer, or hand off and move
  on. Delegation is capped at 3 hops.
- **Group chats.** Everyone sees every message. Unaddressed messages go to the main bot, `@Name`
  brings a bot in, `@everyone` wakes them all, and bots hand off with @mentions (capped at 6 bot
  replies per message you send).
- **Real work, safely.** Each bot has a private workspace with a shell, a file editor and web
  search. Read-only shell commands run on their own. Anything else waits for your **Approve or
  Deny**, unless you switch that bot to **Auto**.
- **Memory you can see.** Each bot keeps private notes, and **team memory** is shared by every
  bot: tell one bot your preferences and the whole team knows. Read, edit or delete any note
  from the **Memory** panel.
- **Connectors.** Give bots tools from other apps through MCP: GitHub (hosted or local in
  Docker), a folder on your Mac, or any MCP server by command or URL. Tick which bots get each
  one. Read-only tools run on their own; anything else asks you first unless the bot is on Auto.
- **Watch them browse.** A bot with the Browser connector gets its own headless Chrome; click
  **Watch** in its header (or just let it start browsing) to see the page live in a side panel.
- **Use this Mac.** Turn it on per bot to let it operate your real Mac: open apps, URLs and files,
  run AppleScript, take screenshots, and click and type on the screen (Claude computer use).
  Looking is free; anything that clicks, types or changes things asks you first (the approval
  shows a screenshot with the exact spot marked), unless the bot is on Auto. Needs macOS
  **Screen Recording** and **Accessibility** permission for the app that runs the server.
- **Chrome only.** Google Chrome is the only browser bots use: links open in Chrome, other
  browsers can't be opened or scripted, and bots can't click or type while another browser is in front.
- **Approvals where you asked.** If a teammate a bot asked for help needs your approval, the card
  shows up right in the chat you started from (and in the group, for group requests), with who's
  asking and for which task. A **Needs you** list at the top of the sidebar collects everything
  waiting on you; the browser tab shows the count.
- **Routines.** Ask for recurring jobs ("every weekday at 9…") that run on a schedule.
- **Clear replies.** Each answer folds its reasoning and tool steps ("✓ Ran 3 steps · memory,
  bash") behind a click, so the chat stays readable and nothing is hidden.

## Quick start

Requires macOS (or Linux for the server and web UI) and Python 3.11+.

```bash
git clone <this repo> open-bot && cd open-bot
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env        # then put one credential in .env (see below)
./run.sh start              # runs in the background
```

Open **http://127.0.0.1:8765**. On first start you get a main bot named **Chief**; rename it, or
any bot, with the ✎ next to its name.

**Credentials (`.env`).** You can keep both credentials in `.env`; `OPENBOT_USE_API_KEY` picks one.

| Value | What it is |
|---|---|
| `ANTHROPIC_API_KEY=sk-ant-api03-…` | A Claude API key, billed to your API account. The main way going forward. |
| `CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-…` | A Claude Code OAuth token, billed to your Claude subscription. Good for testing; an always-on bot will use that quota. |
| `OPENBOT_USE_API_KEY=on` / `off` | `on` uses the API key, `off` the Claude Code token. Unset: the API key if present, otherwise the token. It never silently switches: if the one it picks is missing, the UI says so. |

Restart after changing any of these (`./run.sh restart`). The footer shows which one is in use.
An older `.env` with the Claude Code token in `ANTHROPIC_API_KEY` keeps working.

**Server control** (all commands return immediately; the server runs in the background):

```bash
./run.sh start | stop | restart | status | logs
```

After pulling new code, use `./run.sh restart`.

## Mac and iPhone apps

Open `apple/OpenBot.xcodeproj` in Xcode (16+), choose **My Mac** or an iPhone, and press **Run**.

**Mac app**
- The same bots, groups and chats in a native window.
- A **menu bar icon** that starts, stops and restarts the server, shows who needs you, and
  sends a notification when a bot is waiting for your approval.
- **Pair iPhone** shows the address and access token your phone needs.

**iPhone app (same Wi-Fi)**
1. In the Mac menu bar, turn on **Allow iPhone on this Wi-Fi**, then open **Pair iPhone…**.
2. In Xcode, select your iPhone and set **Signing & Capabilities → Team** to your Apple ID (a
   free account works for 7 days per install), then Run.
3. In the iPhone app, enter the server address and access token from **Pair iPhone**.

## Security

- **This Mac only, by default.** The server listens on 127.0.0.1 unless you turn on iPhone
  access (`OPENBOT_HOST=0.0.0.0`).
- **Access token for everything else.** Any request that doesn't come from this Mac must send
  `Authorization: Bearer <token>`. The token is generated on first use in `data/access_token`
  (owner-only) or set with `OPENBOT_TOKEN`. The apps store it in the Keychain and never put it
  in a URL. To rotate it, delete `data/access_token` and restart.
- **Approval gate.** Shell commands run without asking only if they are a single read-only
  program with no pipes or redirects (`ls`, `cat`, `git status`, …). Creating a routine always
  asks.
- **Connectors are configured on this Mac only.** A connector runs a command or holds a token,
  so adding, editing, testing or removing one is refused from the iPhone app or any remote
  client, even with the access token. The apps can only choose which bots use a connector.
  Secrets are stored in the local database and never returned by the API.
- **Operating this Mac is opt-in, per bot,** and can only be turned on from the Mac itself
  (the iPhone app can turn it off). Screenshots of your screen are sent to Claude and kept in the
  bot's transcript; secrets on screen can't be scrubbed from images. Only one bot drives the
  mouse and keyboard at a time.
- **Confined files.** Each bot's file and memory tools can't reach outside its own folder.
- **Caveat.** If you put a reverse proxy or tunnel on the same Mac, every request looks local
  and skips the token check. Don't expose the server that way without adding your own auth.
- Secrets (`.env`, `data/`) are gitignored.

## How it works

```
 Web UI ─┐                        ┌─ bash / file editor → the bot's workspace folder
 Mac app ┼─ REST + live events ─▶ FastAPI ─▶ Agent loop ─▶ Claude ─┼─ memory → the bot's memories folder
 iPhone ─┘   (token if not local)      │                       ├─ web search / fetch (server-side)
                                       │                       ├─ ask you · approve/deny
                                       │                       └─ message / notify teammates
                                       └─ scheduler → runs due routines
```

- **Storage:** SQLite in `data/`. Transcripts are append-only.
- **Agent loop:** a hand-written loop that can pause for your approval, survive restarts,
  and resume where it left off. Messages that arrive while a bot is mid-task wait in an inbox
  and are delivered at a safe point.
- **Group chats:** each member bot keeps its own transcript; the group view is a shared log.
- **Models:** each bot's requests are shaped for its model. For example, Haiku gets the basic
  web tools and no refusal fallback.

### Project layout

```
openbot/            Python server
  server.py         API routes, live-event channels, token gate, scheduler
  agent.py          agent loop, inbox, bot-to-bot messaging, group routing
  tools.py          tool definitions and executors
  policy.py         approval allowlist
  store.py          SQLite storage and migrations
  config.py         settings, credentials, model table
  connectors.py     MCP connectors: one long-lived client per connector
  static/index.html web UI
apple/              SwiftUI app for macOS + iOS (one Xcode project)
design/             the UI design this is built from (Claude Design export)
tests/              pytest suite (no API calls)
run.sh              start / stop / restart / status / logs
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | none | Claude API key |
| `CLAUDE_CODE_OAUTH_TOKEN` | none | Claude Code OAuth token |
| `OPENBOT_USE_API_KEY` | auto | `on` = API key, `off` = Claude Code token |
| `OPENBOT_MODEL` | `claude-opus-5-5` | Model for bots that don't pick their own |
| `OPENBOT_PORT` | `8765` | Server port |
| `OPENBOT_HOST` | `127.0.0.1` | `0.0.0.0` to allow the iPhone app on your Wi-Fi |
| `OPENBOT_TOKEN` | generated | Access token for remote clients |
| `OPENBOT_DATA` | `./data` | Database, bot workspaces, logs |

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` · `/api/models` | status; the models a bot can use |
| GET | `/api/sidebar` | bots (main first) and groups, with status and needs-you counts |
| GET/POST · PATCH | `/api/bots` · `/api/bots/{id}` | list or create bots; set name, role, model, autonomy, main |
| GET · POST | `/api/bots/{id}/dm` · `/api/bots/{id}/messages` | a bot's chat; send it a message |
| GET/POST · GET · POST | `/api/groups` · `/api/groups/{id}` · `/api/groups/{id}/messages` | group chats |
| GET | `/api/events?channel=` | live events: `bot:<id>`, `group:<id>`, `sidebar` |
| GET · POST | `/api/pending` · `/api/pending/{id}` · `/api/pending/{id}/answer` | approvals and questions |
| GET/POST · POST · PATCH · DELETE | `/api/routines` … | routines |
| GET · PUT · DELETE | `/api/memory/{team or bot id}` · `.../file?path=` | read and edit memory |
| GET · POST · PATCH · DELETE | `/api/connectors` · `/api/connectors/{id}` · `.../test` · `/api/connector-presets` | MCP connectors (changes: this Mac only) |
| GET | `/api/pairing` | address + token for the iPhone app (this Mac only) |

## Development

```bash
.venv/bin/pytest                    # 90 tests, no API calls (the model is faked)
xcodebuild -project apple/OpenBot.xcodeproj -scheme OpenBot -destination 'platform=macOS' build
xcodebuild -project apple/OpenBot.xcodeproj -scheme OpenBot -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build
```

`CLAUDE.md` documents the design decisions in depth (append-only transcripts, the inbox,
group routing, the token gate, per-model request shaping) for anyone changing the code.

## Roadmap

- Push notifications on iPhone when a bot needs you (APNs).
- QR code pairing; access away from home (Tailscale).
- Tool steps in group-chat replies.
- A Docker sandbox for bots' shell commands.
- Slack and Discord adapters; teaching a routine by doing it once.
