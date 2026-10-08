"""Bot <-> bot messaging, with Agent.run faked so no API call is made."""
import sqlite3
import time

import pytest

from openbot import config
from openbot.agent import Agent
from openbot.store import Store


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "t.db")
    agent = Agent(store, publish=lambda *a: None)
    a = store.create_bot("Alpha", "sys", role="Chief of staff")
    b = store.create_bot("Beta", "sys", role="Researcher")
    ses = store.create_session(a["id"], "t")
    return store, agent, a, b, ses


def fake_run(store, reply="42", status="idle"):
    def run(session_id):
        store.append_message(session_id, "assistant", [{"type": "text", "text": reply}])
        store.set_session_status(session_id, status)
    return run


def test_list_teammates_excludes_self_and_shows_roles(env):
    store, agent, a, b, ses = env
    out = agent._list_teammates(a)
    assert "Beta: Researcher" in out and "Alpha" not in out


def test_unknown_bot_lists_teammates(env):
    store, agent, a, b, ses = env
    content, is_error = agent._message_bot(a, ses["id"], {"bot": "Nope", "message": "hi"}, wait=True)
    assert is_error and "Beta" in content


def test_cannot_message_self(env):
    store, agent, a, b, ses = env
    content, is_error = agent._message_bot(a, ses["id"], {"bot": "Alpha", "message": "hi"}, wait=True)
    assert is_error and "itself" in content


def test_depth_limit_refuses(env):
    store, agent, a, b, ses = env
    deep = store.create_session(a["id"], "deep", depth=config.MAX_DELEGATION_DEPTH)
    content, is_error = agent._message_bot(a, deep["id"], {"bot": "Beta", "message": "hi"}, wait=True)
    assert is_error and "depth limit" in content


def test_message_bot_waits_and_returns_answer(env, monkeypatch):
    store, agent, a, b, ses = env
    monkeypatch.setattr(agent, "run", fake_run(store, "The answer is 42"))
    content, is_error = agent._message_bot(a, ses["id"], {"bot": "Beta", "message": "what is 6*7?"}, wait=True)
    assert not is_error and "The answer is 42" in content
    sub = [s for s in store.list_sessions(b["id"])][0]
    assert sub["origin"] == "delegation" and sub["parent_session"] == ses["id"] and sub["depth"] == 1
    seed = store.get_messages(sub["id"])[0]["content"]
    assert seed.startswith("[Message from your teammate bot 'Alpha']") and "waiting for your answer" in seed


def test_message_bot_reports_paused_teammate(env, monkeypatch):
    store, agent, a, b, ses = env
    monkeypatch.setattr(agent, "run", fake_run(store, "", status="awaiting_approval"))
    content, is_error = agent._message_bot(a, ses["id"], {"bot": "Beta", "message": "do it"}, wait=True)
    assert not is_error and "awaiting_approval" in content


def test_notify_bot_returns_immediately_and_runs_in_background(env, monkeypatch):
    store, agent, a, b, ses = env
    monkeypatch.setattr(agent, "run", fake_run(store, "done"))
    content, is_error = agent._message_bot(a, ses["id"], {"bot": "Beta", "message": "FYI"}, wait=False)
    assert not is_error and "not waiting" in content
    sub = store.list_sessions(b["id"])[0]
    for _ in range(50):  # background thread
        if store.get_session(sub["id"])["status"] == "idle":
            break
        time.sleep(0.01)
    assert store.last_assistant_text(sub["id"]) == "done"


def test_migration_adds_columns_to_old_database(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE bots (id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, system_prompt TEXT NOT NULL,
                           autonomy TEXT NOT NULL DEFAULT 'supervised', created_at TEXT NOT NULL);
        CREATE TABLE sessions (id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
                               origin TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO bots VALUES ('bot_1', 'Old', 'p', 'supervised', 'now');
        INSERT INTO sessions VALUES ('ses_1', 'bot_1', 't', 'idle', 'chat', 'now', 'now');
    """)
    conn.commit()
    conn.close()
    store = Store(path)
    assert store.get_session("ses_1")["depth"] == 0
    assert store.get_bot("bot_1")["role"] == ""
