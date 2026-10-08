"""Secrets: named passwords and API keys that bots can use but never see.

The value lives in the macOS Keychain (one generic-password item per secret, account = secret
id, service = one per data dir so a scratch instance can't touch the real one). SQLite only
holds the name, a description and which bots may use it.

A bot uses a secret through run_with_secrets: the command runs with the secret in its
environment, and every tool result is scrubbed of every secret value before it is stored, so a
value never reaches a transcript or the model. Exact-match scrubbing can't catch an encoded
copy (base64, hex); run_with_secrets is always approval-gated so the user sees each command.

Keychain I/O goes through /usr/bin/security for both reads and writes (an item's ACL trusts the
binary that wrote it, so mixing writers would raise a Keychain dialog no one can answer). Writes
use `security -i` so the value comes in on stdin, not argv (visible in ps). Values are stored
base64-encoded: `find-generic-password -w` hex-encodes non-ASCII output, which is ambiguous with
a value that is itself hex.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from . import config

SECURITY = "/usr/bin/security"
_PREFIX = "b64:"
MIN_SCRUB_LEN = 4  # shorter values would mangle ordinary output


class SecretError(Exception):
    pass


class KeychainBackend:
    name = "keychain"

    def __init__(self, service: str):
        self.service = service

    def _run(self, args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([SECURITY, *args], input=stdin, capture_output=True, text=True, timeout=20)

    def set(self, key: str, value: str) -> None:
        enc = _PREFIX + base64.b64encode(value.encode()).decode()
        # Inside `security -i`, double quotes group; service/key/enc never contain quotes or backslashes.
        line = f'add-generic-password -U -s "{self.service}" -a "{key}" -w "{enc}"\n'
        out = self._run(["-i"], stdin=line)
        if out.returncode != 0 or "error" in (out.stderr or "").lower():
            raise SecretError(f"Couldn't save to the Keychain: {(out.stderr or out.stdout).strip()[:200]}")

    def get(self, key: str) -> str | None:
        out = self._run(["find-generic-password", "-s", self.service, "-a", key, "-w"])
        if out.returncode == 44:  # errSecItemNotFound
            return None
        if out.returncode != 0:  # e.g. the keychain is locked: say so, don't pretend it's unset
            raise SecretError(f"Couldn't read the Keychain: {out.stderr.strip()[:200]}")
        raw = out.stdout.rstrip("\n")
        if not raw.startswith(_PREFIX):
            raise SecretError("The Keychain item wasn't written by Open Bot; set the value again.")
        return base64.b64decode(raw[len(_PREFIX):]).decode()

    def delete(self, key: str) -> None:
        self._run(["delete-generic-password", "-s", self.service, "-a", key])


class MemoryBackend:
    """For tests and the credential-free UI preview. Values are lost on restart."""
    name = "memory"

    def __init__(self):
        self._d: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        self._d[key] = value

    def get(self, key: str) -> str | None:
        return self._d.get(key)

    def delete(self, key: str) -> None:
        self._d.pop(key, None)


def keychain_service() -> str:
    tag = hashlib.sha256(str(config.DATA_DIR).encode()).hexdigest()[:8]
    return f"Open Bot secrets {tag}"


def _default_backend():
    choice = os.environ.get("OPENBOT_SECRETS_BACKEND", "").strip().lower()
    if choice == "memory" or (not choice and sys.platform != "darwin"):
        return MemoryBackend()
    return KeychainBackend(keychain_service())


class Vault:
    """Values by secret id, cached in-process (scrubbing reads them on every tool call)."""

    def __init__(self, backend=None):
        self.backend = backend or _default_backend()
        self._cache: dict[str, str | None] = {}
        self._lock = threading.Lock()

    def set(self, secret_id: str, value: str) -> None:
        with self._lock:
            self.backend.set(secret_id, value)
            self._cache[secret_id] = value

    def get(self, secret_id: str) -> str | None:
        with self._lock:
            if secret_id not in self._cache:
                self._cache[secret_id] = self.backend.get(secret_id)
            return self._cache[secret_id]

    def delete(self, secret_id: str) -> None:
        with self._lock:
            self.backend.delete(secret_id)
            self._cache.pop(secret_id, None)

    def env_for(self, store, bot_id: str, names: list[str]) -> dict[str, str]:
        """{NAME: value} for secrets this bot may use. Raises SecretError naming what's missing."""
        granted = {s["name"]: s for s in store.bot_secrets(bot_id)}
        unknown = [n for n in names if n not in granted]
        if unknown:
            have = ", ".join(sorted(granted)) or "(none)"
            raise SecretError(f"You can't use {', '.join(unknown)}. Secrets you may use: {have}")
        env = {}
        for n in names:
            value = self.get(granted[n]["id"])
            if value is None:
                raise SecretError(f"{n} has no value stored. Ask the user to set it in Secrets.")
            env[n] = value
        return env

    def scrub(self, store, text: str) -> str:
        """Replace every stored secret value in text with [secret:NAME], longest value first."""
        if not text:
            return text
        pairs = []
        for s in store.list_secrets():
            try:
                v = self.get(s["id"])
            except SecretError:
                continue
            if v and len(v) >= MIN_SCRUB_LEN:
                pairs.append((v, s["name"]))
        for v, name in sorted(pairs, key=lambda p: -len(p[0])):
            text = text.replace(v, f"[secret:{name}]")
        return text


vault = Vault()


# ---- website logins ----------------------------------------------------------------
# A secret with domains is a website login: the bot types {{NAME.password}} (and optionally
# {{NAME.username}}) into a login form through a browser connector, and the real value is put in
# only after checking that the browser's current page is on one of the secret's domains.

PLACEHOLDER = re.compile(r"\{\{\s*([A-Z][A-Z0-9_]*)(?:\.(password|username))?\s*\}\}")


def normalize_domain(raw: str) -> str:
    """'https://Login.Example.com:443/path' -> 'login.example.com'. '*.' prefixes are dropped:
    a domain always covers its subdomains. Raises ValueError for something that isn't a host."""
    d = (raw or "").strip().lower()
    if "://" in d:
        d = urlsplit(d).hostname or ""
    d = d.split("/")[0].split(":")[0].removeprefix("*.").strip(".")
    if not d or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*", d) or "." not in d and d != "localhost":
        raise ValueError(f"{raw!r} isn't a website domain (e.g. github.com)")
    return d


def host_of(url: str) -> str:
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
    return (parts.hostname or "").lower() if parts.scheme in ("http", "https") else ""


def host_matches(host: str, domains: list[str]) -> bool:
    """example.com covers example.com and *.example.com, never notexample.com."""
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def placeholders(value) -> set[str]:
    """Secret names referenced by {{NAME...}} anywhere in a tool input (strings in dicts/lists)."""
    if isinstance(value, str):
        return {m.group(1) for m in PLACEHOLDER.finditer(value)}
    if isinstance(value, dict):
        return set().union(*map(placeholders, value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*map(placeholders, value)) if value else set()
    return set()


def fill(value, secrets: dict[str, dict], values: dict[str, str]):
    """Replace placeholders in strings with the username or password. secrets: name -> row."""
    if isinstance(value, str):
        def sub(m):
            row = secrets[m.group(1)]
            return row["username"] if m.group(2) == "username" else values[m.group(1)]
        return PLACEHOLDER.sub(sub, value)
    if isinstance(value, dict):
        return {k: fill(v, secrets, values) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, secrets, values) for v in value]
    return value
