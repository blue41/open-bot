"""Operating this Mac: tool wiring, approvals, ordering, and image results. The real screen,
mouse and keyboard are never touched (macos.computer / macos.mac are faked)."""
import importlib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbot import config, macos, tools
from openbot.agent import Agent
from openbot.store import Store

SHOT = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}]


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = Store(tmp_path / "t.db")
    agent = Agent(store, publish=lambda *a: None)
    bot = store.create_bot("Pilot", "sys", role="Operator")
    store.set_bot_mac_control(bot["id"], True)
    bot = store.get_bot(bot["id"])
    ses = store.create_session(bot["id"], "t")
    calls = []

    def fake_computer(action, args):
        calls.append(action)
        if action == "left_click" and args.get("coordinate") == [9999, 9999]:
            raise macos.MacError("coordinate is outside the screen")
        return SHOT if action == "screenshot" else "OK"
    monkeypatch.setattr(macos, "computer", fake_computer)
    monkeypatch.setattr(macos, "mac", lambda args: (calls.append(f"mac:{args['command']}"), "done")[1])
    return store, agent, bot, ses, calls


def turn(store, ses, *blocks):
    """Store an assistant turn with toolset tool_use blocks; return SDK-like block objects."""
    content = [{"type": "tool_use", "id": f"t{i}", "name": n, "input": inp, "toolset_name": "computer"}
               for i, (n, inp) in enumerate(blocks)]
    store.append_message(ses["id"], "assistant", content)
    return [SimpleNamespace(**b) for b in content]


def results(store, ses):
    return store.get_messages(ses["id"])[-1]["content"]


def test_request_offers_mac_tools_only_when_allowed(env):
    store, agent, bot, ses, _ = env
    kw = agent._request_kwargs(bot, [])
    types = [t.get("type") for t in kw["tools"]]
    assert "computer_toolset_20260801" in types and any(t.get("name") == "mac" for t in kw["tools"])
    assert "computer-use-2025-11-24" not in kw["betas"]
    off = {**bot, "mac_control": 0}
    assert not any(t.get("type", "").startswith("computer") for t in agent._request_kwargs(off, [])["tools"])
    # The older tool for Fable 5.1 needs its beta and the display size.
    fable = {**bot, "model": "claude-fable-5-1"}
    kw = agent._request_kwargs(fable, [])
    comp = next(t for t in kw["tools"] if t.get("type") == "computer_20251124")
    assert comp["display_width_px"] > 0 and "computer-use-2025-11-24" in kw["betas"]


def test_screenshot_runs_and_result_echoes_toolset(env):
    store, agent, bot, ses, calls = env
    blocks = turn(store, ses, ("screenshot", {}))
    assert agent._dispatch(blocks, bot, ses["id"]) is False
    agent._flush_staged(ses["id"])
    r = results(store, ses)[0]
    assert r["toolset_name"] == "computer" and r["content"] == SHOT and calls == ["screenshot"]
    assert agent.last_screen[bot["id"]][0] == "QUJD"


def test_clicks_wait_for_approval_and_later_actions_halt(env):
    store, agent, bot, ses, calls = env
    blocks = turn(store, ses, ("left_click", {"coordinate": [10, 20]}), ("screenshot", {}))
    assert agent._dispatch(blocks, bot, ses["id"]) is True  # paused
    assert calls == []  # the screenshot after the click must not run before it
    (p,) = store.list_pending(ses["id"])
    assert p["tool_name"] == "computer" and p["tool_input"]["action"] == "left_click"
    assert "on your Mac's screen" in p["reason"]
    agent.run = lambda sid: None  # don't call the model after resolving
    agent.resolve(p["id"], "approve")
    assert calls == ["left_click"]
    r = results(store, ses)
    assert [x["toolset_name"] for x in r] == ["computer", "computer"]
    assert r[0]["content"] == "OK" and r[1]["is_error"] and "waiting for the user's approval" in r[1]["content"]


def test_failed_action_stops_the_rest_of_the_turn(env):
    store, agent, bot, ses, calls = env
    agent_bot = {**bot, "autonomy": "autonomous"}
    blocks = turn(store, ses, ("left_click", {"coordinate": [9999, 9999]}), ("type", {"text": "hi"}))
    agent._dispatch(blocks, agent_bot, ses["id"])
    agent._flush_staged(ses["id"])
    r = results(store, ses)
    assert calls == ["left_click"] and r[0]["is_error"] and "outside the screen" in r[0]["content"]
    assert r[1]["content"] == "Not executed: an earlier computer action in this turn failed."


def test_approval_rules(env):
    store, agent, bot, ses, _ = env
    reason = lambda n, i, b=bot: agent._approval_reason(n, i, b)  # noqa: E731
    assert reason("computer", {"action": "screenshot"}) is None
    assert reason("computer", {"action": "scroll", "scroll_direction": "down"}) is None
    assert reason("computer", {"action": "type", "text": "x"})
    assert reason("computer", {"action": "type", "text": "x"}, {**bot, "autonomy": "autonomous"}) is None
    assert reason("mac", {"command": "list_apps"}) is None
    assert "open_url" in reason("mac", {"command": "open_url", "url": "https://example.com", "app": None})
    assert "AppleScript" in reason("mac", {"command": "applescript", "script": "beep"})


