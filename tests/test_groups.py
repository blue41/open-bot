"""DMs, the inbox, and group chat routing. Agent._loop is faked so no API call is made; everything
else (threads, inbox, broadcast, @mention routing, the turn cap) runs for real."""
import time

import pytest

from openbot import config
from openbot.agent import Agent
from openbot.store import Store


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = Store(tmp_path / "t.db")
    events = []
    agent = Agent(store, publish=lambda key, ev: events.append((key, ev)))
    monkeypatch.setattr(config, "has_credentials", lambda: True)
    shadow = store.create_bot("Shadow", "sys", role="Chief of staff")
    store.set_main_bot(shadow["id"])
    scout = store.create_bot("Scout", "sys", role="Researcher")
    builder = store.create_bot("Builder", "sys", role="Engineer")
    return store, agent, events, shadow, scout, builder


def use_replies(agent, store, monkeypatch, replies):
    """replies: bot name -> function(transcript) -> reply text."""
    def fake_loop(session_id):
        s = store.get_session(session_id)
        msgs = store.api_messages(session_id)
        if not msgs or msgs[-1]["role"] != "user":
            return
        bot = store.get_bot(s["bot_id"])
        text = replies[bot["name"]](msgs)
        store.append_message(session_id, "assistant", [{"type": "text", "text": text}])
        store.set_session_status(session_id, "idle")
    monkeypatch.setattr(agent, "_loop", fake_loop)


def settle(store, group_id=None, timeout=3.0):
    """Wait until no conversation is running, no woken message is waiting, and the log is stable."""
    last, stable_since = None, time.time()
    deadline = time.time() + timeout
    while time.time() < deadline:
        busy = [s for s in store.busy_sessions() if s["status"] == "running"]
        triggers = store._rows("SELECT 1 FROM inbox WHERE trigger=1")
        snap = len(store.get_group_log(group_id)) if group_id else None
        if snap != last:
            last, stable_since = snap, time.time()
        if not busy and not triggers and time.time() - stable_since > 0.15:
            return
        time.sleep(0.02)
    raise AssertionError("did not settle")


def speakers(store, gid):
    return [e["speaker"] for e in store.get_group_log(gid)]


def assistant_count(store, session_id):
    return sum(1 for m in store.get_messages(session_id) if m["role"] == "assistant")


# ---- DMs --------------------------------------------------------------------------

def test_dm_is_created_once_and_adopts_latest_legacy_chat(env):
    store, agent, events, shadow, scout, builder = env
    old = store.create_session(scout["id"], "old chat")
    newer = store.create_session(scout["id"], "newer chat")
    store.append_message(newer["id"], "user", "hi")  # bumps updated_at
    dm = store.get_or_create_dm(scout["id"])
    assert dm["id"] == newer["id"] and dm["origin"] == "dm"
    assert store.get_or_create_dm(scout["id"])["id"] == dm["id"]
    assert [s["id"] for s in store.bot_activity(scout["id"])] == [old["id"]]  # older chat kept as activity
    fresh = store.get_or_create_dm(builder["id"])
    assert fresh["origin"] == "dm" and store.get_messages(fresh["id"]) == []


