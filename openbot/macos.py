"""Operating this Mac for bots: the `mac` tool (apps, URLs, files, AppleScript) and Claude's
computer-use actions (screenshots, mouse, keyboard) on the real screen.

Screen control needs two macOS permissions for the process that runs the server (Terminal, if
you start it with ./run.sh there; the Open Bot app, if you start it from the menu bar):
Screen Recording (to see other apps' windows) and Accessibility (to click and type).
`permissions()` reports both; nothing here asks for them silently.

Coordinates: the model sees screenshots scaled to fit SHOT_MAX (default 1280x800) and answers in
those pixels; we map them to screen points (what Quartz events use). Main display only.
"""
from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

SHOT_MAX = (1280, 800)
_lock = threading.Lock()  # one bot at a time drives the mouse and keyboard

# Actions that only look (or move the pointer / scroll) run without approval; the rest act.
LOOK_ACTIONS = {"screenshot", "zoom", "cursor_position", "wait", "mouse_move", "scroll"}
MAC_LOOK_COMMANDS = {"list_apps", "frontmost_app"}


class MacError(Exception):
    pass


# ---- Chrome is the only browser --------------------------------------------------
# Anything a bot does that involves a web browser uses Google Chrome: links open in Chrome, other
# browsers can't be opened or scripted, and screen input is refused while one is in front.
CHROME = "Google Chrome"
CHROME_ID = "com.google.Chrome"
_WEB_FILES = (".html", ".htm", ".xhtml", ".webloc", ".url", ".svg")


def _workspace():
    import AppKit
    return AppKit.NSWorkspace.sharedWorkspace()


def browser_paths() -> set[str]:
    """Every installed app macOS lists as able to open https links (i.e. web browsers)."""
    import AppKit
    try:
        urls = _workspace().URLsForApplicationsToOpenURL_(AppKit.NSURL.URLWithString_("https://example.com"))
        return {str(u.path()).rstrip("/") for u in urls or []}
    except Exception:  # noqa: BLE001 - older macOS: fall back to the usual suspects
        return {f"/Applications/{n}.app" for n in ("Safari", "Firefox", "Arc", "Microsoft Edge", "Brave Browser",
                                                   "Opera", "Vivaldi", "Chromium", "Orion", "Zen", "DuckDuckGo")}


def _app_path(app: str) -> str | None:
    """Resolve an app name ("Safari") or bundle id to its .app path, if installed."""
    ws = _workspace()
    url = ws.URLForApplicationWithBundleIdentifier_(app) if "." in app and " " not in app else None
    path = str(url.path()) if url else ws.fullPathForApplication_(app)
    return str(path).rstrip("/") if path else None


def _bundle_id(path: str) -> str:
    import AppKit
    b = AppKit.NSBundle.bundleWithPath_(path)
    return str(b.bundleIdentifier()) if b and b.bundleIdentifier() else ""


def other_browser(app: str) -> str | None:
    """If `app` is a web browser other than Google Chrome, its name; else None."""
    path = _app_path(app)
    if not path or _bundle_id(path) == CHROME_ID:
        return None
    return Path(path).stem if path in browser_paths() else None


def _refuse_browser(name: str) -> MacError:
    return MacError(f"{name} is a web browser, and bots may only use Google Chrome. Use open_url (it opens in "
                    "Chrome), or your Browser connector.")


def _front_app() -> tuple[str, str, str]:
    """(name, bundle id, path) of the app in front."""
    a = _workspace().frontmostApplication()
    return str(a.localizedName() or ""), str(a.bundleIdentifier() or ""), str(a.bundleURL().path() if a.bundleURL() else "")


def _check_front_not_other_browser() -> None:
    name, bid, path = _front_app()
    if bid != CHROME_ID and path.rstrip("/") in browser_paths():
        raise MacError(f"{name} is in front. It's a web browser, and bots may only use Google Chrome: bring Chrome "
                       f"to the front (mac focus_app \"Google Chrome\") or open the page there with open_url.")


