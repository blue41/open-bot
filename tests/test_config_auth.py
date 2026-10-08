"""Auth-mode logic, tested directly (no module reload, so the real .env never interferes)."""
import os

import openbot.config as config


def clear(monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENBOT_USE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "AUTH_PROBLEM", config.AUTH_PROBLEM)  # restored after the test


def test_oauth_token_in_api_key_var_is_rerouted(monkeypatch):
    clear(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-oat01-" + "x" * 90)
    mode = config._normalize_auth()
    monkeypatch.setattr(config, "AUTH_MODE", mode)
    assert mode == "oauth"
    assert os.environ.get("ANTHROPIC_AUTH_TOKEN", "").startswith("sk-ant-oat01-")
    assert "ANTHROPIC_API_KEY" not in os.environ  # must not also send x-api-key
    assert config.OAUTH_BETA in config.request_betas()
    assert config.use_fallbacks() is False
    assert config.has_credentials() is True


def test_plain_api_key_is_api_mode(monkeypatch):
    clear(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "y" * 90)
    mode = config._normalize_auth()
    monkeypatch.setattr(config, "AUTH_MODE", mode)
    assert mode == "api_key"
    assert config.use_fallbacks() is True
    assert "server-side-fallback-2026-07-01" in config.request_betas()
    assert config.OAUTH_BETA not in config.request_betas()


def test_explicit_auth_token_var_is_oauth(monkeypatch):
    clear(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-oat01-" + "z" * 90)
    assert config._normalize_auth() == "oauth"


def test_no_credentials(monkeypatch):
    clear(monkeypatch)
    assert config._normalize_auth() == "none"


# ---- both credentials side by side, chosen by OPENBOT_USE_API_KEY ----
KEY = "sk-ant-api03-" + "k" * 90
TOKEN = "sk-ant-oat01-" + "t" * 90


def both(monkeypatch, flag=None):
    clear(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    if flag is not None:
        monkeypatch.setenv("OPENBOT_USE_API_KEY", flag)


def test_flag_on_uses_api_key_only(monkeypatch):
    both(monkeypatch, "on")
    assert config._normalize_auth() == "api_key"
    assert os.environ["ANTHROPIC_API_KEY"] == KEY and "ANTHROPIC_AUTH_TOKEN" not in os.environ


def test_flag_off_uses_claude_code_token_only(monkeypatch):
    both(monkeypatch, "off")
    assert config._normalize_auth() == "oauth"
    assert os.environ["ANTHROPIC_AUTH_TOKEN"] == TOKEN and "ANTHROPIC_API_KEY" not in os.environ


def test_unset_flag_prefers_api_key(monkeypatch):
    both(monkeypatch)
    assert config._normalize_auth() == "api_key"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert config._normalize_auth() == "oauth"


def test_flag_on_without_key_does_not_fall_back(monkeypatch):
    both(monkeypatch, "true")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    mode = config._normalize_auth()
    monkeypatch.setattr(config, "AUTH_MODE", mode)
    assert mode == "none" and "ANTHROPIC_API_KEY" in config.AUTH_PROBLEM
    assert config.has_credentials() is False
    assert "ANTHROPIC_AUTH_TOKEN" not in os.environ


def test_flag_off_without_token(monkeypatch):
    both(monkeypatch, "0")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    assert config._normalize_auth() == "none" and "CLAUDE_CODE_OAUTH_TOKEN" in config.AUTH_PROBLEM


def test_legacy_token_in_api_key_var_with_flag_off(monkeypatch):
    both(monkeypatch, "off")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setenv("ANTHROPIC_API_KEY", TOKEN)  # old setups pasted the token here
    assert config._normalize_auth() == "oauth"
    assert os.environ["ANTHROPIC_AUTH_TOKEN"] == TOKEN and "ANTHROPIC_API_KEY" not in os.environ


def test_bad_flag_value_uses_default_and_says_so(monkeypatch):
    both(monkeypatch, "maybe")
    assert config._normalize_auth() == "api_key" and "isn't on/off" in config.AUTH_PROBLEM
