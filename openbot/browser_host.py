"""Each bot's headless Chrome, started by Open Bot so the UI can watch it.

The Browser connector (Playwright MCP) attaches to this Chrome with --cdp-endpoint instead of
launching its own, and the server opens a second DevTools connection to the same browser to
stream screenshots (Page.startScreencast) to the web UI's live browser panel. Chrome accepts any
number of DevTools clients, so watching never interferes with what the bot is doing.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("openbot.browser")

# Google Chrome only: it's the one browser bots use (see macos.py).
CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
]
VIEWPORT = (1280, 800)
START_TIMEOUT = 15.0


def chrome_path() -> str | None:
    for p in [os.environ.get("OPENBOT_CHROME", ""), *CHROME_CANDIDATES]:
        if p and Path(p).exists():
            return p
    return shutil.which("google-chrome")


class _Chrome:
    def __init__(self, proc: subprocess.Popen, port: int, profile: Path):
        self.proc, self.port, self.profile = proc, port, profile

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class BrowserHost:
    """One headless Chrome per profile folder (= per bot), started on first use."""

    def __init__(self):
        self._lock = threading.Lock()
        self._chromes: dict[str, _Chrome] = {}

    def ensure(self, profile: Path) -> str:
        """Start (or reuse) the Chrome for this profile and return its CDP endpoint URL."""
        profile = Path(profile)
        key = str(profile.resolve())
        with self._lock:
            c = self._chromes.get(key)
            if c and c.alive:
                return c.endpoint
            c = self._launch(profile)
            self._chromes[key] = c
            return c.endpoint

    def endpoint(self, profile: Path) -> str | None:
        """The running Chrome's endpoint for this profile, without starting one."""
        c = self._chromes.get(str(Path(profile).resolve()))
        return c.endpoint if c and c.alive else None

    def stop_all(self) -> None:
        with self._lock:
            for c in self._chromes.values():
                if c.alive:
                    c.proc.terminate()
            self._chromes.clear()

    def _launch(self, profile: Path) -> _Chrome:
        exe = chrome_path()
        if not exe:
            raise RuntimeError("Google Chrome isn't installed. Bots browse with Chrome only; install it from google.com/chrome.")
        profile.mkdir(parents=True, exist_ok=True)
        port_file = profile / "DevToolsActivePort"
        port_file.unlink(missing_ok=True)
        _kill_leftover(profile)
        args = [exe, "--headless=new", "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={profile}", f"--window-size={VIEWPORT[0]},{VIEWPORT[1]}",
                "--no-first-run", "--no-default-browser-check", "--disable-features=Translate",
                "--hide-scrollbars", "about:blank"]
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        end = time.time() + START_TIMEOUT
        while time.time() < end:
            if proc.poll() is not None:
                raise RuntimeError(f"Chrome exited at startup (code {proc.returncode}).")
            if port_file.exists():
                first = port_file.read_text().split("\n", 1)[0].strip()
                if first.isdigit():
                    log.info("chrome for %s on port %s", profile, first)
                    return _Chrome(proc, int(first), profile)
            time.sleep(0.1)
        proc.terminate()
        raise RuntimeError("Chrome didn't start within 15s.")


def _kill_leftover(profile: Path) -> None:
    """A Chrome left running by a previous server (crash, kill -9) still holds this profile.
    Chrome's SingletonLock is a symlink to "<host>-<pid>"; stop that pid if it is a Chrome using
    exactly this profile, then clear the lock."""
    lock = profile / "SingletonLock"
    try:
        pid = int(os.readlink(lock).rsplit("-", 1)[1])
        cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
        if f"--user-data-dir={profile}" in cmd:
            os.kill(pid, 15)
            for _ in range(30):
                if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0:
                    break
                time.sleep(0.1)
    except (OSError, ValueError, IndexError):
        pass
    lock.unlink(missing_ok=True)