# ---- permissions ------------------------------------------------------------------
def permissions() -> dict:
    """Whether this process may record the screen and post input events."""
    try:
        import ApplicationServices
        import Quartz
        return {"screen_recording": bool(Quartz.CGPreflightScreenCaptureAccess()),
                "accessibility": bool(ApplicationServices.AXIsProcessTrusted()), "available": True}
    except ImportError:
        return {"screen_recording": False, "accessibility": False, "available": False}


def _need(perm: str) -> None:
    p = permissions()
    if not p["available"]:
        raise MacError("Screen control needs the pyobjc packages: .venv/bin/pip install -e . (macOS only).")
    if perm == "screen" and not p["screen_recording"]:
        raise MacError("Open Bot can't see the screen yet. The user must allow Screen Recording for the app "
                       "that runs the server (System Settings → Privacy & Security → Screen Recording), then "
                       "restart Open Bot. Tell the user; don't retry until they have.")
    if perm == "input" and not p["accessibility"]:
        raise MacError("Open Bot can't click or type yet. The user must allow Accessibility for the app that "
                       "runs the server (System Settings → Privacy & Security → Accessibility), then restart "
                       "Open Bot. Tell the user; don't retry until they have.")


# ---- geometry ---------------------------------------------------------------------
def screen_points() -> tuple[float, float]:
    import Quartz
    b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    return b.size.width, b.size.height


def shot_size() -> tuple[int, int]:
    """The size of the screenshots the model sees (fits SHOT_MAX, keeps the screen's shape)."""
    w, h = screen_points()
    scale = min(SHOT_MAX[0] / w, SHOT_MAX[1] / h, 1.0)
    return max(1, round(w * scale)), max(1, round(h * scale))


def _to_points(xy) -> tuple[float, float]:
    if not (isinstance(xy, (list, tuple)) and len(xy) == 2 and all(isinstance(v, (int, float)) for v in xy)):
        raise MacError("coordinate must be [x, y] in screenshot pixels")
    sw, sh = shot_size()
    pw, ph = screen_points()
    x, y = float(xy[0]), float(xy[1])
    if not (0 <= x <= sw and 0 <= y <= sh):
        raise MacError(f"coordinate {list(xy)} is outside the screen (screenshots are {sw}x{sh})")
    return x * pw / sw, y * ph / sh


def _from_points(x: float, y: float) -> list[int]:
    sw, sh = shot_size()
    pw, ph = screen_points()
    return [round(x * sw / pw), round(y * sh / ph)]


# ---- screenshots ------------------------------------------------------------------
def _capture(region_points: tuple[float, float, float, float] | None, out_size: tuple[int, int]) -> str:
    """Capture the main display (or a region in points), resize to out_size, return base64 JPEG."""
    _need("screen")
    with tempfile.TemporaryDirectory() as d:
        raw, out = Path(d) / "s.png", Path(d) / "s.jpg"
        cmd = ["screencapture", "-x", "-C", "-m"]  # silent, with cursor, main display
        if region_points:
            x0, y0, x1, y1 = region_points
            cmd += ["-R", f"{x0:.0f},{y0:.0f},{max(1, x1 - x0):.0f},{max(1, y1 - y0):.0f}"]
        subprocess.run([*cmd, str(raw)], check=True, timeout=15)
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "80", "-z", str(out_size[1]),
                        str(out_size[0]), str(raw), "--out", str(out)], check=True, timeout=15, capture_output=True)
        return base64.b64encode(out.read_bytes()).decode()


def _image(b64: str) -> list[dict]:
    return [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}}]


def screenshot() -> list[dict]:
    return _image(_capture(None, shot_size()))


def zoom(region) -> list[dict]:
    if not (isinstance(region, (list, tuple)) and len(region) == 4):
        raise MacError("region must be [x0, y0, x1, y1] in screenshot pixels")
    x0, y0 = _to_points(region[:2])
    x1, y1 = _to_points(region[2:])
    if x1 <= x0 or y1 <= y0:
        raise MacError("region must have x1 > x0 and y1 > y0")
    # Show the region at up to SHOT_MAX, keeping its shape, at the screen's full detail.
    w, h = x1 - x0, y1 - y0
    scale = min(SHOT_MAX[0] / w, SHOT_MAX[1] / h)
    return _image(_capture((x0, y0, x1, y1), (max(1, round(w * scale)), max(1, round(h * scale)))))


