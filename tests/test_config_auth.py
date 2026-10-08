"""Auth-mode logic, tested directly (no module reload, so the real .env never interferes)."""
import os

import openbot.config as config


def clear(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)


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
