"""Per-bot models: the request each bot sends is shaped for its own model. No API calls."""
import pytest

from openbot import config, tools
from openbot.agent import Agent
from openbot.store import Store


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return Agent(Store(tmp_path / "t.db"), publish=lambda *a: None)


def bot(model=None):
    return {"id": "bot_x", "name": "X", "system_prompt": "You are X.", "model": model}


def web_types(tool_list):
    return sorted(t["type"] for t in tool_list if t.get("type", "").startswith("web_"))


def test_model_catalog_and_validation():
    assert config.model_info("claude-haiku-5-5")["web_tools"] == "basic"
    assert config.model_info("claude-some-future-model")["fallbacks"] is True  # unknown -> Opus-class defaults
    assert config.validate_model("") is None and config.validate_model(None) is None
    assert config.validate_model(" claude-sonnet-5-5 ") == "claude-sonnet-5-5"
    for bad in ["gpt-5", "claude", "Claude-Opus", "claude-opus 5"]:
        with pytest.raises(ValueError):
            config.validate_model(bad)
    assert config.bot_model(bot()) == config.MODEL
    assert config.bot_model(bot("claude-haiku-5-5")) == "claude-haiku-5-5"


def test_haiku_gets_basic_web_tools_and_others_dynamic():
    assert web_types(tools.tools_for("claude-haiku-5-5")) == ["web_fetch_20250910", "web_search_20250305"]
    for m in ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1"]:
        assert web_types(tools.tools_for(m)) == ["web_fetch_20260209", "web_search_20260209"]
    # memoized: byte-identical list every request keeps the prompt cache warm
    assert tools.tools_for("claude-haiku-5-5") is tools.tools_for("claude-haiku-5-5")
    # every other tool is unchanged
    names = lambda ts: [t["name"] for t in ts]
    assert names(tools.tools_for("claude-haiku-5-5")) == names(tools.TOOLS)


def test_request_uses_each_bots_own_model(agent, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "api_key")
    msgs = [{"role": "user", "content": "hi"}]

    k = agent._request_kwargs(bot("claude-haiku-5-5"), msgs)
    assert k["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in k and "server-side-fallback-2026-07-01" not in k["betas"]  # Haiku has none
    assert web_types(k["tools"]) == ["web_fetch_20250910", "web_search_20250305"]

    k = agent._request_kwargs(bot("claude-sonnet-5-5"), msgs)
    assert k["model"] == "claude-sonnet-5-5" and k["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in k["betas"]

    k = agent._request_kwargs(bot(), msgs)  # no model of its own
    assert k["model"] == config.MODEL


def test_oauth_never_sends_fallbacks_and_keeps_identity_first(agent, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "oauth")
    for m in [None, "claude-sonnet-5-5", "claude-haiku-5-5"]:
        k = agent._request_kwargs(bot(m), [{"role": "user", "content": "hi"}])
        assert "fallbacks" not in k
        assert k["betas"][0] == config.OAUTH_BETA and "server-side-fallback-2026-07-01" not in k["betas"]
        assert k["system"][0]["text"] == config.CLAUDE_CODE_IDENTITY
        assert k["system"][-1]["text"] == "You are X." and "cache_control" in k["system"][-1]