# ---- input events -----------------------------------------------------------------
_MODS = {"shift": "Shift", "ctrl": "Control", "control": "Control", "alt": "Alternate", "option": "Alternate",
         "opt": "Alternate", "cmd": "Command", "command": "Command", "super": "Command", "meta": "Command",
         "win": "Command", "fn": "SecondaryFn"}

# macOS virtual key codes (US layout). xdotool-style names are what the model uses.
_KEYS = {
    **{c: k for c, k in zip("asdfhgzxcv", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9])},
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22,
    "5": 23, "=": 24, "equal": 24, "9": 25, "7": 26, "-": 27, "minus": 27, "8": 28, "0": 29, "]": 30,
    "bracketright": 30, "o": 31, "u": 32, "[": 33, "bracketleft": 33, "i": 34, "p": 35, "l": 37, "j": 38,
    "'": 39, "apostrophe": 39, "k": 40, ";": 41, "semicolon": 41, "\\": 42, "backslash": 42, ",": 43,
    "comma": 43, "/": 44, "slash": 44, "n": 45, "m": 46, ".": 47, "period": 47, "`": 50, "grave": 50,
    "return": 36, "enter": 36, "kp_enter": 76, "tab": 48, "space": 49, "backspace": 51, "delete": 117,
    "escape": 53, "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119,
    "page_up": 116, "prior": 116, "page_down": 121, "next": 121, "caps_lock": 57,
    **{f"f{i}": k for i, k in zip(range(1, 13), [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111])},
}


def _flags(mods: list[str]) -> int:
    import Quartz
    f = 0
    for m in mods:
        name = _MODS.get(m.lower())
        if not name:
            raise MacError(f"unknown modifier {m!r}")
        f |= getattr(Quartz, f"kCGEventFlagMask{name}")
    return f


def _post(ev) -> None:
    import Quartz
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def _cursor() -> tuple[float, float]:
    import Quartz
    p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return p.x, p.y


def _mouse(kind: str, x: float, y: float, button: str = "left", clicks: int = 1, flags: int = 0) -> None:
    import Quartz
    btn = {"left": Quartz.kCGMouseButtonLeft, "right": Quartz.kCGMouseButtonRight,
           "middle": Quartz.kCGMouseButtonCenter}[button]
    types = {
        ("down", "left"): Quartz.kCGEventLeftMouseDown, ("up", "left"): Quartz.kCGEventLeftMouseUp,
        ("down", "right"): Quartz.kCGEventRightMouseDown, ("up", "right"): Quartz.kCGEventRightMouseUp,
        ("down", "middle"): Quartz.kCGEventOtherMouseDown, ("up", "middle"): Quartz.kCGEventOtherMouseUp,
        ("drag", "left"): Quartz.kCGEventLeftMouseDragged, ("move", "left"): Quartz.kCGEventMouseMoved,
    }
    ev = Quartz.CGEventCreateMouseEvent(None, types[(kind, button)], (x, y), btn)
    if clicks > 1:
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, clicks)
    if flags:
        Quartz.CGEventSetFlags(ev, flags)
    _post(ev)


def _click(xy, button: str, count: int, mods_text: str | None) -> None:
    x, y = _to_points(xy) if xy is not None else _cursor()
    flags = _flags(_split(mods_text)) if mods_text else 0
    _mouse("move", x, y)
    time.sleep(0.03)
    for n in range(1, count + 1):
        _mouse("down", x, y, button, n, flags)
        _mouse("up", x, y, button, n, flags)
        time.sleep(0.04)


def _split(combo: str) -> list[str]:
    return [p for p in str(combo).replace(" ", "").split("+") if p]