def test_deliver_to_dm_runs_and_replies(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Scout": lambda m: "on it"})
    dm = store.get_or_create_dm(scout["id"])
    agent.deliver(dm["id"], "find X")
    settle(store)
    assert [m["role"] for m in store.get_messages(dm["id"])] == ["user", "assistant"]
    assert store.last_assistant_text(dm["id"]) == "on it"


def test_deliver_to_paused_conversation_waits_in_inbox(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Scout": lambda m: "should not run"})
    dm, p = paused_dm(store, scout)
    agent.deliver(dm["id"], "are you there?")
    time.sleep(0.2)
    assert len(store.get_messages(dm["id"])) == 2      # not appended between tool_use and its result
    assert store.inbox_has_trigger(dm["id"])           # delivered after the approval resolves


def test_restart_clears_stale_running(env):
    store, agent, events, shadow, scout, builder = env
    dm = store.get_or_create_dm(scout["id"])
    store.set_session_status(dm["id"], "running")
    assert store.reset_stale_running() == 1
    assert store.get_session(dm["id"])["status"] == "idle"


def test_inbox_drains_even_without_credentials(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    monkeypatch.setattr(config, "has_credentials", lambda: False)
    dm = store.get_or_create_dm(scout["id"])
    agent.deliver(dm["id"], "hello")
    settle(store)
    assert store.get_session(dm["id"])["status"] == "error"
    assert not store.inbox_has_trigger(dm["id"])       # no infinite retry loop
    assert store.get_messages(dm["id"])[0]["content"] == "hello"


def test_dangling_tool_use_is_answered_before_new_text(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Scout": lambda m: "recovered"})
    dm = store.get_or_create_dm(scout["id"])
    store.append_message(dm["id"], "user", "run it")
    store.append_message(dm["id"], "assistant", [{"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": "ls"}}])
    store.set_session_status(dm["id"], "error")        # e.g. cut off at max_tokens
    agent.deliver(dm["id"], "try again")
    settle(store)
    roles = [(m["role"], m["content"] if isinstance(m["content"], str) else m["content"][0]["type"])
             for m in store.get_messages(dm["id"])]
    assert roles[2] == ("user", "tool_result") and roles[3] == ("user", "try again")


def paused_dm(store, bot):
    """A DM stopped at an approval: user msg -> assistant tool_use -> open pending row."""
    dm = store.get_or_create_dm(bot["id"])
    store.append_message(dm["id"], "user", "clean up")
    store.append_message(dm["id"], "assistant", [{"type": "tool_use", "id": "tu_9", "name": "bash", "input": {"command": "rm x"}}])
    p = store.create_pending(dm["id"], "tu_9", 0, "approval", "bash", {"command": "rm x"}, "not allowlisted")
    store.set_session_status(dm["id"], "awaiting_approval")
    return dm, p


def test_resolving_an_approval_resumes_the_bot(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Scout": lambda m: "continued"})
    dm, p = paused_dm(store, scout)
    agent.resolve(p["id"], "deny")
    settle(store)
    msgs = store.get_messages(dm["id"])
    assert msgs[2]["content"][0]["type"] == "tool_result" and msgs[2]["content"][0]["is_error"]
    assert msgs[-1]["role"] == "assistant" and msgs[-1]["content"][0]["text"] == "continued"
    assert store.get_session(dm["id"])["status"] == "idle"


def test_message_queued_behind_an_approval_is_delivered_after_it(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Scout": lambda m: "ok"})
    dm, p = paused_dm(store, scout)
    agent.deliver(dm["id"], "also, hi")
    time.sleep(0.1)
    agent.resolve(p["id"], "deny")
    settle(store)
    contents = [m["content"] if isinstance(m["content"], str) else m["content"][0]["type"] for m in store.get_messages(dm["id"])]
    assert contents[2:] == ["tool_result", "also, hi", "text"]  # results first, then the queued text
    assert not store.inbox_has_trigger(dm["id"])


def test_answering_a_question_resumes_the_bot(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Scout": lambda m: "thanks"})
    dm = store.get_or_create_dm(scout["id"])
    store.append_message(dm["id"], "user", "plan my week")
    store.append_message(dm["id"], "assistant", [{"type": "tool_use", "id": "tu_q", "name": "ask_user", "input": {"question": "Which days?"}}])
    q = store.create_pending(dm["id"], "tu_q", 0, "question", "ask_user", {"question": "Which days?"}, "Which days?")
    store.set_session_status(dm["id"], "awaiting_user")
    agent.resolve(q["id"], "answer", "Mon-Wed")
    settle(store)
    assert store.last_assistant_text(dm["id"]) == "thanks"


def test_repair_keeps_real_staged_results(env):
    store, agent, events, shadow, scout, builder = env
    dm = store.get_or_create_dm(scout["id"])
    store.append_message(dm["id"], "user", "two things")
    store.append_message(dm["id"], "assistant", [
        {"type": "tool_use", "id": "a", "name": "bash", "input": {"command": "ls"}},
        {"type": "tool_use", "id": "b", "name": "bash", "input": {"command": "pwd"}},
    ])
    store.stage_result(dm["id"], "a", 0, "file.txt")  # crashed before 'b' ran and before the flush
    agent._repair_dangling_tool_use(dm["id"])
    results = store.get_messages(dm["id"])[-1]["content"]
    assert results[0] == {"type": "tool_result", "tool_use_id": "a", "content": "file.txt"}
    assert results[1]["tool_use_id"] == "b" and results[1]["is_error"]


# ---- groups ------------------------------------------------------------------------

def test_lead_is_main_bot_when_member_else_first(env):
    store, agent, events, shadow, scout, builder = env
    g1 = agent.create_group("With main", [scout["id"], shadow["id"]])
    assert g1["lead_bot_id"] == shadow["id"]
    g2 = agent.create_group("No main", [builder["id"], scout["id"]])
    assert g2["lead_bot_id"] == builder["id"]


def test_mentions():
    members = [{"id": "a", "name": "Scout"}, {"id": "b", "name": "Builder"}]
    assert Agent._mentions("hey @scout, look", members) == {"a"}
    assert Agent._mentions("@Scout and @Builder", members) == {"a", "b"}
    assert Agent._mentions("email scout@example.com", members) == set()
    assert Agent._mentions("@everyone go", members) == {"a", "b"}


def test_unaddressed_message_goes_to_lead_only(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Shadow": lambda m: "Hi! I'm on it.", "Scout": lambda m: "nope"})
    g = agent.create_group("Team", [shadow["id"], scout["id"]])
    agent.post_to_group(g["id"], "hello team")
    settle(store, g["id"])
    assert speakers(store, g["id"]) == ["You", "Shadow"]
    scout_ses = next(m["session_id"] for m in store.group_members(g["id"]) if m["name"] == "Scout")
    assert assistant_count(store, scout_ses) == 0
    # Scout still has the conversation as context, queued in order for its next turn
    assert [i["text"] for i in store.drain_inbox(scout_ses)] == ["[You]: hello team", "[Shadow]: Hi! I'm on it."]


def test_mention_wakes_that_bot_with_full_context(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    seen = {}

    def scout_reply(msgs):
        seen["texts"] = [m["content"] for m in msgs if isinstance(m["content"], str)]
        return "Found 3 sources."
    use_replies(agent, store, monkeypatch, {"Shadow": lambda m: "ok", "Scout": scout_reply})
    g = agent.create_group("Team", [shadow["id"], scout["id"]])
    agent.post_to_group(g["id"], "morning")
    settle(store, g["id"])
    agent.post_to_group(g["id"], "@Scout what's new in AI?")
    settle(store, g["id"])
    assert speakers(store, g["id"]) == ["You", "Shadow", "You", "Scout"]
    assert seen["texts"][0].startswith("[Group chat 'Team'")
    assert seen["texts"][1:] == ["[You]: morning", "[Shadow]: ok", "[You]: @Scout what's new in AI?"]


def test_bot_can_hand_off_with_a_mention(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {
        "Shadow": lambda m: "@Scout can you research this?" if "[Scout]" not in str(m[-1]["content"]) else "thanks",
        "Scout": lambda m: "Here are the findings.",
    })
    g = agent.create_group("Team", [shadow["id"], scout["id"]])
    agent.post_to_group(g["id"], "I need research on X")
    settle(store, g["id"])
    assert speakers(store, g["id"]) == ["You", "Shadow", "Scout"]  # Scout's reply doesn't mention Shadow


def test_bot_ping_pong_stops_at_the_cap(env, monkeypatch):
    store, agent, events, shadow, scout, builder = env
    use_replies(agent, store, monkeypatch, {"Shadow": lambda m: "@Scout ping", "Scout": lambda m: "@Shadow pong"})
    g = agent.create_group("Loop", [shadow["id"], scout["id"]])
    agent.post_to_group(g["id"], "start")
    settle(store, g["id"], timeout=5)
    log = speakers(store, g["id"])
    assert log.count("Shadow") + log.count("Scout") == config.GROUP_MAX_BOT_TURNS
    assert log[-1] == "system"
    # a new user message resets the budget
    agent.post_to_group(g["id"], "again")
    settle(store, g["id"], timeout=5)
    assert speakers(store, g["id"]).count("system") == 2
