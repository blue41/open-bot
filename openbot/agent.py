"""The agent loop.

A manual loop (not the SDK tool runner) on purpose: a session must be able to stop at an
approval or a question, survive HTTP round-trips and process restarts, and resume from the
persisted transcript. A runner generator can't be serialized, and the Python runner also
doesn't auto-resume `pause_turn` from server tools. See CLAUDE.md.

Transcript rules (preserved thinking on Opus 5.5): append-only, always store the full
`response.content`, never rewrite an earlier turn. All tool_results for one assistant turn go
back in a single user message - partial results are staged until every gated call resolves.
"""

import json
import logging
import re
import threading
from datetime import datetime
from typing import Callable

import anthropic
from croniter import croniter

from . import config, macos, policy, tools
from .connectors import manager as connectors
from .store import Store, now_iso
from .vault import PLACEHOLDER as LOGIN_PLACEHOLDER, SecretError, fill as fill_logins, host_matches, host_of, placeholders, vault

log = logging.getLogger("openbot.agent")

Publisher = Callable[[str, dict], None]


class Agent:
    def __init__(self, store: Store, publish: Publisher):
        self.store = store
        self.publish = publish
        self._client: anthropic.Anthropic | None = None
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._group_hops: dict[str, int] = {}
        self._group_hops_lock = threading.Lock()
        self._awaited: set[str] = set()  # delegations a message_bot caller is blocked on right now

    # ---- infrastructure -----------------------------------------------------
    def _lock(self, session_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(session_id, threading.Lock())

    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()
        return self._client

    def _status(self, session_id: str, status: str) -> None:
        self.store.set_session_status(session_id, status)
        self.publish(session_id, {"type": "status", "status": status})

    def _fail(self, session_id: str, message: str) -> None:
        log.error("session %s: %s", session_id, message)
        self.publish(session_id, {"type": "error", "message": message})
        self._status(session_id, "error")

    # ---- entry points ---------------------------------------------------------
    def _paused(self, session_id: str) -> bool:
        """Waiting on a human = has open approval/question rows. Not the status string, which
        stays 'awaiting_*' until the resumed run overwrites it."""
        return bool(self.store.list_pending(session_id))

    def deliver(self, session_id: str, text: str, trigger: bool = True) -> None:
        """Hand a message to a conversation. The only way user/peer text enters an existing transcript.

        Messages always go through the inbox and are appended by run() at a safe point - never
        between an assistant tool_use and its tool_result, which the API rejects. trigger=False
        delivers context only (a group message not addressed to this bot): it waits in the inbox
        and is appended, in order, the next time the bot runs.
        """
        self.store.enqueue_inbox(session_id, text, trigger)
        self.publish(session_id, {"type": "queued", "text": text})
        if trigger:
            threading.Thread(target=self.run, args=(session_id,), daemon=True).start()

    def run(self, session_id: str) -> bool:
        """Drive the session until it ends its turn, pauses for a human, or errors.

        Returns False without doing anything if another thread is already running it; that run
        picks up anything new in the inbox before it releases the lock.
        """
        lock = self._lock(session_id)
        if not lock.acquire(blocking=False):
            return False
        try:
            while not self._paused(session_id):
                before = self.store.last_message_id(session_id)
                self._run_once(session_id)
                try:
                    self._after_run(session_id, before)
                except Exception:  # noqa: BLE001 - a broadcast failure must not kill the run loop
                    log.exception("post-run hook failed for %s", session_id)
                if not self.store.inbox_has_trigger(session_id):
                    break
        finally:
            lock.release()
        # A message can land between the last inbox check and the release; don't strand it.
        if not self._paused(session_id) and self.store.inbox_has_trigger(session_id):
            return self.run(session_id)
        return True

    def _run_once(self, session_id: str) -> None:
        self._repair_dangling_tool_use(session_id)
        self._drain_inbox(session_id)
        try:
            if not config.has_credentials():
                self._fail(session_id, config.AUTH_PROBLEM or (
                    "No Anthropic credentials found. Put ANTHROPIC_API_KEY (API key) or "
                    "CLAUDE_CODE_OAUTH_TOKEN (Claude Code token) in .env, then restart the server."))
                return
            self._loop(session_id)
        except anthropic.AuthenticationError:
            var = "CLAUDE_CODE_OAUTH_TOKEN" if config.AUTH_MODE == "oauth" else "ANTHROPIC_API_KEY"
            self._fail(session_id, f"Anthropic rejected the credential. Check {var} in .env and restart the server.")
        except anthropic.RateLimitError:
            self._fail(session_id, "Rate limited by the API. Wait a moment and send another message to continue.")
        except anthropic.APIStatusError as e:
            self._fail(session_id, f"API error {e.status_code}: {e.message}")
        except anthropic.APIConnectionError:
            self._fail(session_id, "Could not reach the Anthropic API (network error).")
        except Exception as e:  # noqa: BLE001 - surface anything else to the UI
            log.exception("session %s crashed", session_id)
            self._fail(session_id, f"{type(e).__name__}: {e}")

    def _drain_inbox(self, session_id: str) -> None:
        for item in self.store.drain_inbox(session_id):
            stored = self.store.append_message(session_id, "user", item["text"])
            self.publish(session_id, {"type": "message", "message": stored})

    def _repair_dangling_tool_use(self, session_id: str) -> None:
        """If a run ended with tool calls that were never answered (cut off at max_tokens, a
        refusal mid-call, a crash), answer them with errors so the transcript stays valid.
        Appends only - never edits the earlier turn."""
        msgs = self.store.get_messages(session_id)
        if not msgs or msgs[-1]["role"] != "assistant" or self.store.list_pending(session_id):
            return
        ids = [b["id"] for b in msgs[-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
        if not ids:
            return
        staged = {s["tool_use_id"]: s for s in self.store.pop_staged(session_id)}
        toolsets = {b["id"]: b["toolset_name"] for b in msgs[-1]["content"]
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("toolset_name")}
        results = []
        for i in ids:  # keep any result that really ran; error only the ones that didn't
            s = staged.get(i)
            echo = {"toolset_name": toolsets[i]} if i in toolsets else {}
            if s:
                results.append({"type": "tool_result", "tool_use_id": i, "content": s["content"],
                                **({"is_error": True} if s["is_error"] else {}), **echo})
            else:
                results.append({"type": "tool_result", "tool_use_id": i, "is_error": True,
                                "content": "Not executed: the previous run was interrupted.", **echo})
        self.store.append_message(session_id, "user", results)

    def _after_run(self, session_id: str, before_id: int) -> None:
        session = self.store.get_session(session_id)
        if session["origin"] == "delegation":
            self._report_back(session, before_id)
            return
        if session["origin"] != "group":
            return
        text = self.store.assistant_text_since(session_id, before_id)
        if text:
            self._group_broadcast(session["group_id"], text, speaker=self.store.get_bot(session["bot_id"]))

    def _report_back(self, session: dict, before_id: int) -> None:
        """Tell the delegating bot how a delegation went, so it can give the user a status update.

        Skipped while a message_bot caller is blocked on this run: it gets the answer as its tool
        result. Everything else (notify_bot, or a message_bot that came back paused and finished
        later) is delivered to the parent conversation and wakes it.
        """
        parent = session.get("parent_session")
        if not parent or session["id"] in self._awaited or not self.store.get_session(parent):
            return
        name = self.store.get_bot(session["bot_id"])["name"]
        text = self.store.assistant_text_since(session["id"], before_id)
        if len(text) > 4000:
            text = text[:4000] + "\n[...truncated]"
        status = session["status"]
        if status in ("awaiting_approval", "awaiting_user"):
            what = "waiting on the user" + (" to approve an action" if status == "awaiting_approval" else " to answer a question")
            head = f"Update on the task you sent me (conversation {session['id']}): I'm paused, {what} in my DM."
        elif status == "error":
            head = f"Update on the task you sent me (conversation {session['id']}): I hit an error and stopped."
        else:
            head = f"Update on the task you sent me (conversation {session['id']}): done."
        body = head + (f"\n\n{text}" if text else "")
        self.deliver(parent, f"[Message from your teammate bot '{name}']: {body}\n\n"
                             f"(Report back: give the user a short status update on what {name} did. "
                             f"Don't reply to {name} unless more work is needed.)")

    def resolve(self, pending_id: str, decision: str, reply: str | None = None) -> dict:
        """Resolve an approval ('approve'/'deny') or answer a question, then continue if ready."""
        item = self.store.get_pending(pending_id)
        if not item or item["status"] != "pending":
            raise ValueError("No such open approval")
        session = self.store.get_session(item["session_id"])
        bot = self.store.get_bot(session["bot_id"])
        session_id = item["session_id"]

        if item["kind"] == "question":
            content, is_error, status = (reply or "").strip() or "(no answer)", False, "answered"
        elif decision == "approve":
            content, is_error = self._execute(item["tool_name"], item["tool_input"], bot, session_id)
            status = "approved"
        else:
            content, is_error, status = "The user declined this action. Do not retry it; adapt your approach.", True, "denied"

        self.store.stage_result(session_id, item["tool_use_id"], item["position"], content, is_error)
        self.store.resolve_pending(pending_id, status)
        self.publish(session_id, {"type": "pending_resolved", "id": pending_id, "status": status})
        if self._flush_staged(session_id):
            self.run(session_id)
        return {"session_id": session_id, "ready": self.store.get_session(session_id)["status"] != "awaiting_approval"}

    def preflight(self) -> dict:
        """Make the smallest possible real request to confirm the credential authenticates.

        Exercises the live auth path (Bearer + oauth beta + Claude Code identity for OAuth, or
        x-api-key for an API key). Any non-exception response — even a max_tokens stop — means
        auth succeeded; only HTTP/connection errors mean it didn't.
        """
        if not config.has_credentials():
            return {"ok": False, "detail": config.AUTH_PROBLEM or "No credentials found. Add one to .env and restart the server."}
        system_blocks = []
        if config.AUTH_MODE == "oauth":
            system_blocks.append({"type": "text", "text": config.CLAUDE_CODE_IDENTITY})
        system_blocks.append({"type": "text", "text": "You are a connectivity probe."})
        try:
            resp = self.client().beta.messages.create(
                model=config.MODEL,
                max_tokens=32,
                betas=config.request_betas(config.MODEL),
                system=system_blocks,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            )
            return {"ok": True, "detail": f"Authenticated via {config.AUTH_MODE}; {config.MODEL} responded ({resp.stop_reason})."}
        except anthropic.AuthenticationError as e:
            return {"ok": False, "detail": f"Auth rejected (401): {e.message}"}
        except anthropic.PermissionDeniedError as e:
            return {"ok": False, "detail": f"Permission denied (403): {e.message}"}
        except anthropic.APIStatusError as e:
            return {"ok": False, "detail": f"API error {e.status_code}: {e.message}"}
        except anthropic.APIConnectionError:
            return {"ok": False, "detail": "Could not reach the Anthropic API (network error)."}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"{type(e).__name__}: {e}"}

    # ---- the loop -------------------------------------------------------------
    def _loop(self, session_id: str) -> None:
        session = self.store.get_session(session_id)
        bot = self.store.get_bot(session["bot_id"])
        messages = self.store.api_messages(session_id)
        if not messages or messages[-1]["role"] != "user":
            # Nothing to answer (e.g. still waiting on an approval).
            return
        self._status(session_id, "running")
        client = self.client()
        turns = 0

        while True:
            turns += 1
            if turns > 200:
                self._fail(session_id, "Stopped after 200 model turns in one run.")
                return

            response = self._stream_turn(client, bot, messages, session_id)
            content = response.model_dump(mode="json", exclude_none=True)["content"]
            stored = self.store.append_message(session_id, "assistant", content)
            messages.append({"role": "assistant", "content": content})
            self.publish(session_id, {"type": "message", "message": stored})
            u = response.usage
            self.publish(session_id, {
                "type": "usage",
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
                "cache_read_input_tokens": u.cache_read_input_tokens or 0,
                "cache_creation_input_tokens": u.cache_creation_input_tokens or 0,
                "stop_reason": response.stop_reason,
                "model": response.model,
            })
            # Healthy loop: cache_read grows every turn. If it is 0 past turn 1, a prefix changed.
            log.info("session %s turn %d model=%s stop=%s in=%s cache_read=%s cache_write=%s out=%s",
                     session_id, turns, response.model, response.stop_reason, u.input_tokens,
                     u.cache_read_input_tokens, u.cache_creation_input_tokens, u.output_tokens)

            if response.stop_reason == "pause_turn":
                continue  # server tool hit its iteration limit; re-send as-is
            if response.stop_reason == "refusal":
                detail = getattr(response.stop_details, "explanation", None) if response.stop_details else None
                self.publish(session_id, {"type": "error", "message": f"The model declined to continue. {detail or ''}".strip()})
                self._status(session_id, "idle")
                return

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                self._status(session_id, "idle")
                return
            if response.stop_reason == "max_tokens":
                self._fail(session_id, "Tool input was cut off at max_tokens; not executing it. Send a message to retry.")
                return

            paused = self._dispatch(tool_uses, bot, session_id)
            if paused:
                return
            self._flush_staged(session_id)
            messages = self.store.api_messages(session_id)

    def _connector_tools(self, bot: dict, session_id: str | None = None) -> list:
        """Tools from the bot's enabled connectors, connecting on first use. A connector that
        fails to connect is left out of this turn (with a notice) rather than failing the run."""
        out = []
        for spec in self.store.bot_connectors(bot["id"]):
            try:
                out += connectors.ensure(spec, bot["id"])
            except RuntimeError as e:
                log.warning("bot %s: %s", bot["name"], e)
                if session_id:
                    self.publish(session_id, {"type": "notice", "message": f"{e} Its tools are unavailable this turn."})
        return sorted(out, key=lambda t: t.wire)  # stable order keeps the prompt cache warm

    def _request_kwargs(self, bot: dict, messages: list[dict], extra_tools: list | None = None) -> dict:
        """One model request for this bot, shaped for the bot's own model.

        System prompt is frozen per bot; the explicit breakpoint caches tools + system together.
        A Claude Code OAuth token requires the identity block first; the bot's own prompt stays
        the last (cached) block either way. Tools, betas and fallbacks follow the model's
        capabilities (config.MODELS) so no bot sends a request its model rejects.
        """
        model = config.bot_model(bot)
        system_blocks = []
        if config.AUTH_MODE == "oauth":
            system_blocks.append({"type": "text", "text": config.CLAUDE_CODE_IDENTITY})
        system_blocks.append({"type": "text", "text": bot["system_prompt"], "cache_control": {"type": "ephemeral"}})
        kwargs = dict(
            model=model,
            max_tokens=config.MAX_TOKENS,
            system=system_blocks,
            tools=tools.tools_for(model) + (tools.mac_tools(model) if bot.get("mac_control") else [])
                  + [t.api_def() for t in (extra_tools or [])],
            messages=messages,
            thinking={"type": "adaptive", "display": "summarized"},
            output_config={"effort": config.EFFORT},
            cache_control={"type": "ephemeral"},  # automatic breakpoint for the growing tail
            betas=config.request_betas(model) + (
                ["computer-use-2025-11-24"] if bot.get("mac_control") and config.model_info(model).get("computer") == "20251124"
                else []),
            context_management={"edits": [{"type": "compact_20260112"}]},
        )
        if config.use_fallbacks(model):
            kwargs["fallbacks"] = "default"
        return kwargs

    def _stream_turn(self, client: anthropic.Anthropic, bot: dict, messages: list[dict], session_id: str):
        kwargs = self._request_kwargs(bot, messages, self._connector_tools(bot, session_id))
        json_retries = 0
        while True:
            try:
                with client.beta.messages.stream(**kwargs) as stream:
                    for event in stream:
                        self._relay(session_id, event)
                    return stream.get_final_message()
            except ValueError:
                # Unparseable tool JSON under eager streaming raised mid-stream; re-issue the turn.
                json_retries += 1
                if json_retries > 2:
                    raise
                self.publish(session_id, {"type": "notice", "message": "Retrying a malformed tool call."})

    def _relay(self, session_id: str, event) -> None:
        t = event.type
        if t == "text":
            self.publish(session_id, {"type": "text_delta", "text": event.text})
        elif t == "thinking":
            self.publish(session_id, {"type": "thinking_delta", "text": event.thinking})
        elif t == "content_block_start":
            block = event.content_block
            if block.type in ("tool_use", "server_tool_use"):
                name = f"computer · {block.name}" if getattr(block, "toolset_name", None) == "computer" else block.name
                self.publish(session_id, {"type": "tool_start", "name": name})
            elif block.type in ("web_search_tool_result", "web_fetch_tool_result"):
                self.publish(session_id, {"type": "tool_start", "name": block.type})

    # ---- tool dispatch ----------------------------------------------------------
    def _dispatch(self, tool_uses, bot: dict, session_id: str) -> bool:
        """Execute or gate each call. Returns True if the session is now waiting on a human."""
        paused_status: str | None = None
        screen_halt: str | None = None  # why later screen actions in this turn must not run
        for position, block in enumerate(tool_uses):
            name, tool_input, tool_use_id = block.name, block.input, block.id
            if not isinstance(tool_input, dict):
                self.store.stage_result(session_id, tool_use_id, position, '{"INVALID_JSON": "tool input was not an object"}', True)
                continue
            if getattr(block, "toolset_name", None) == "computer":  # computer_toolset: the name is the action
                name, tool_input = "computer", {**tool_input, "action": block.name}
            if name == "computer":
                # Screen actions only make sense in order: one that waits for approval or fails
                # stops the rest of the turn's screen actions (they'd act on a screen the bot
                # hasn't seen).
                if screen_halt:
                    self.store.stage_result(session_id, tool_use_id, position, screen_halt, True)
                    continue

            if name == "ask_user":
                try:
                    question = tools.validate_ask_user(tool_input)
                except tools.ToolError as e:
                    self.store.stage_result(session_id, tool_use_id, position, f"Error: {e}", True)
                    continue
                item = self.store.create_pending(session_id, tool_use_id, position, "question", name, tool_input, question)
                self.publish(session_id, {"type": "pending", "item": item})
                paused_status = "awaiting_user"
                continue

            reason = self._approval_reason(name, tool_input, bot)
            if reason:
                item = self.store.create_pending(session_id, tool_use_id, position, "approval", name, tool_input, reason)
                self.publish(session_id, {"type": "pending", "item": item})
                paused_status = paused_status or "awaiting_approval"
                if name == "computer":
                    screen_halt = ("Not executed: an earlier screen action in this turn is waiting for the user's "
                                   "approval. Take a new screenshot after it, then continue.")
                continue

            content, is_error = self._execute(name, tool_input, bot, session_id)
            self.store.stage_result(session_id, tool_use_id, position, content, is_error)
            if name == "computer" and is_error:
                screen_halt = "Not executed: an earlier computer action in this turn failed."

        if paused_status:
            self._status(session_id, paused_status)
            return True
        return False

    def _approval_reason(self, name: str, tool_input: dict, bot: dict) -> str | None:
        autonomy = bot.get("autonomy", "supervised")
        if name == "run_with_secrets":
            names = tool_input.get("secrets")
            granted = {x["name"] for x in self.store.bot_secrets(bot["id"])}
            if not isinstance(names, list) or not names or not set(map(str, names)) <= granted:
                return None  # it will only fail with an error; don't ask the user to approve that
        if name == "computer":
            action = str(tool_input.get("action"))
            if not bot.get("mac_control") or action in macos.LOOK_ACTIONS or autonomy == "autonomous":
                return None  # looking is free; without Mac access it only returns an error
            return f"Wants to {macos.describe(action, tool_input)} on your Mac's screen."
        if name == "mac":
            if not bot.get("mac_control") or tool_input.get("command") in macos.MAC_LOOK_COMMANDS or autonomy == "autonomous":
                return None
            return f"Wants to operate your Mac: {tools.describe_call(name, tool_input)}"
        ct = connectors.tool(name)
        if ct:
            if ct.read_only or autonomy == "autonomous":
                return None
            return f"{ct.connector_name} · {ct.name} can change things outside Open Bot."
        return policy.approval_reason(name, tool_input, autonomy)

    def _execute(self, name: str, tool_input: dict, bot: dict, session_id: str) -> tuple[str, bool]:
        """Run a tool, scrub every secret value from its result, then truncate it. Scrub here,
        before the result is staged (transcripts are append-only, so a leaked value could never be
        taken back), and before truncating, so a cut can't leave part of a value behind."""
        content, is_error = self._execute_raw(name, tool_input, bot, session_id)
        if isinstance(content, list):  # a screenshot: image blocks (images can't be scrubbed)
            return content, is_error
        try:
            return tools._truncate(vault.scrub(self.store, content)), is_error
        except Exception:  # noqa: BLE001 - if we can't check, don't risk passing a value through
            log.exception("secret scrubbing failed")
            return "Error: the result couldn't be checked for secrets, so it was withheld.", True

    def _execute_raw(self, name: str, tool_input: dict, bot: dict, session_id: str) -> tuple[str, bool]:
        dirs = config.bot_dirs(bot["id"])
        log.info("session %s exec %s: %s", session_id, name, tools.describe_call(name, tool_input))
        try:
            if name == "bash":
                return tools.run_bash(tool_input, dirs["workspace"]), False
            if name == "str_replace_based_edit_tool":
                return tools.run_editor(tool_input, dirs["workspace"]), False
            if name == "memory":
                return tools.run_memory(tool_input, dirs["memories"], config.team_memory_dir()), False
            if name == "schedule_routine":
                spec = tools.validate_schedule_routine(tool_input)
                next_run = croniter(spec["cron"], datetime.now()).get_next(datetime).isoformat(timespec="seconds")
                routine = self.store.create_routine(bot["id"], spec["name"], spec["cron"], spec["prompt"], next_run)
                self.publish(session_id, {"type": "routine_created", "routine": routine})
                return f"Routine '{spec['name']}' created (id {routine['id']}). Next run: {next_run}.", False
            if name == "list_bots":
                return self._list_teammates(bot), False
            if name == "list_secrets":
                return self._list_secrets(bot), False
            if name == "run_with_secrets":
                command, names = tools.validate_run_with_secrets(tool_input)
                env = vault.env_for(self.store, bot["id"], names)
                return tools.run_bash({"command": command}, dirs["workspace"], extra_env=env), False
            if name in ("message_bot", "notify_bot"):
                return self._message_bot(bot, session_id, tool_input, wait=(name == "message_bot"))
            if name in ("computer", "mac"):
                return self._operate_mac(name, tool_input, bot, session_id)
            if "__" in name:  # a connector tool; reconnect first if the server restarted since it was requested
                if not connectors.owns(name):
                    self._connector_tools(bot)
                if connectors.owns(name):
                    return self._call_connector(name, tool_input, bot)
            return f"Unknown tool {name!r}", True
        except (tools.ToolError, SecretError) as e:
            return f"Error: {e}", True
        except Exception as e:  # noqa: BLE001 - tool bugs become model-visible errors, not crashes
            log.exception("tool %s failed", name)
            return f"Error: {type(e).__name__}: {e}", True

    # ---- operating this Mac ----------------------------------------------------------
    last_screen: dict = {}  # bot id -> (base64 jpeg, iso time): the bot's latest screenshot, for the UI

    def _operate_mac(self, name: str, tool_input: dict, bot: dict, session_id: str):
        if not bot.get("mac_control"):
            return ("This bot isn't allowed to operate this Mac. The user can turn on 'Use this Mac' "
                    "for it in Open Bot."), True
        try:
            if name == "mac":
                return macos.mac(tool_input), False
            out = macos.computer(str(tool_input.get("action")), tool_input)
        except macos.MacError as e:
            return f"Error: {e}", True
        if isinstance(out, list) and tool_input.get("action") == "screenshot":
            self.last_screen[bot["id"]] = (out[0]["source"]["data"], now_iso())
            self.publish(session_id, {"type": "screen", "bot_id": bot["id"]})
        return out, False

    # ---- bot <-> bot messaging -----------------------------------------------------
    def _list_teammates(self, bot: dict) -> str:
        lines = []
        for other in self.store.list_bots():
            if other["id"] == bot["id"]:
                continue
            role = other.get("role") or "(no role description)"
            lines.append(f"- {other['name']}: {role}")
        return "Your teammates:\n" + "\n".join(lines) if lines else "You have no teammate bots yet."

    def _list_secrets(self, bot: dict) -> str:
        granted = self.store.bot_secrets(bot["id"])
        if not granted:
            return "The user hasn't given you any secrets. They can add them in Secrets and tick you."
        logins = [s for s in granted if s["domains"]]
        others = [s for s in granted if not s["domains"]]
        out = []
        if logins:
            out.append("Website logins. To sign in, open the site in your browser connector and type "
                       "{{NAME.username}} and {{NAME.password}} into the login form (browser_type or "
                       "browser_fill_form). They are filled in only on the listed sites:")
            out += [f"- {s['name']}: {', '.join(s['domains'])}"
                    + (f" · username {s['username']}" if s["username"] else "")
                    + (f" · {s['description']}" if s["description"] else "") for s in logins]
        if others:
            out.append("Keys for commands. Use them with run_with_secrets, as $NAME:")
            out += [f"- {s['name']}: {s['description'] or '(no description)'}" for s in others]
        return "\n".join(out)

    # Where a saved login may be typed: (target ref, element description, text) per form field.
    _FILL_SPOTS = {
        "browser_type": lambda a: [(a.get("target"), a.get("element"), a.get("text"))],
        "browser_fill_form": lambda a: [(f.get("target"), f.get("name"), f.get("value"))
                                        for f in a.get("fields") or [] if isinstance(f, dict)],
    }
    # Run on the target element itself: its own frame's URL (so a cross-site iframe on the right
    # page doesn't count) and whether it is a password field.
    _FIELD_PROBE = "(el) => JSON.stringify({type: (el.type || el.tagName || '').toLowerCase(), url: el.ownerDocument.location.href})"

    def _call_connector(self, wire: str, tool_input: dict, bot: dict) -> tuple[str, bool]:
        """Call a connector tool. On a browser connector, {{NAME.password}} / {{NAME.username}}
        placeholders are replaced with the saved login, but only in the text typed into a form
        field, and only after asking the browser about that very field: its frame must be on one
        of the login's sites, and a password only goes into a password field. The stored tool
        call keeps the placeholder; only the outgoing call carries the value."""
        t = connectors.tool(wire)
        names = placeholders(tool_input)
        if names:
            if not t.per_bot or t.name not in self._FILL_SPOTS:
                return ("Saved logins ({{NAME.password}}) can only be typed into a form field, with the "
                        "browser's browser_type or browser_fill_form."), True
            spots = [sp for sp in self._FILL_SPOTS[t.name](tool_input) if placeholders(sp[2])]
            stripped = {k: v for k, v in tool_input.items() if k not in ("text", "fields")}
            if placeholders(stripped) or any(placeholders([sp[0], sp[1]]) for sp in spots) or any(
                    placeholders({k: v for k, v in f.items() if k != "value"})
                    for f in tool_input.get("fields") or [] if isinstance(f, dict)):
                return "Saved logins can only go in the text typed into a field, nowhere else.", True
            granted = {s["name"]: s for s in self.store.bot_secrets(bot["id"])}
            missing = sorted(n for n in names if n not in granted or not granted[n]["domains"])
            if missing:
                return f"You don't have a website login named {', '.join(missing)}. Call list_secrets.", True
            for target, element, text in spots:
                if not isinstance(target, str) or not target:
                    return "Say which field to type the login into (its ref from the page snapshot).", True
                probe = {"function": self._FIELD_PROBE, "target": target}
                if isinstance(element, str) and element:
                    probe["element"] = element
                out, err = connectors.call(wire, probe, bot["id"], tool_name="browser_evaluate")
                field = _evaluated_json(out) if not err else {}
                url = field.get("url", "") if isinstance(field, dict) else ""
                host = host_of(url)
                used = [(m.group(1), m.group(2) != "username") for m in LOGIN_PLACEHOLDER.finditer(text)]
                wrong = sorted({n for n, _ in used if not host_matches(host, granted[n]["domains"])})
                if wrong:
                    sites = "; ".join(f"{n}: {', '.join(granted[n]['domains'])}" for n in wrong)
                    return (f"Not filled in: that field is on {host or url or 'an unknown page'}, and {', '.join(wrong)} "
                            f"may only be used on its own site ({sites}). Open the right login page first."), True
                if any(is_pw for _, is_pw in used) and field.get("type") != "password":
                    return ("Not filled in: a password can only be typed into a password field, and that field "
                            f"is a {field.get('type') or 'unknown'} field. Take a snapshot and pick the password box."), True
            values = {n: vault.get(granted[n]["id"]) for n in names}
            if any(v is None for v in values.values()):
                return "That login has no password saved. Ask the user to set it in Secrets.", True
            tool_input = fill_logins(tool_input, granted, values)
        text, is_error = connectors.call(wire, tool_input, bot["id"])
        if t.per_bot and not is_error:
            text += self._login_hint(text, bot)
        return text, is_error

    def _login_hint(self, result: str, bot: dict) -> str:
        """After a browser step, point out a saved login for the page the browser is on."""
        host = host_of(_page_url(result))
        hits = [s for s in self.store.bot_secrets(bot["id"]) if host_matches(host, s["domains"])]
        if not hits:
            return ""
        names = ", ".join(s["name"] + (f" (username {s['username']})" if s["username"] else "") for s in hits)
        return (f"\n\n[Open Bot] You have a saved login for {host}: {names}. If this page asks you to sign in, "
                f"type {{{{{hits[0]['name']}.username}}}} and {{{{{hits[0]['name']}.password}}}} into the form.")

    def _message_bot(self, bot: dict, session_id: str, tool_input: dict, wait: bool) -> tuple[str, bool]:
        """Deliver a message to a teammate bot in a new conversation on its side.

        wait=True (message_bot): run the teammate to completion on this thread and return its
        final answer. wait=False (notify_bot): start it in the background and return at once.
        Each hop increments the conversation depth; past MAX_DELEGATION_DEPTH it's refused so two
        bots can't ping-pong forever. The teammate's own tool calls still go through its own
        approval policy.
        """
        try:
            spec = tools.validate_bot_message(tool_input)
        except tools.ToolError as e:
            return f"Error: {e}", True
        target = self.store.get_bot_by_name(spec["bot"])
        if not target:
            names = ", ".join(b["name"] for b in self.store.list_bots() if b["id"] != bot["id"]) or "(none)"
            return f"Error: no bot named '{spec['bot']}'. Teammates: {names}", True
        if target["id"] == bot["id"]:
            return "Error: a bot can't message itself.", True

        depth = (self.store.get_session(session_id).get("depth") or 0) + 1
        if depth > config.MAX_DELEGATION_DEPTH:
            return (f"Error: delegation depth limit ({config.MAX_DELEGATION_DEPTH}) reached; not forwarding "
                    f"to '{target['name']}'. Finish the task yourself or ask the user."), True

        sub = self.store.create_session(
            target["id"], f"From {bot['name']}: {spec['message'][:40]}",
            origin="delegation", parent_session=session_id, depth=depth,
        )
        text = f"[Message from your teammate bot '{bot['name']}']: {spec['message']}"
        if wait:
            text += f"\n\n'{bot['name']}' is waiting for your answer. Do the work, then reply with the result."
        stored = self.store.append_message(sub["id"], "user", text)
        self.publish(sub["id"], {"type": "message", "message": stored})
        self.publish(session_id, {"type": "notice",
                                  "message": f"{'Asked' if wait else 'Notified'} {target['name']} (conversation {sub['id']})"})

        if not wait:
            threading.Thread(target=self.run, args=(sub["id"],), daemon=True).start()
            return (f"Sent to '{target['name']}' (conversation {sub['id']}). It is working on it; you'll get its "
                    f"report as a message when it finishes or gets stuck."), False

        self._awaited.add(sub["id"])
        try:
            self.run(sub["id"])  # blocks until the teammate ends its turn or pauses
        finally:
            self._awaited.discard(sub["id"])
        status = self.store.get_session(sub["id"])["status"]
        if status == "idle":
            answer = self.store.last_assistant_text(sub["id"]) or "(no text reply)"
            return f"'{target['name']}' replied:\n\n{answer}", False
        return (f"'{target['name']}' has not finished: its conversation {sub['id']} is '{status}' "
                f"(it may be waiting on the user). Continue without its answer; you'll get its report as a "
                f"message when it finishes."), False

    # ---- naming --------------------------------------------------------------------------
    def refresh_prompt(self, bot: dict) -> None:
        """Rebuild a template-built system prompt from the bot's current name and role. Hand-
        written prompts are left alone. A changed prompt costs one prompt-cache miss."""
        if bot.get("prompt_custom"):
            return
        prompt = config.build_system_prompt(bot["name"], config.bot_dirs(bot["id"])["workspace"], bot.get("role") or "")
        if prompt != bot["system_prompt"]:
            self.store.set_bot_prompt(bot["id"], prompt)

    def update_bot(self, bot_id: str, name: str | None = None, role: str | None = None) -> dict:
        """Rename a bot and/or change its role. Transcripts are append-only, so past messages
        keep the old name; group chats it's in get a note so teammates use the new @Name."""
        bot = self.store.get_bot(bot_id)
        old_name = bot["name"]
        if name is not None:
            name = config.validate_bot_name(name)
            other = self.store.get_bot_by_name(name)
            if other and other["id"] != bot_id:
                raise ValueError(f"A bot named '{name}' already exists")
            if name != old_name:
                self.store.set_bot_name(bot_id, name)
        if role is not None:
            self.store.set_bot_role(bot_id, role.strip())
        bot = self.store.get_bot(bot_id)
        self.refresh_prompt(bot)

        if bot["name"] != old_name:
            for gid in self.store.bot_group_ids(bot_id):
                entry = self.store.append_group_log(gid, "system", f"{old_name} is now called {bot['name']}.")
                self.publish(f"group:{gid}", {"type": "group_message", "entry": entry})
                for m in self.store.group_members(gid):
                    note = (f"[Note: you have been renamed from {old_name} to {bot['name']}.]" if m["id"] == bot_id
                            else f"[Note: {old_name} is now called {bot['name']}; address them as @{bot['name']}.]")
                    self.deliver(m["session_id"], note, trigger=False)
        return self.store.get_bot(bot_id)

    # ---- group chats -----------------------------------------------------------------
    # A group is N per-bot transcripts plus one shared display log. Every message is appended
    # (as "[Speaker]: text") to every other member's transcript, but only the bots it's addressed
    # to are woken up. Unaddressed user messages go to the group's lead (the main bot if it's a
    # member). Bot replies wake the bots they @mention, capped per user message.

    def create_group(self, name: str, bot_ids: list[str]) -> dict:
        main = self.store.get_main_bot()
        lead = main["id"] if main and main["id"] in bot_ids else bot_ids[0]
        group = self.store.create_group(name, bot_ids, lead)
        members = self.store.group_members(group["id"])
        for m in members:
            self.store.append_message(m["session_id"], "user", self._group_framing(group, m, members))
        return group

    def _group_framing(self, group: dict, bot: dict, members: list[dict]) -> str:
        others = ", ".join(m["name"] for m in members if m["id"] != bot["id"]) or "no other bots"
        lead = bot["id"] == group["lead_bot_id"]
        return (
            f"[Group chat '{group['name']}'. You are {bot['name']}. Also here: the user (shown as 'You') and "
            f"{others}. Messages from others appear as \"[Name]: text\". You're expected to reply when someone "
            f"writes @{bot['name']}"
            + (", and when the user addresses nobody in particular, because you lead this group" if lead else "")
            + ". To bring in a teammate, write @Name in your reply so the whole group sees the handoff; don't use "
            "message_bot or notify_bot in this chat. Keep replies short and conversational.]"
        )

    @staticmethod
    def _mentions(text: str, members: list[dict]) -> set[str]:
        low = text.lower()
        if re.search(r"@(everyone|all)\b", low):
            return {m["id"] for m in members}
        return {m["id"] for m in members if re.search(r"@" + re.escape(m["name"].lower()) + r"\b", low)}

    def post_to_group(self, group_id: str, text: str) -> dict:
        return self._group_broadcast(group_id, text, speaker=None)

    def _group_broadcast(self, group_id: str, text: str, speaker: dict | None) -> dict:
        group = self.store.get_group(group_id)
        members = self.store.group_members(group_id)
        name = speaker["name"] if speaker else "You"
        entry = self.store.append_group_log(group_id, name, text, speaker["id"] if speaker else None)
        self.publish(f"group:{group_id}", {"type": "group_message", "entry": entry})

        others = [m for m in members if not speaker or m["id"] != speaker["id"]]
        mentioned = self._mentions(text, others)
        capped = False
        with self._group_hops_lock:
            if speaker is None:
                self._group_hops[group_id] = 0
                responders = mentioned or {group["lead_bot_id"]}
            else:
                self._group_hops[group_id] = self._group_hops.get(group_id, 0) + 1
                capped = bool(mentioned) and self._group_hops[group_id] >= config.GROUP_MAX_BOT_TURNS
                responders = set() if capped else mentioned
        if capped:
            note = self.store.append_group_log(
                group_id, "system",
                f"Paused bot-to-bot replies after {config.GROUP_MAX_BOT_TURNS} turns. Send a message to continue.")
            self.publish(f"group:{group_id}", {"type": "group_message", "entry": note})

        line = f"[{name}]: {text}"
        for m in others:
            self.deliver(m["session_id"], line, trigger=m["id"] in responders)
        return entry

    def _toolsets(self, session_id: str) -> dict:
        """tool_use id -> toolset_name for the last turn's toolset calls (their results must echo it)."""
        return {b["id"]: b["toolset_name"] for b in self.store.last_assistant_blocks(session_id)
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("toolset_name")}

    def _flush_staged(self, session_id: str) -> bool:
        """When no calls are still pending, send every staged result back in one user message."""
        if self.store.list_pending(session_id):
            return False
        staged = self.store.pop_staged(session_id)
        if not staged:
            return False
        toolsets = self._toolsets(session_id)
        content = [
            {"type": "tool_result", "tool_use_id": s["tool_use_id"], "content": s["content"],
             **({"is_error": True} if s["is_error"] else {}),
             **({"toolset_name": toolsets[s["tool_use_id"]]} if s["tool_use_id"] in toolsets else {})}
            for s in staged
        ]
        stored = self.store.append_message(session_id, "user", content)
        self.publish(session_id, {"type": "message", "message": stored})
        return True

    # ---- routines ----------------------------------------------------------------
    def fire_routine(self, routine: dict) -> dict:
        bot = self.store.get_bot(routine["bot_id"])
        fired_at = now_iso()
        session = self.store.create_session(bot["id"], f"Routine: {routine['name']}", origin="routine")
        text = f"[Scheduled routine '{routine['name']}' fired at {fired_at}]\n\n{routine['prompt']}"
        stored = self.store.append_message(session["id"], "user", text)
        self.publish(session["id"], {"type": "message", "message": stored})
        next_run = croniter(routine["cron"], datetime.now()).get_next(datetime).isoformat(timespec="seconds")
        self.store.mark_routine_run(routine["id"], fired_at, next_run)
        return session


_PAGE_URL = re.compile(r"Page URL:\s*(\S+)")


_RESULT = re.compile(r"### Result\s*\n(\".*?\")\s*(?:\n|$)")


def _evaluated_json(browser_result: str) -> dict:
    """The object a browser_evaluate function returned as a JSON string, or {}."""
    m = _RESULT.search(browser_result or "")
    try:
        value = json.loads(json.loads(m.group(1))) if m else {}
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _page_url(browser_result: str) -> str:
    """The browser's current page, from a Playwright MCP result ('- Page URL: https://...')."""
    m = _PAGE_URL.findall(browser_result or "")
    return m[-1] if m else ""