def _key_combo(combo: str, hold: float = 0.0) -> None:
    import Quartz
    parts = _split(combo)
    if not parts:
        raise MacError("key needs text, e.g. 'cmd+s' or 'Return'")
    *mods, key = parts
    code = _KEYS.get(key.lower())
    if code is None:
        if len(key) == 1:  # a character not on the map (e.g. 'A', '!'): type it
            if mods:
                raise MacError(f"can't combine modifiers with {key!r}; use its key name")
            return _type_text(key)
        raise MacError(f"unknown key {key!r}")
    flags = _flags(mods) if mods else 0
    down = Quartz.CGEventCreateKeyboardEvent(None, code, True)
    up = Quartz.CGEventCreateKeyboardEvent(None, code, False)
    if flags:
        Quartz.CGEventSetFlags(down, flags)
        Quartz.CGEventSetFlags(up, flags)
    _post(down)
    if hold:
        time.sleep(hold)
    _post(up)


def _type_text(text: str) -> None:
    import Quartz
    for i in range(0, len(text), 16):  # macOS caps a keyboard event's string length
        chunk = text[i:i + 16]
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(ev, len(chunk), chunk)
            _post(ev)
        time.sleep(0.01)


def _scroll(xy, direction: str, amount: int, mods_text: str | None) -> None:
    import Quartz
    if xy is not None:
        x, y = _to_points(xy)
        _mouse("move", x, y)
    amount = max(1, min(int(amount or 3), 30))
    dy = {"up": amount, "down": -amount}.get(direction, 0)
    dx = {"left": amount, "right": -amount}.get(direction, 0)
    if not (dx or dy):
        raise MacError("scroll_direction must be up, down, left or right")
    ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2, dy, dx)
    if mods_text:
        Quartz.CGEventSetFlags(ev, _flags(_split(mods_text)))
    _post(ev)


def _drag(start, end, mods_text: str | None) -> None:
    x0, y0 = _to_points(start)
    x1, y1 = _to_points(end)
    flags = _flags(_split(mods_text)) if mods_text else 0
    _mouse("move", x0, y0)
    _mouse("down", x0, y0, flags=flags)
    steps = 12
    for i in range(1, steps + 1):
        _mouse("drag", x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps, flags=flags)
        time.sleep(0.015)
    _mouse("up", x1, y1, flags=flags)


# ---- the computer action entry point -----------------------------------------------
def computer(action: str, args: dict) -> list[dict] | str:
    """Run one computer-use action. Returns image blocks for screenshot/zoom, else short text."""
    if action == "screenshot":
        return screenshot()
    if action == "zoom":
        return zoom(args.get("region"))
    if action == "cursor_position":
        _need("screen")
        return "Cursor at " + str(_from_points(*_cursor()))
    if action == "wait":
        time.sleep(max(0.0, min(float(args.get("duration") or 1), 30.0)))
        return "OK"
    _need("input")
    if action not in LOOK_ACTIONS:
        _check_front_not_other_browser()
    with _lock:
        if action in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
            button = {"right_click": "right", "middle_click": "middle"}.get(action, "left")
            count = {"double_click": 2, "triple_click": 3}.get(action, 1)
            _click(args.get("coordinate"), button, count, args.get("text"))
        elif action == "mouse_move":
            _mouse("move", *_to_points(args.get("coordinate")))
        elif action == "left_click_drag":
            _drag(args.get("start_coordinate"), args.get("coordinate"), args.get("text"))
        elif action in ("left_mouse_down", "left_mouse_up"):
            x, y = _cursor()
            _mouse("down" if action == "left_mouse_down" else "up", x, y)
        elif action == "scroll":
            _scroll(args.get("coordinate"), args.get("scroll_direction"), args.get("scroll_amount"), args.get("text"))
        elif action == "type":
            text = args.get("text")
            if not isinstance(text, str) or not text:
                raise MacError("type needs text")
            _type_text(text)
        elif action == "key":
            repeat = max(1, min(int(args.get("repeat") or 1), 100))
            for _ in range(repeat):
                _key_combo(args.get("text") or "")
                time.sleep(0.02)
        elif action == "hold_key":
            _key_combo(args.get("text") or "", hold=max(0.0, min(float(args.get("duration") or 1), 30.0)))
        else:
            raise MacError(f"unsupported action {action!r}")
    time.sleep(0.15)  # let the UI react before the next screenshot
    return "OK"