def test_bot_without_mac_access_gets_an_error_not_an_action(env):
    store, agent, bot, ses, calls = env
    off = {**bot, "mac_control": 0}
    text, err = agent._execute("computer", {"action": "left_click", "coordinate": [1, 1]}, off, ses["id"])
    assert err and "isn't allowed" in text and calls == []


def test_staged_images_survive_storage(tmp_path):
    store = Store(tmp_path / "t.db")
    store.stage_result("s", "t1", 0, SHOT)
    store.stage_result("s", "t2", 1, "text")
    a, b = store.pop_staged("s")
    assert a["content"] == SHOT and b["content"] == "text"


def test_coordinates_map_to_screen_points(monkeypatch):
    monkeypatch.setattr(macos, "screen_points", lambda: (1920.0, 1080.0))
    assert macos.shot_size() == (1280, 720)
    assert macos._to_points([640, 360]) == (960.0, 540.0)
    with pytest.raises(macos.MacError):
        macos._to_points([2000, 10])


def test_mac_tool_list_is_memoized():
    assert tools.mac_tools("claude-opus-5-5") is tools.mac_tools("claude-sonnet-5-5")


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


def test_turning_on_mac_control_is_this_mac_only(client):
    bot = client.get("/api/sidebar").json()["bots"][0]
    token = config.access_token()
    with TestClient(client.server.app, client=("192.168.1.20", 50000)) as remote:
        h = {"Authorization": f"Bearer {token}"}
        assert remote.patch(f"/api/bots/{bot['id']}", json={"mac_control": True}, headers=h).status_code == 403
    r = client.patch(f"/api/bots/{bot['id']}", json={"mac_control": True})
    assert r.status_code == 200 and r.json()["mac_control"] == 1
    with TestClient(client.server.app, client=("192.168.1.20", 50000)) as remote:  # off works from the phone
        r = remote.patch(f"/api/bots/{bot['id']}", json={"mac_control": False}, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and r.json()["mac_control"] == 0
    assert set(client.get("/api/mac").json()) >= {"screen_recording", "accessibility", "process"}
    assert client.get(f"/api/bots/{bot['id']}/screen").json() == {"jpeg": None, "at": None}


# ---- Google Chrome is the only browser ----------------------------------------------
@pytest.fixture
def browsers(monkeypatch):
    """A fake Mac with Safari, Arc and Chrome installed; records `open` commands."""
    apps = {"Safari": ("/Applications/Safari.app", "com.apple.Safari"),
            "Arc": ("/Applications/Arc.app", "company.thebrowser.Browser"),
            "Google Chrome": ("/Applications/Google Chrome.app", "com.google.Chrome"),
            "Notes": ("/System/Applications/Notes.app", "com.apple.Notes")}
    by_id = {bid: path for path, bid in apps.values()}
    monkeypatch.setattr(macos, "browser_paths", lambda: {apps[n][0] for n in ("Safari", "Arc", "Google Chrome")})
    monkeypatch.setattr(macos, "_app_path", lambda a: apps[a][0] if a in apps else by_id.get(a))
    monkeypatch.setattr(macos, "_bundle_id", lambda p: next((b for path, b in apps.values() if path == p), ""))
    ran = []
    monkeypatch.setattr(macos, "_run", lambda cmd, timeout=30: ran.append(cmd) or "")
    monkeypatch.setattr(macos, "_osascript", lambda s, timeout=60: ran.append(["osascript", s]) or "")
    front = {"app": "Google Chrome"}
    monkeypatch.setattr(macos, "_front_app", lambda: (front["app"], apps[front["app"]][1], apps[front["app"]][0]))
    return ran, front


def test_links_always_open_in_chrome(browsers):
    ran, _ = browsers
    macos.mac({"command": "open_url", "url": "https://example.com", "app": "Safari"})
    macos.mac({"command": "open_url", "url": "https://example.com", "app": None})
    assert ran == [["open", "-a", "Google Chrome", "https://example.com"]] * 2
    macos.mac({"command": "open_file", "path": __file__, "app": None})  # not a web page: default app
    assert ran[-1] == ["open", __file__]


def test_other_browsers_are_refused(browsers):
    ran, _ = browsers
    for args in ({"command": "open_app", "app": "Safari"}, {"command": "focus_app", "app": "Arc"},
                 {"command": "applescript", "script": 'tell application "Safari" to activate'},
                 {"command": "applescript", "script": 'tell application id "com.apple.Safari" to activate'},
                 {"command": "applescript", "script": 'open location "https://x.com"'}):
        with pytest.raises(macos.MacError):
            macos.mac(args)
    assert ran == []
    macos.mac({"command": "open_app", "app": "Google Chrome"})
    macos.mac({"command": "applescript", "script": 'tell application "Google Chrome" to activate'})
    macos.mac({"command": "open_app", "app": "Notes"})
    assert len(ran) == 3


def test_no_clicking_or_typing_in_another_browser(browsers, monkeypatch):
    _, front = browsers
    monkeypatch.setattr(macos, "_need", lambda perm: None)
    monkeypatch.setattr(macos, "_type_text", lambda t: None)
    front["app"] = "Arc"
    with pytest.raises(macos.MacError, match="only use Google Chrome"):
        macos.computer("type", {"text": "hi"})
    assert macos.computer("wait", {"duration": 0}) == "OK"  # looking is still fine
    front["app"] = "Google Chrome"
    assert macos.computer("type", {"text": "hi"}) == "OK"
