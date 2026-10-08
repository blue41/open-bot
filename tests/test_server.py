"""HTTP routes, in-process, against a temporary database. The model call is faked."""
import importlib
import time

import pytest
from fastapi.testclient import TestClient

from openbot import config


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Point the server at a throwaway data dir BEFORE it builds its Store - never the real data/.
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "has_credentials", lambda: True)
    import openbot.server as server
    server = importlib.reload(server)
    assert server.store.conn.execute("PRAGMA database_list").fetchone()[2] == str(tmp_path / "t.db")

    def fake_loop(session_id):
        s = server.store.get_session(session_id)
        msgs = server.store.api_messages(session_id)
        if not msgs or msgs[-1]["role"] != "user":
            return
        bot = server.store.get_bot(s["bot_id"])
        server.store.append_message(session_id, "assistant", [{"type": "text", "text": f"{bot['name']} here"}])
        server.store.set_session_status(session_id, "idle")
    monkeypatch.setattr(server.agent, "_loop", fake_loop)

    with TestClient(server.app, client=("127.0.0.1", 50000)) as c:  # this Mac (loopback)
        c.server = server
        yield c


def wait(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_main_bot_exists_and_sidebar_lists_it_first(client):
    side = client.get("/api/sidebar").json()
    assert side["bots"][0]["name"] == "Chief" and side["bots"][0]["is_main"] == 1
    assert "system_prompt" not in side["bots"][0]
    assert side["groups"] == []


def test_dm_round_trip(client):
    shadow = client.get("/api/sidebar").json()["bots"][0]
    dm = client.get(f"/api/bots/{shadow['id']}/dm").json()
    assert dm["messages"] == [] and dm["session"]["origin"] == "dm"
    assert client.post(f"/api/bots/{shadow['id']}/messages", json={"text": "hi"}).json()["ok"]
    wait(lambda: len(client.get(f"/api/bots/{shadow['id']}/dm").json()["messages"]) == 2)
    msgs = client.get(f"/api/bots/{shadow['id']}/dm").json()["messages"]
    assert msgs[0]["content"] == "hi" and msgs[1]["content"][0]["text"] == "Chief here"


def test_create_bot_make_main_and_group_chat(client):
    scout = client.post("/api/bots", json={"name": "Scout", "role": "Researcher"}).json()
    assert scout["role"] == "Researcher" and scout["is_main"] == 0
    shadow = next(b for b in client.get("/api/bots").json() if b["is_main"])

    assert client.post("/api/groups", json={"name": "Solo", "bot_ids": [scout["id"]]}).status_code == 400
    g = client.post("/api/groups", json={"name": "Team", "bot_ids": [scout["id"], shadow["id"]]}).json()
    assert g["lead_bot_id"] == shadow["id"]

    client.post(f"/api/groups/{g['id']}/messages", json={"text": "@Scout hello"})
    wait(lambda: len(client.get(f"/api/groups/{g['id']}").json()["log"]) == 2)
    view = client.get(f"/api/groups/{g['id']}").json()
    assert [e["speaker"] for e in view["log"]] == ["You", "Scout"]
    assert {m["name"]: m["lead"] for m in view["members"]} == {"Scout": False, "Chief": True}

    client.patch(f"/api/bots/{scout['id']}", json={"is_main": True})
    side = client.get("/api/sidebar").json()
    assert side["bots"][0]["name"] == "Scout" and sum(b["is_main"] for b in side["bots"]) == 1
    assert side["groups"][0]["members"] == ["Scout", "Chief"]


def test_rename_main_bot_updates_prompt_and_sidebar(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    r = client.patch(f"/api/bots/{main['id']}", json={"name": "  Atlas  ", "role": "Runs the team."})
    assert r.status_code == 200 and r.json()["name"] == "Atlas" and r.json()["role"] == "Runs the team."
    side = client.get("/api/sidebar").json()
    assert side["bots"][0]["name"] == "Atlas" and side["bots"][0]["is_main"] == 1
    prompt = client.server.store.get_bot(main["id"])["system_prompt"]
    assert prompt.startswith("You are Atlas,") and "## Your role\nRuns the team." in prompt


def test_rename_rejects_duplicates_and_bad_characters(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    scout = client.post("/api/bots", json={"name": "Scout"}).json()
    assert client.patch(f"/api/bots/{scout['id']}", json={"name": main["name"]}).status_code == 409
    for bad in ["", "   ", "@Scout", "Sc[out]", "Name: x", "x" * 41]:
        assert client.patch(f"/api/bots/{scout['id']}", json={"name": bad}).status_code == 400, bad
    assert client.post("/api/bots", json={"name": "a@b"}).status_code == 400
    # renaming to its own name (or a no-op) is fine
    assert client.patch(f"/api/bots/{scout['id']}", json={"name": "Scout"}).status_code == 200


def test_rename_tells_group_members(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    scout = client.post("/api/bots", json={"name": "Scout"}).json()
    g = client.post("/api/groups", json={"name": "Team", "bot_ids": [main["id"], scout["id"]]}).json()
    client.patch(f"/api/bots/{scout['id']}", json={"name": "Finder"})
    view = client.get(f"/api/groups/{g['id']}").json()
    assert view["log"][-1]["speaker"] == "system" and "Scout is now called Finder" in view["log"][-1]["text"]
    assert {m["name"] for m in view["members"]} == {main["name"], "Finder"}
    store = client.server.store
    inbox = {m["name"]: [i["text"] for i in store.drain_inbox(m["session_id"])] for m in store.group_members(g["id"])}
    assert inbox["Finder"] == ["[Note: you have been renamed from Scout to Finder.]"]
    assert inbox[main["name"]] == ["[Note: Scout is now called Finder; address them as @Finder.]"]


def test_custom_prompt_survives_rename(client):
    b = client.post("/api/bots", json={"name": "Raw", "system_prompt": "Hand-written."}).json()
    client.patch(f"/api/bots/{b['id']}", json={"name": "Raw2"})
    assert client.server.store.get_bot(b["id"])["system_prompt"] == "Hand-written."


def test_legacy_database_is_adopted(tmp_path, monkeypatch):
    legacy = tmp_path / config.LEGACY_DB_NAME
    legacy.write_bytes(b"old data")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "openbot.db")
    assert config.migrate_legacy_db() is True
    assert (tmp_path / "openbot.db").read_bytes() == b"old data" and not legacy.exists()
    assert config.migrate_legacy_db() is False  # never clobbers an existing openbot.db


def test_models_endpoint_and_per_bot_model(client):
    cat = client.get("/api/models").json()
    assert cat["default"] == config.MODEL
    assert [m["id"] for m in cat["models"]] == ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]

    b = client.post("/api/bots", json={"name": "Quick", "model": "claude-haiku-5-5"}).json()
    assert b["model"] == "claude-haiku-5-5" and b["effective_model"] == "claude-haiku-5-5"
    assert client.post("/api/bots", json={"name": "Bad", "model": "gpt-5"}).status_code == 400

    r = client.patch(f"/api/bots/{b['id']}", json={"model": "claude-sonnet-5-5"}).json()
    assert r["model"] == "claude-sonnet-5-5"
    assert client.patch(f"/api/bots/{b['id']}", json={"model": "nope"}).status_code == 400
    r = client.patch(f"/api/bots/{b['id']}", json={"model": ""}).json()  # back to the default
    assert r["model"] is None and r["effective_model"] == config.MODEL

    main = client.get("/api/sidebar").json()["bots"][0]
    client.patch(f"/api/bots/{main['id']}", json={"model": "claude-fable-5-1"})
    g = client.post("/api/groups", json={"name": "Mixed", "bot_ids": [main["id"], b["id"]]}).json()
    models = {m["name"]: m["model"] for m in client.get(f"/api/groups/{g['id']}").json()["members"]}
    assert models == {main["name"]: "claude-fable-5-1", "Quick": config.MODEL}


def test_each_bot_answers_with_its_own_model(client, monkeypatch):
    """End to end through the real loop: the request each bot sends names its own model."""
    server = client.server
    sent = []

    class FakeStream:
        def __init__(self, kwargs): self.kwargs = kwargs
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def __iter__(self): return iter(())
        def get_final_message(self):
            from anthropic.types.beta import BetaMessage
            return BetaMessage.model_validate({
                "id": "msg_1", "type": "message", "role": "assistant", "model": self.kwargs["model"],
                "content": [{"type": "text", "text": f"from {self.kwargs['model']}"}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}})

    class FakeClient:
        class beta:
            class messages:
                @staticmethod
                def stream(**kwargs):
                    sent.append(kwargs["model"])
                    return FakeStream(kwargs)

    monkeypatch.setattr(server.agent, "_client", FakeClient())
    monkeypatch.setattr(server.agent, "_loop", type(server.agent)._loop.__get__(server.agent))  # real loop
    quick = client.post("/api/bots", json={"name": "Quick", "model": "claude-haiku-5-5"}).json()
    client.post(f"/api/bots/{quick['id']}/messages", json={"text": "hi"})
    wait(lambda: len(client.get(f"/api/bots/{quick['id']}/dm").json()["messages"]) == 2)
    assert sent == ["claude-haiku-5-5"]
    reply = client.get(f"/api/bots/{quick['id']}/dm").json()["messages"][1]["content"][0]["text"]
    assert reply == "from claude-haiku-5-5"


def test_sidebar_shows_last_activity_routines_and_group_last(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    assert main["last"] == "" and main["routines"] == 0
    client.post(f"/api/bots/{main['id']}/messages", json={"text": "hi"})
    wait(lambda: client.get("/api/sidebar").json()["bots"][0]["last"] != "")
    assert client.get("/api/sidebar").json()["bots"][0]["last"].endswith("here")
    client.post("/api/routines", json={"bot_id": main["id"], "name": "Daily", "cron": "0 9 * * *", "prompt": "check"})
    assert client.get("/api/sidebar").json()["bots"][0]["routines"] == 1
    scout = client.post("/api/bots", json={"name": "Scout"}).json()
    g = client.post("/api/groups", json={"name": "Team", "bot_ids": [main["id"], scout["id"]]}).json()
    assert client.get("/api/sidebar").json()["groups"][0]["last"] == ""
    client.post(f"/api/groups/{g['id']}/messages", json={"text": "@Scout yo"})
    wait(lambda: client.get("/api/sidebar").json()["groups"][0]["last"] == "Scout: Scout here")


def test_token_gate(client, monkeypatch):
    """Loopback needs no token; anything else must present the access token."""
    server = client.server
    monkeypatch.setenv("OPENBOT_TOKEN", "s3cret-token")
    assert client.get("/api/health").status_code == 200  # loopback: no token needed
    with TestClient(server.app, client=("192.168.4.99", 50000)) as lan:
        assert lan.get("/api/health").status_code == 401
        assert lan.get("/").status_code == 401  # the web UI too
        assert lan.get("/api/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert lan.get("/api/health", headers={"Authorization": "Basic s3cret-token"}).status_code == 401
        ok = lan.get("/api/health", headers={"Authorization": "Bearer s3cret-token"})
        assert ok.status_code == 200 and ok.json()["ok"]
        assert lan.get("/api/pairing", headers={"Authorization": "Bearer s3cret-token"}).status_code == 403  # Mac only


def test_pairing_and_generated_token(client, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENBOT_TOKEN", raising=False)
    p = client.get("/api/pairing").json()
    tok = (tmp_path / "access_token")
    assert tok.exists() and oct(tok.stat().st_mode & 0o777) == "0o600"  # owner-only
    assert p["token"] == tok.read_text().strip() and len(p["token"]) >= 32
    assert p["lan_enabled"] is False and isinstance(p["urls"], list)
    assert client.get("/api/pairing").json()["token"] == p["token"]  # stable


def test_is_loopback():
    for h in ["127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1", "127.0.0.2"]:
        assert config.is_loopback(h), h
    for h in ["192.168.4.40", "10.0.0.5", "testclient", "", None, "::ffff:192.168.1.1"]:
        assert not config.is_loopback(h), h


def test_memory_api_round_trip_and_scopes(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    assert client.get("/api/memory/team").json() == {"scope": "team", "files": []}
    assert client.put("/api/memory/team/file", json={"path": "user.md", "content": "Name: Ian"}).json()["ok"]
    assert client.get("/api/memory/team/file", params={"path": "user.md"}).json()["content"] == "Name: Ian"
    assert [f["path"] for f in client.get("/api/memory/team").json()["files"]] == ["user.md"]
    # a bot's private memory is separate
    client.put(f"/api/memory/{main['id']}/file", json={"path": "notes/todo.md", "content": "x"})
    assert [f["path"] for f in client.get(f"/api/memory/{main['id']}").json()["files"]] == ["notes/todo.md"]
    assert client.delete("/api/memory/team/file", params={"path": "user.md"}).json()["ok"]
    assert client.get("/api/memory/team/file", params={"path": "user.md"}).status_code == 404


def test_memory_api_rejects_traversal_bad_scope_and_reserved_names(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    import pytest as _pt
    from fastapi import HTTPException
    for scope in ["nope", "..", "bot_x/../team", "../team", "team/..", "/team"]:
        with _pt.raises(HTTPException):  # only 'team' or an existing bot id is a valid scope
            client.server._memory_root(scope)
    assert client.get("/api/memory/nope").status_code == 404
    assert client.get("/api/memory/..%2Fteam").status_code == 404  # encoded slash reaches the server
    for path in ["../../.env", "/etc/passwd", ".hidden", "", "a/../../x"]:
        r = client.put("/api/memory/team/file", json={"path": path, "content": "x"})
        assert r.status_code == 400, (path, r.status_code)
    assert client.put(f"/api/memory/{main['id']}/file", json={"path": "team/x.md", "content": "x"}).status_code == 400
    assert client.put("/api/memory/team/file", json={"path": "big.md", "content": "x" * 200_001}).status_code == 413


def test_bot_prompt_describes_team_memory(client):
    main = client.get("/api/sidebar").json()["bots"][0]
    prompt = client.server.store.get_bot(main["id"])["system_prompt"]
    assert "/memories/team/ is shared with every bot" in prompt