# ---- the `mac` tool: apps, URLs, files, AppleScript --------------------------------
def _run(cmd: list[str], timeout: int = 30) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise MacError((r.stderr or r.stdout).strip()[:500] or f"{cmd[0]} failed ({r.returncode})")
    return r.stdout.strip()


def _osascript(script: str, timeout: int = 60) -> str:
    return _run(["osascript", "-e", script], timeout=timeout)


def mac(args: dict) -> str:
    cmd = args.get("command")
    app = (args.get("app") or "").strip()
    if cmd == "list_apps":
        apps = [str(a.localizedName()) for a in _workspace().runningApplications() if a.activationPolicy() == 0]
        return "Running apps: " + ", ".join(apps)
    if cmd == "frontmost_app":
        return _front_app()[0]
    if cmd in ("open_app", "focus_app"):
        if not app:
            raise MacError("app is required, e.g. \"Notes\"")
        if (name := other_browser(app)):
            raise _refuse_browser(name)
        _run(["open", "-a", app])
        return f"{app} is open and in front."
    if cmd == "quit_app":
        if not app:
            raise MacError("app is required")
        _osascript(f'tell application "{_as_str(app)}" to quit')
        return f"Asked {app} to quit."
    if cmd == "open_url":
        url = (args.get("url") or "").strip()
        if not url.startswith(("http://", "https://", "mailto:")):
            raise MacError("url must start with http://, https:// or mailto:")
        if url.startswith("mailto:"):
            _run(["open", url])
            return f"Opened {url} in the mail app."
        _run(["open", "-a", CHROME, url])  # web pages always open in Chrome, whatever `app` says
        return f"Opened {url} in Google Chrome."
    if cmd == "open_file":
        path = os.path.expanduser((args.get("path") or "").strip())
        if not path or not os.path.exists(path):
            raise MacError(f"no such file or folder: {path!r}")
        if app and (name := other_browser(app)):
            raise _refuse_browser(name)
        if not app and path.lower().endswith(_WEB_FILES):
            app = CHROME  # a web page would open in the default browser
        _run(["open", *(["-a", app] if app else []), path])
        return f"Opened {path}" + (f" in {app}." if app else ".")
    if cmd == "applescript":
        script = args.get("script")
        if not isinstance(script, str) or not script.strip():
            raise MacError("script is required")
        _check_script_browsers(script)
        return _osascript(script, timeout=120) or "(no output)"
    raise MacError(f"unknown command {cmd!r}")


def _check_script_browsers(script: str) -> None:
    """AppleScript may drive Chrome but no other browser, and may not open links in the default one."""
    import re
    for m in re.finditer(r'\b(?:application|app)\s+(?:id\s+)?"([^"]+)"', script, re.I):
        if (name := other_browser(m.group(1))):
            raise _refuse_browser(name)
    if re.search(r"\bopen\s+location\b", script, re.I) or re.search(r'do shell script\s+"[^"]*\bopen\s+(?!-a\s+(?:\\?"|\x27)?Google Chrome)[^"]*https?://', script, re.I):
        raise MacError("That would open a link in the default browser. Use open_url instead: it opens in Google Chrome.")


def _as_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def describe(action: str, args: dict) -> str:
    """One line for an approval card: what the bot wants to do on the screen."""
    if action in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
        where = args.get("coordinate")
        mods = f" with {args['text']}" if args.get("text") else ""
        return f"{action.replace('_', ' ')} at {where if where else 'the pointer'}{mods}"
    if action == "type":
        t = str(args.get("text", ""))
        return f'type "{t[:120]}{"…" if len(t) > 120 else ""}"'
    if action in ("key", "hold_key"):
        return f"press {args.get('text')}" + (f" ×{args['repeat']}" if args.get("repeat", 1) != 1 else "")
    if action == "left_click_drag":
        return f"drag from {args.get('start_coordinate')} to {args.get('coordinate')}"
    return action.replace("_", " ")