def find_own_chrome(bot_dir: Path) -> str | None:
    """A Chrome the bot started itself (e.g. from bash, for a script that drives it over
    DevTools): any running Chrome with remote debugging on whose --user-data-dir is inside the
    bot's folder. Returns its endpoint so the live panel can show it too."""
    import re
    root = str(Path(bot_dir).resolve())
    try:
        ps = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return None
    for line in ps.splitlines():
        if "--type=" in line or "--remote-debugging-port=" not in line:
            continue  # skip helper processes; only browsers with DevTools on
        prof = re.search(r"--user-data-dir=(\S+)", line)
        port = re.search(r"--remote-debugging-port=(\d+)", line)
        if not (prof and port):
            continue
        try:
            inside = Path(prof.group(1)).resolve().is_relative_to(root)
        except OSError:
            continue
        if not inside:
            continue
        n = port.group(1)
        if n == "0":  # Chrome picked the port; it's written in the profile
            try:
                n = (Path(prof.group(1)) / "DevToolsActivePort").read_text().split("\n", 1)[0].strip()
            except OSError:
                continue
        endpoint = f"http://127.0.0.1:{n}"
        try:
            with urllib.request.urlopen(f"{endpoint}/json/version", timeout=1):
                return endpoint
        except Exception:  # noqa: BLE001 - not answering; keep looking
            continue
    return None


def page_targets(endpoint: str) -> list[dict]:
    with urllib.request.urlopen(f"{endpoint}/json/list", timeout=3) as r:
        return [t for t in json.load(r) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]


async def screencast(endpoint: str, stop: asyncio.Event, max_width: int = 1280, quality: int = 60):
    """Yield {"url", "title", "jpeg"} frames from the browser's current tab until `stop` is set.
    Follows the bot to a new tab: the first page target in Chrome's list is the most recently
    focused one. Frames only arrive when the page changes, so an idle page costs nothing."""
    import websockets

    while not stop.is_set():
        try:
            targets = await asyncio.to_thread(page_targets, endpoint)
        except Exception:  # noqa: BLE001 - browser gone
            return
        if not targets:
            await asyncio.sleep(1)
            continue
        target = targets[0]
        try:
            async with websockets.connect(target["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024) as ws:
                await ws.send(json.dumps({"id": 1, "method": "Page.startScreencast",
                                          "params": {"format": "jpeg", "quality": quality, "maxWidth": max_width,
                                                     "maxHeight": max_width, "everyNthFrame": 1}}))
                yield {"url": target.get("url", ""), "title": target.get("title", ""), "jpeg": None}
                last_check = time.monotonic()
                while not stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        raw = None
                    if raw:
                        msg = json.loads(raw)
                        if msg.get("method") == "Page.screencastFrame":
                            p = msg["params"]
                            await ws.send(json.dumps({"id": 2, "method": "Page.screencastFrameAck",
                                                      "params": {"sessionId": p["sessionId"]}}))
                            yield {"url": target.get("url", ""), "title": target.get("title", ""), "jpeg": p["data"]}
                    if time.monotonic() - last_check > 2:  # did the bot switch tabs or navigate?
                        last_check = time.monotonic()
                        now = await asyncio.to_thread(page_targets, endpoint)
                        if not now:
                            break
                        if now[0]["id"] != target["id"]:
                            break  # reconnect to the new tab
                        if (now[0].get("url"), now[0].get("title")) != (target.get("url"), target.get("title")):
                            target = now[0]
                            yield {"url": target.get("url", ""), "title": target.get("title", ""), "jpeg": None}
        except Exception as e:  # noqa: BLE001 - tab closed mid-stream; look again
            log.debug("screencast reconnect: %s", e)
            await asyncio.sleep(0.5)


def snapshot_jpeg(endpoint: str) -> bytes | None:
    """One screenshot of the current tab (for clients that don't stream)."""
    import asyncio as _a

    async def go():
        import websockets
        t = page_targets(endpoint)
        if not t:
            return None
        async with websockets.connect(t[0]["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Page.captureScreenshot", "params": {"format": "jpeg", "quality": 70}}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == 1:
                    return base64.b64decode(msg["result"]["data"])
    try:
        return _a.run(go())
    except Exception:  # noqa: BLE001
        return None


host = BrowserHost()
atexit.register(host.stop_all)  # don't leave headless Chromes behind when the server stops
