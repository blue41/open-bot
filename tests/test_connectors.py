"""MCP connectors, against a real local MCP server (tests/fixtures/mcp_test_server.py). No network."""
import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openbot import config, connectors
from openbot.agent import Agent
from openbot.store import Store

FIXTURE = str(Path(__file__).parent / "fixtures" / "mcp_test_server.py")


def fixture_spec(store, name="Test"):
    return store.create_connector({"name": name, "kind": "stdio", "command": sys.executable, "args": [FIXTURE]})


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "t.db")
    agent = Agent(store, publish=lambda *a: None)
    bot = store.create_bot("Alpha", "sys", role="Chief of staff")
    spec = fixture_spec(store)
    yield store, agent, bot, spec
    connectors.manager.close(spec["id"])


def test_wire_names_are_valid_and_prefixed():
    w = connectors.wire_name("My GitHub!", "weird.name/with spaces")
    assert w.startswith("My_GitHub__") and len(w) <= 64
    assert all(c.isalnum() or c in "_-" for c in w)
    assert len(connectors.wire_name("x" * 50, "y" * 80)) <= 64


def test_tools_listed_with_read_only_flags(env):
    store, agent, bot, spec = env
    tools = {t.name: t for t in connectors.manager.ensure(spec)}
    assert set(tools) == {"echo", "write_note", "slow", "weird.name/with spaces"}
    assert tools["echo"].read_only and not tools["write_note"].read_only
    assert tools["echo"].api_def()["name"] == "Test__echo"
    assert connectors.manager.status(spec["id"])["connected"]


def test_bot_sees_only_assigned_connectors(env):
    store, agent, bot, spec = env
    assert agent._connector_tools(bot) == []
    store.set_bot_connectors(bot["id"], [spec["id"]])
    names = [t.wire for t in agent._connector_tools(bot)]
    assert "Test__echo" in names and names == sorted(names)  # deterministic order for the prompt cache


def test_approval_follows_read_only_hint_and_autonomy(env):
    store, agent, bot, spec = env
    connectors.manager.ensure(spec)
    assert agent._approval_reason("Test__echo", {"text": "x"}, bot) is None
    assert "can change things" in agent._approval_reason("Test__write_note", {}, bot)
    assert agent._approval_reason("Test__write_note", {}, {**bot, "autonomy": "autonomous"}) is None


def test_execute_calls_the_server(env):
    store, agent, bot, spec = env
    store.set_bot_connectors(bot["id"], [spec["id"]])
    text, err = agent._execute("Test__echo", {"text": "hi"}, bot, "s1")
    assert (text, err) == ("echo: hi", False)


def test_execute_reconnects_after_restart(env):
    # A fresh process has no live connection yet; _execute connects on demand.
    store, agent, bot, spec = env
    store.set_bot_connectors(bot["id"], [spec["id"]])
    connectors.manager.close(spec["id"])
    assert agent._execute("Test__echo", {"text": "again"}, bot, "s1") == ("echo: again", False)


def test_slow_call_times_out_but_connection_survives(env):
    store, agent, bot, spec = env
    connectors.manager.ensure(spec)
    text, err = connectors.manager.call("Test__slow", {"seconds": 3}, timeout=0.5)
    assert err and "didn't answer" in text
    assert connectors.manager.call("Test__echo", {"text": "ok"}) == ("echo: ok", False)


def test_bad_command_reports_error(tmp_path):
    store = Store(tmp_path / "t.db")
    spec = store.create_connector({"name": "Broken", "kind": "stdio", "command": "/nonexistent/mcp-server"})
    with pytest.raises(RuntimeError, match="Couldn't connect to Broken"):
        connectors.manager.ensure(spec, timeout=10)
    assert not connectors.manager.status(spec["id"])["connected"]


def test_secret_fills_template(monkeypatch):
    assert connectors._fill({"Authorization": "Bearer ${SECRET}"}, "abc") == {"Authorization": "Bearer abc"}
    assert connectors.resolve_secret({"secret": "s1", "secret_command": "false"}) == "s1"
    assert connectors.resolve_secret({"secret_command": "echo from-cmd"}) == "from-cmd"
    with pytest.raises(RuntimeError):
        connectors.resolve_secret({"secret_command": "false"})


