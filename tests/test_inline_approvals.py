"""A teammate's approval shows up where the user asked for the work, not only in that bot's chat."""
import importlib
import time

import pytest
from fastapi.testclient import TestClient

from openbot import config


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


def delegated_approval(store, parent_session, bot, title="From Chief: find flights"):
    """`bot` was asked for something from `parent_session` and is now waiting on an approval."""
    sub = store.create_session(bot["id"], title, origin="delegation", parent_session=parent_session, depth=1)
    item = store.create_pending(sub["id"], "toolu_1", 0, "approval", "bash", {"command": "curl -sI https://x"}, "Not read-only")
    return sub, item


def test_delegated_approval_shows_in_the_requesting_chat(client):
    store = client.server.store
    chief = store.get_main_bot()
    scout = store.create_bot("Scout", "sys", role="Research")
    dm = store.get_or_create_dm(chief["id"])
    sub, item = delegated_approval(store, dm["id"], scout)

    chief_view = client.get(f"/api/bots/{chief['id']}/dm").json()["pending"]
    scout_view = client.get(f"/api/bots/{scout['id']}/dm").json()["pending"]
    assert [p["id"] for p in chief_view] == [p["id"] for p in scout_view] == [item["id"]]
    p = chief_view[0]
    assert p["bot"] == "Scout" and p["bot_id"] == scout["id"] and p["requested_by"] == chief["name"]
    assert p["home"] == f"bot:{chief['id']}" and p["task"] == "From Chief: find flights"
    assert "curl" in p["summary"]

    side = client.get("/api/sidebar").json()
    counts = {b["name"]: b["pending"] for b in side["bots"]}
    assert counts == {chief["name"]: 1, "Scout": 1}
    assert [n["id"] for n in side["needs_you"]] == [item["id"]]  # counted once overall
    assert side["needs_you"][0]["home"] == f"bot:{chief['id']}"

    # Deciding from Chief's chat works the same as from Scout's (deny: nothing really runs).
    client.server.agent.run = lambda sid: None
    assert client.post(f"/api/pending/{item['id']}", json={"decision": "deny"}).status_code == 200
    for _ in range(100):  # the decision is applied in the background
        if not client.get(f"/api/bots/{chief['id']}/dm").json()["pending"]:
            break
        time.sleep(0.02)
    assert client.get(f"/api/bots/{chief['id']}/dm").json()["pending"] == []
    assert client.get("/api/sidebar").json()["needs_you"] == []


def test_chain_of_delegations_reaches_every_chat_and_the_group(client):
    store = client.server.store
    chief = store.get_main_bot()
    scout = store.create_bot("Scout", "sys")
    builder = store.create_bot("Builder", "sys")
    group = client.post("/api/groups", json={"name": "Crew", "bot_ids": [chief["id"], scout["id"]]}).json()
    gses = next(m["session_id"] for m in store.group_members(group["id"]) if m["id"] == chief["id"])
    mid = store.create_session(scout["id"], "From Chief: plan", origin="delegation", parent_session=gses, depth=1)
    _, item = delegated_approval(store, mid["id"], builder, "From Scout: build it")

    places = client.server._approval_places(item["session_id"])
    assert places == [f"bot:{builder['id']}", f"bot:{scout['id']}", f"group:{group['id']}"]
    g = client.get(f"/api/groups/{group['id']}").json()
    assert [p["id"] for p in g["pending"]] == [item["id"]] and g["pending"][0]["bot"] == "Builder"
    assert g["pending"][0]["requested_by"] == "Scout"
    assert client.get("/api/sidebar").json()["needs_you"][0]["home"] == f"group:{group['id']}"
    # Chief's DM isn't on the chain (the request came from the group), so it doesn't show there.
    assert client.get(f"/api/bots/{chief['id']}/dm").json()["pending"] == []


def test_own_dm_approval_stays_in_its_own_chat(client):
    store = client.server.store
    scout = store.create_bot("Scout", "sys")
    dm = store.get_or_create_dm(scout["id"])
    item = store.create_pending(dm["id"], "t", 0, "approval", "bash", {"command": "touch x"}, "Not read-only")
    p = client.get(f"/api/bots/{scout['id']}/dm").json()["pending"][0]
    assert p["id"] == item["id"] and p["requested_by"] is None and p["home"] == f"bot:{scout['id']}"
    chief = store.get_main_bot()
    assert client.get(f"/api/bots/{chief['id']}/dm").json()["pending"] == []