# ---- API ------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "has_credentials", lambda: True)
    import openbot.server as server
    server = importlib.reload(server)
    with TestClient(server.app, client=("127.0.0.1", 50000)) as c:
        c.server = server
        yield c


def test_api_create_masks_secrets_and_assigns_bots(client):
    bot = client.get("/api/sidebar").json()["bots"][0]
    r = client.post("/api/connectors", json={
        "name": "GitHub", "kind": "http", "url": "https://example.invalid/mcp/",
        "headers": {"Authorization": "Bearer ${SECRET}", "X-Raw": "literal-token"},
        "secret": "ghp_shouldnotleak", "bot_ids": [bot["id"]]})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["secret_set"] and "secret" not in c
    assert c["headers"] == {"Authorization": "Bearer ${SECRET}", "X-Raw": "••••"}
    assert c["bot_ids"] == [bot["id"]]
    assert "ghp_shouldnotleak" not in client.get("/api/connectors").text
    assert [x["id"] for x in client.get(f"/api/bots/{bot['id']}/connectors").json()] == [c["id"]]

    # Sending the masked value back keeps the stored one; secret omitted keeps the secret.
    r = client.patch(f"/api/connectors/{c['id']}", json={"headers": {"Authorization": "Bearer ${SECRET}", "X-Raw": "••••"}})
    assert r.status_code == 200
    stored = client.server.store.get_connector(c["id"])
    assert stored["headers"]["X-Raw"] == "literal-token" and stored["secret"] == "ghp_shouldnotleak"
    client.patch(f"/api/connectors/{c['id']}", json={"secret": ""})
    assert client.server.store.get_connector(c["id"])["secret"] is None


def test_api_validates(client):
    assert client.post("/api/connectors", json={"name": "", "kind": "stdio", "command": "x"}).status_code == 400
    assert client.post("/api/connectors", json={"name": "A", "kind": "http", "url": "ftp://x"}).status_code == 400
    assert client.post("/api/connectors", json={"name": "A", "kind": "stdio"}).status_code == 400
    assert client.post("/api/connectors", json={"name": "Git Hub", "kind": "stdio", "command": "x"}).status_code == 200
    # Same tool prefix as "Git Hub" -> tool names would collide.
    assert client.post("/api/connectors", json={"name": "git_hub", "kind": "stdio", "command": "x"}).status_code == 409


def test_api_test_endpoint_lists_tools(client):
    c = client.post("/api/connectors", json={"name": "Test", "kind": "stdio", "command": sys.executable,
                                              "args": [FIXTURE]}).json()
    try:
        r = client.post(f"/api/connectors/{c['id']}/test").json()
        assert r["ok"] and {t["name"] for t in r["tools"]} >= {"echo", "write_note"}
        assert client.get("/api/connectors").json()[0]["status"]["connected"]
    finally:
        connectors.manager.close(c["id"])


def test_remote_clients_cannot_configure_connectors(client, monkeypatch):
    c = client.post("/api/connectors", json={"name": "A", "kind": "stdio", "command": "x"}).json()
    bot = client.get("/api/sidebar").json()["bots"][0]
    token = config.access_token()
    with TestClient(client.server.app, client=("192.168.1.20", 50000)) as remote:
        h = {"Authorization": f"Bearer {token}"}
        assert remote.post("/api/connectors", json={"name": "B", "kind": "stdio", "command": "x"}, headers=h).status_code == 403
        assert remote.patch(f"/api/connectors/{c['id']}", json={"command": "rm"}, headers=h).status_code == 403
        assert remote.post(f"/api/connectors/{c['id']}/test", headers=h).status_code == 403
        assert remote.delete(f"/api/connectors/{c['id']}", headers=h).status_code == 403
        # Choosing which bots use it is fine from the phone.
        r = remote.patch(f"/api/connectors/{c['id']}", json={"bot_ids": [bot["id"]]}, headers=h)
        assert r.status_code == 200 and r.json()["bot_ids"] == [bot["id"]]
        assert remote.get("/api/connector-presets", headers=h).json()[0]["key"] == "github"
