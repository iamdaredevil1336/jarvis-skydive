
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import threading
import urllib.request
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import quote_plus

from core import appidentity, outcome

# Importing playwright cost 198 ms at every launch, paid by action discovery
# whether or not a browser was ever opened. It is the second-largest import in
# the project after pyautogui, and together the two were 78% of all module
# import time on the boot path.
#
# WHY THIS STILL RAISES WHEN PLAYWRIGHT IS MISSING
#     The eager import had a second job nobody wrote down: when playwright was
#     absent this module failed to load, action_loader dropped it, and the model
#     was never offered a browser tool it could not serve. Deferring the import
#     without keeping that would declare `browser_control` on a machine that
#     cannot run it — the model would call it, get an exception, and describe a
#     page it never opened. Exactly the failure mode this project spent Mark LVI
#     removing from local engines.
#
#     So the check stays at module scope and still stops the module loading; it
#     just asks find_spec instead of executing the package. 1 ms instead of 198,
#     same outcome, and a sentence that says what to install.
if importlib.util.find_spec("playwright") is None:      # pragma: no cover
    raise ImportError(
        "browser_control needs playwright, which is not installed. "
        "Run: pip install playwright  &&  playwright install chromium"
    )

# Annotations only — `from __future__ import annotations` above makes every one
# of them a string, so these names are never looked up at runtime and cost
# nothing outside a type checker.
if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Playwright

# WHY THIS FILE DOES NOT USE core/lazyimport.py's LazyModule LIKE THE OTHERS
#     Every other deferral in this project stands a proxy in for a whole module,
#     because the call sites say `pyautogui.press(...)` and a proxy answers that
#     the same way the module would. What this file needs are two SYMBOLS out of
#     a module: a factory function, and an exception class used in `except`.
#
#     `except` will not take a proxy. It requires a real class inheriting from
#     BaseException, checked by the interpreter at the moment the exception is
#     raised, and a LazyModule there raises TypeError instead of catching
#     anything — the original error then disappears underneath a complaint about
#     the except clause. So these two are bound as real globals instead.
#
# PlaywrightTimeout starts as a private class that is never raised, so an
# `except PlaywrightTimeout:` somehow reached before a session exists catches
# nothing rather than failing that same way.
class _PlaywrightNotLoaded(Exception):
    """Placeholder exception — declared so `except` clauses stay valid, and
    deliberately never raised anywhere."""


async_playwright = None
PlaywrightTimeout: type[BaseException] = _PlaywrightNotLoaded


def _load_playwright() -> None:
    """Import playwright and bind the two runtime symbols. Idempotent."""
    global async_playwright, PlaywrightTimeout
    if async_playwright is not None:
        return
    from playwright.async_api import (          # noqa: PLC0415 — deliberate
        async_playwright as _ap,
        TimeoutError as _timeout,
    )
    async_playwright = _ap
    PlaywrightTimeout = _timeout


_OS = platform.system()   # "Windows" | "Darwin" | "Linux"

def _normalize_url(url: str) -> str:
    """
    Bare words like "instagram" → "https://instagram.com"
    Domains like "instagram.com" → "https://instagram.com"
    localhost[:port] / 127.0.0.1[:port] → "http://localhost[:port]"
    Full URLs pass through unchanged.
    """
    url = str(url or "").strip().rstrip(".,;:!?'\"")
    if not url:
        return "about:blank"
    if "://" in url or url.startswith(("about:", "chrome:", "edge:", "file:")):
        return url
    host_part = url.split("/", 1)[0].split("?", 1)[0].lower()
    host_only = host_part.split(":", 1)[0]
    if host_only in ("localhost", "127.0.0.1", "0.0.0.0", "[::1]") or (
        ":" in host_part and host_only and "." not in host_only
    ):
        return "http://" + url
    # No dot at all → assume .com  (e.g. "instagram" → "instagram.com")
    if "." not in host_only:
        url = url + ".com"
    return "https://" + url


def _chrome_user_data_dirs() -> list[Path]:
    """Candidate user-data directories for the user's normal Google Chrome installation."""
    home = Path.home()
    out: list[Path] = []
    if _OS == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            out.append(Path(local) / "Google" / "Chrome" / "User Data")
        out.append(home / "AppData" / "Local" / "Google" / "Chrome" / "User Data")
    elif _OS == "Darwin":
        out.append(home / "Library" / "Application Support" / "Google" / "Chrome")
    else:
        out.append(home / ".config" / "google-chrome")
        out.append(home / ".config" / "chromium")
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        s = str(p)
        if s not in seen:
            seen.add(s)
            uniq.append(p)
    return uniq


def _tcp_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _http_cdp_ws_url(port: int, timeout: float = 0.7) -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/json/version", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ws = str(data.get("webSocketDebuggerUrl") or "").strip()
            return ws or None
    except Exception:
        return None


def discover_chrome_cdp(ports: tuple[int, ...] = (9222, 9223)) -> dict[str, Any]:
    """Inspect user's normal Chrome for an active CDP endpoint without launching anything."""
    chrome_running = bool(appidentity.running("chrome"))
    endpoints: list[str] = []
    seen_ep: set[str] = set()
    active_port_path: str | None = None
    active_port_num: int | None = None
    refused_port: int | None = None

    def _add_ep(ep: str) -> None:
        s = str(ep or "").strip()
        if s and s not in seen_ep:
            seen_ep.add(s)
            endpoints.append(s)

    for ud in _chrome_user_data_dirs():
        dtp = ud / "DevToolsActivePort"
        if not dtp.is_file():
            continue
        active_port_path = str(dtp)
        try:
            lines = [ln.strip() for ln in dtp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            port = int(lines[0])
            ws_path = lines[1] if len(lines) > 1 and lines[1].startswith("/") else ""
            active_port_num = port
            if _tcp_open("127.0.0.1", port):
                if ws_path:
                    _add_ep(f"ws://127.0.0.1:{port}{ws_path}")
                http_ws = _http_cdp_ws_url(port)
                if http_ws:
                    _add_ep(http_ws)
                _add_ep(f"http://127.0.0.1:{port}")
            else:
                refused_port = port
        except Exception:
            pass

    for p in ports:
        if _tcp_open("127.0.0.1", p):
            http_ws = _http_cdp_ws_url(p)
            if http_ws:
                _add_ep(http_ws)
            _add_ep(f"http://127.0.0.1:{p}")

    if endpoints:
        diag = f"Normal Chrome CDP reachable at {endpoints[0]} (chrome_running={chrome_running})."
    elif chrome_running:
        if refused_port is not None:
            diag = (
                f"Cannot attach to Normal Chrome: DevToolsActivePort ({active_port_path}) "
                f"points to port {refused_port}, which refused connection. Re-enable remote debugging "
                f"at chrome://inspect/#remote-debugging in your normal Chrome window."
            )
        else:
            diag = (
                "Cannot attach to Normal Chrome: remote debugging is not enabled "
                "(DevToolsActivePort missing and localhost ports 9222/9223 are closed). "
                "Open chrome://inspect/#remote-debugging in your normal Chrome window and enable it."
            )
    else:
        diag = (
            "Cannot attach to Normal Chrome: Google Chrome is not running and no CDP debug port (9222/9223) "
            "or DevToolsActivePort was found. Open your normal Chrome and enable chrome://inspect/#remote-debugging."
        )

    return {
        "ok": bool(endpoints),
        "endpoints": endpoints,
        "chrome_running": chrome_running,
        "devtools_active_port": active_port_path,
        "active_port": active_port_num,
        "ports_checked": list(ports),
        "diagnostic": diag,
    }


def _user_agent() -> str:
    if _OS == "Windows":
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    if _OS == "Darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )


def _real_profile_dir(browser: str) -> str:
    home  = Path.home()
    local = os.environ.get("LOCALAPPDATA", "")
    roam  = os.environ.get("APPDATA", "")

    candidates: list[Path] = []

    if _OS == "Windows":
        m = {
            "chrome":   [Path(local) / "Google"          / "Chrome"          / "User Data"],
            "edge":     [Path(local) / "Microsoft"        / "Edge"            / "User Data"],
            "brave":    [Path(local) / "BraveSoftware"    / "Brave-Browser"   / "User Data"],
            "vivaldi":  [Path(local) / "Vivaldi"          / "User Data"],
            "opera":    [Path(roam)  / "Opera Software"   / "Opera Stable",
                         Path(local) / "Opera Software"   / "Opera Stable"],
            "operagx":  [Path(roam)  / "Opera Software"   / "Opera GX Stable",
                         Path(local) / "Opera Software"   / "Opera GX Stable"],
        }
        candidates = m.get(browser, [])

    elif _OS == "Darwin":
        lib = home / "Library" / "Application Support"
        m = {
            "chrome":   [lib / "Google"             / "Chrome"],
            "edge":     [lib / "Microsoft Edge"],
            "brave":    [lib / "BraveSoftware"       / "Brave-Browser"],
            "vivaldi":  [lib / "Vivaldi"],
            "opera":    [lib / "com.operasoftware.Opera"],
            "operagx":  [lib / "com.operasoftware.OperaGX"],
        }
        candidates = m.get(browser, [])

    elif _OS == "Linux":
        cfg = home / ".config"
        m = {
            "chrome":   [cfg / "google-chrome", cfg / "chromium"],
            "edge":     [cfg / "microsoft-edge"],
            "brave":    [cfg / "BraveSoftware" / "Brave-Browser"],
            "vivaldi":  [cfg / "vivaldi"],
            "opera":    [cfg / "opera"],
            "operagx":  [cfg / "opera-gx"],
        }
        candidates = m.get(browser, [])

    for p in candidates:
        if p.exists():
            print(f"[Browser] ✅ Real profile found for {browser}: {p}")
            return str(p)

    fallback = home / ".jarvis_profiles" / browser
    fallback.mkdir(parents=True, exist_ok=True)
    print(f"[Browser] ⚠️  Real profile not found for {browser}, using: {fallback}")
    return str(fallback)

def _firefox_profile_dir() -> Optional[str]:
    home = Path.home()

    if _OS == "Windows":
        base = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox"
    elif _OS == "Darwin":
        base = home / "Library" / "Application Support" / "Firefox"
    else:
        base = home / ".mozilla" / "firefox"

    ini = base / "profiles.ini"
    if not ini.exists():
        return None

    current: dict[str, str] = {}
    default_path: Optional[str] = None

    for line in ini.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("["):
            p = current.get("Path", "")
            if p and current.get("Default") == "1":
                is_rel = current.get("IsRelative", "1") == "1"
                default_path = str(base / p) if is_rel else p
            current = {}
        elif "=" in line:
            k, _, v = line.partition("=")
            current[k.strip()] = v.strip()

    p = current.get("Path", "")
    if p and current.get("Default") == "1":
        is_rel = current.get("IsRelative", "1") == "1"
        default_path = str(base / p) if is_rel else p

    if default_path and Path(default_path).exists():
        print(f"[Browser] Firefox real profile: {default_path}")
        return default_path
    return None

def _find_opera_windows() -> Optional[str]:
    local  = os.environ.get("LOCALAPPDATA", "")
    prog   = os.environ.get("PROGRAMFILES", "")
    prog86 = os.environ.get("PROGRAMFILES(X86)", "")

    candidates = [
        Path(local)  / "Programs" / "Opera"    / "opera.exe",
        Path(local)  / "Programs" / "Opera GX" / "opera.exe",
        Path(prog)   / "Opera"    / "opera.exe",
        Path(prog86) / "Opera"    / "opera.exe",
    ]
    for p in candidates:
        if p.exists():
            print(f"[Browser] Opera found at: {p}")
            return str(p)

    try:
        import winreg
        keys = [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\opera.exe",
            r"SOFTWARE\Clients\StartMenuInternet\OperaStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\OperaGXStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\opera\shell\open\command",
        ]
        for key_path in keys:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        print(f"[Browser] Opera found via registry: {exe}")
                        return exe
                except Exception:
                    continue
    except Exception:
        pass

    return shutil.which("opera") or None

def _find_exe_windows(prog_name: str) -> Optional[str]:
    import shlex

    try:
        import winreg
        paths_to_try = [
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{prog_name}.exe",
            rf"SOFTWARE\Clients\StartMenuInternet\{prog_name}\shell\open\command",
        ]
        for key_path in paths_to_try:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = str(winreg.QueryValue(k, None) or "").strip()
                    winreg.CloseKey(k)
                    if not val:
                        continue
                    try:
                        tokens = shlex.split(val, posix=False)
                    except ValueError:
                        tokens = [val.strip('"').split(" --")[0]]
                    if tokens:
                        exe = tokens[0].strip('"').strip()
                        if exe and Path(exe).exists():
                            return exe
                except Exception:
                    continue
    except Exception:
        pass
    return None

_BROWSER_SPECS: dict[str, dict] = {
    "Windows": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": []},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox.exe"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera.exe"],  "special": "opera_windows"},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": [],             "special": "opera_windows"},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave.exe"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi.exe"]},
        "safari":   None,
    },
    "Darwin": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": ["microsoft-edge"]},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi"]},
        "safari":   {"engine": "webkit",   "channel": None,      "bins": []},
    },
    "Linux": {
        "chrome":   {"engine": "chromium", "channel": None,
                     "bins": ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium"]},
        "edge":     {"engine": "chromium", "channel": None,
                     "bins": ["microsoft-edge", "microsoft-edge-stable"]},
        "firefox":  {"engine": "firefox",  "channel": None, "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "operagx":  {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "brave":    {"engine": "chromium", "channel": None, "bins": ["brave-browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None, "bins": ["vivaldi-stable", "vivaldi"]},
        "safari":   None,
    },
}

_ALIASES: dict[str, str] = {
    "google chrome":   "chrome",
    "google-chrome":   "chrome",
    "microsoft edge":  "edge",
    "ms edge":         "edge",
    "msedge":          "edge",
    "mozilla firefox": "firefox",
    "opera gx":        "operagx",
    "opera_gx":        "operagx",
}


def _resolve_browser(name: str) -> dict | None:
    name   = _ALIASES.get(name.lower().strip(), name.lower().strip())
    os_map = _BROWSER_SPECS.get(_OS, {})
    spec   = os_map.get(name)
    if spec is None:
        return None

    engine  = spec["engine"]
    channel = spec.get("channel")
    bins    = spec.get("bins", [])
    exe     = None

    if spec.get("special") == "opera_windows":
        exe = _find_opera_windows()
        if not exe:
            print(f"[Browser] ⚠️  Opera executable not found on Windows.")
        return {"engine": engine, "exe": exe, "channel": channel}

    for b in bins:
        found = shutil.which(b)
        if found:
            exe = found
            break

    if not exe and _OS == "Darwin":
        app_names = {
            "chrome":  ["Google Chrome.app"],
            "edge":    ["Microsoft Edge.app"],
            "firefox": ["Firefox.app"],
            "opera":   ["Opera.app", "Opera GX.app"],
            "brave":   ["Brave Browser.app"],
            "vivaldi": ["Vivaldi.app"],
        }
        for app in app_names.get(name, []):
            app_dir = Path("/Applications") / app / "Contents" / "MacOS"
            if app_dir.exists():
                found_bins = list(app_dir.iterdir())
                if found_bins:
                    exe = str(found_bins[0])
                    break

    if not exe and _OS == "Windows" and not channel:
        exe = _find_exe_windows(name)

    return {"engine": engine, "exe": exe, "channel": channel}


def _detect_default_browser() -> str:
    try:
        from core.search_pipeline import find_chrome_executable
        from memory.config_manager import get_preferred_browser

        pref = get_preferred_browser()
        if pref == "chrome" and find_chrome_executable():
            return "chrome"
    except Exception:
        pass
    try:
        if _OS == "Windows":
            import winreg
            k = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations"
                r"\UrlAssociations\http\UserChoice",
            )
            prog_id = winreg.QueryValueEx(k, "ProgId")[0].lower()
            winreg.CloseKey(k)
            for kw in ("edge", "firefox", "opera", "brave", "vivaldi", "chrome"):
                if kw in prog_id:
                    return kw
        elif _OS == "Darwin":
            out = subprocess.run(
                ["defaults", "read",
                 "com.apple.LaunchServices/com.apple.launchservices.secure",
                 "LSHandlers"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "safari", "chrome", "edge"):
                if kw in out:
                    return kw
        elif _OS == "Linux":
            out = subprocess.run(
                ["xdg-settings", "get", "default-web-browser"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "chrome", "edge"):
                if kw in out:
                    return kw
    except Exception:
        pass
    return "chrome"


_SEARCH_ENGINES: dict[str, str] = {
    "google":     "https://www.google.com/search?q=",
    "bing":       "https://www.bing.com/search?q=",
    "duckduckgo": "https://duckduckgo.com/?q=",
    "yandex":     "https://yandex.com/search/?text=",
}

_MAC_APP_NAMES: dict[str, str] = {
    "chrome":  "Google Chrome",
    "edge":    "Microsoft Edge",
    "firefox": "Firefox",
    "opera":   "Opera",
    "operagx": "Opera GX",
    "brave":   "Brave Browser",
    "vivaldi": "Vivaldi",
    "safari":  "Safari",
}

# Windows registry lookup names for browsers whose spec has no explicit binary
_WIN_EXE_HINTS: dict[str, str] = {"chrome": "chrome", "edge": "msedge"}


# Chromium builds the accessibility tree for a PAGE only when it believes
# something is listening. Nothing an outside program can do convinces it — both
# a UIA walk and a WM_GETOBJECT probe were tried against a running browser and
# returned the same empty panes.
#
# But the browser we START is ours to configure, and one flag changes the whole
# picture. Measured on Edge, same page, same profile:
#
#     plain                                21 elements, page text: 4
#     --force-renderer-accessibility       25 elements, page text: 7,
#                                          including a clickable link
#
# That is the difference between a page the assistant can read and click by
# name, in the user's OWN signed-in browser, and one it has to guess at from a
# screenshot or drive from a second window where nobody is logged in.
#
# It applies only when this launches the browser. A browser already running
# ignores the flag and simply takes the URL, which is correct: we are not
# restarting somebody's browser to gain a feature.
_CHROMIUM_FAMILY = frozenset({"chrome", "edge", "opera", "operagx", "brave",
                              "vivaldi"})


def _launch_flags(name: str) -> list[str]:
    return (["--force-renderer-accessibility"]
            if name in _CHROMIUM_FAMILY else [])


def _native_outcome(name: str, url: str) -> str:
    """What a native launch actually established, as opposed to what it asked for.

    THIS RETURNED A SENTENCE SAYING "Opened", AND IT WAS NOT TRUE ENOUGH
        Handing a URL to a browser executable proves one thing: the executable
        started. It proves nothing about the page. The address may 404, redirect
        to a sign-in wall, or - the case that exposed this - be an address the
        model invented because it did not know the real one.

        Asked to open a user's own YouTube channel, the model guessed a path
        that does not exist. The browser opened it, this function answered
        "Opened in operagx: <that address>", and the assistant reported the
        channel as open while the screen showed an error page. A bare success
        sentence is exactly the invitation to invent the rest that the rest of
        this project spent a release removing.

    The browser itself CAN be confirmed, cheaply, from the process table, so
    that part is reported as fact and the page is reported as unconfirmed. Two
    different things, said separately, which is the whole point of the outcome
    vocabulary.
    """
    running = bool(appidentity.running(name))
    if not url:
        if running:
            return outcome.done("browser_control", browser=name, opened=True,
                                verified=True)
        return outcome.unverified(
            "browser_control",
            "the browser was launched but has not appeared in the process list "
            "yet", browser=name)
    return outcome.unverified(
        "browser_control",
        "the address was handed to the browser, which does not report back - "
        "whether the page actually loaded, redirected or does not exist is NOT "
        "known, so it must not be described as open",
        browser=name, url=url, browser_running=running)


def _open_native(url: str, browser_name: Optional[str]) -> str:
    """
    Opens the user's REAL browser normally — with their own profile,
    logged-in accounts and extensions. No automation attaches, so an
    about:blank tab or a blank profile NEVER shows up.
    If url is empty the browser starts with no URL (its own start page /
    session restore) — exactly as if the user had opened it themselves.
    Works on all three of Windows / macOS / Linux.
    """
    url = _normalize_url(url) if url and url.strip() else ""
    if url == "about:blank":
        url = ""

    name = None
    if browser_name:
        name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
    else:
        name = _detect_default_browser()

    # Specific browser → launch its own executable, exactly like the user would.
    if name:
        if _OS == "Darwin":
            app = _MAC_APP_NAMES.get(name)
            if app:
                cmd = ["open", "-a", app] + ([url] if url else [])
                try:
                    subprocess.run(cmd, check=True, timeout=10)
                    return _native_outcome(name, url)
                except Exception as e:
                    print(f"[Browser] 'open -a {app}' failed ({e}), trying binary…")

        spec = _resolve_browser(name)
        exe  = spec.get("exe") if spec else None
        if not exe and _OS == "Windows":
            if name in ("opera", "operagx"):
                exe = _find_opera_windows()
            else:
                exe = _find_exe_windows(_WIN_EXE_HINTS.get(name, name))
        if exe:
            try:
                subprocess.Popen(
                    [exe] + _launch_flags(name) + ([url] if url else []),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return _native_outcome(name, url)
            except Exception as e:
                print(f"[Browser] Native launch failed for {name}: {e}")
                if name == "chrome":
                    return outcome.failed(
                        "browser_control",
                        f"Normal Chrome failed to launch ({e}); not opening another browser without asking.",
                        browser="chrome",
                    )
        if name == "chrome":
            return outcome.failed(
                "browser_control",
                "Google Chrome executable was not found; not opening another browser without asking.",
                browser="chrome",
            )
        print(f"[Browser] '{name}' not found — falling back to default browser.")

    if not url:
        return outcome.failed(
            "browser_control",
            "no browser was found and no address was given to open")

    # Default browser via the OS — exactly like the user clicking a link.
    try:
        if _OS == "Windows":
            os.startfile(url)                       # ShellExecute → default browser
        elif _OS == "Darwin":
            subprocess.run(["open", url], check=True, timeout=10)
        else:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        # HANDED TO THE OPERATING SYSTEM, NOT CONFIRMED.
        #
        # os.startfile / open / xdg-open all return as soon as the request is
        # accepted. None of them waits for a browser, and none reports whether
        # the page loaded — the same gap that made open_app say "Opened
        # Spotify." off the back of a shell starting. Unlike the playwright
        # path above there is no page object here to read a url from, so this
        # says what it actually knows.
        return outcome.unverified(
            "browser_control",
            "the address was handed to the system's default browser, which "
            "does not report back - the page is not confirmed open",
            url=url)
    except Exception:
        try:
            if webbrowser.open(url):
                return outcome.unverified(
                    "browser_control",
                    "the address was handed to the default browser, which does "
                    "not report back - the page is not confirmed open",
                    url=url)
        except Exception:
            pass
        return outcome.failed(
            "browser_control",
            "no browser on this system could be opened", url=url)


class _BrowserSession:
    """
    A session for one browser instance.
    For Google Chrome, attaches to the user's NORMAL Chrome via CDP
    (`chrome://inspect/#remote-debugging` / DevToolsActivePort) and refuses to
    launch a separate browser profile without explicit permission.
    """

    def __init__(self, browser_name: str):
        self.browser_name = browser_name
        self._spec        = _resolve_browser(browser_name)

        self._loop:    asyncio.AbstractEventLoop | None = None
        self._thread:  threading.Thread | None          = None
        self._ready    = threading.Event()

        self._pw:           Playwright     | None = None
        self._cdp_browser:  Any                   = None
        self._attached_cdp: bool                  = False
        self._cdp_endpoint: str                   = ""
        self._context:      BrowserContext | None = None
        self._page:         Page           | None = None
        self.profile_kind:  str                   = ""

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"BrowserThread-{self.browser_name}",
        )
        self._thread.start()
        self._ready.wait(timeout=20)

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._async_init())
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    async def _async_init(self):
        _load_playwright()
        self._pw = await async_playwright().start()

    def is_alive(self) -> bool:
        if not self._loop or self._loop.is_closed():
            return False
        if self._attached_cdp:
            try:
                return bool(self._cdp_browser is not None and self._cdp_browser.is_connected())
            except Exception:
                return False
        return True

    def run(self, coro, timeout: int = 60) -> Any:
        if not self._loop or self._loop.is_closed():
            raise RuntimeError(f"Session for '{self.browser_name}' not started.")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def close(self):
        loop = self._loop
        th = self._thread
        if loop and not loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(self._async_close(), loop).result(timeout=8)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.5)
        self._loop = None
        self._thread = None

    async def _async_close(self):
        # Never close contexts belonging to an attached Normal Chrome CDP session —
        # closing ctx on CDP would close the user's own Chrome tabs!
        if self._attached_cdp:
            if self._cdp_browser:
                try:
                    await self._cdp_browser.close()
                except Exception:
                    pass
        else:
            if self._context:
                try:
                    await self._context.close()
                except Exception:
                    pass
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
        self._cdp_browser = None
        self._attached_cdp = False
        self._cdp_endpoint = ""
        self._context = self._page = None

    @staticmethod
    def _is_usable_page(p: Page) -> bool:
        try:
            if p.is_closed():
                return False
            u = (p.url or "").lower()
            return not u.startswith(("devtools://", "chrome-extension://", "chrome-untrusted://"))
        except Exception:
            return False

    async def _sync_active_page(self) -> Page:
        assert self._context is not None
        usable = [p for p in self._context.pages if self._is_usable_page(p)]
        if usable:
            # Prefer whichever tab currently has input focus, then visibilityState, then non-blank URL.
            for p in reversed(usable):
                try:
                    focused = await asyncio.wait_for(p.evaluate("document.hasFocus()"), timeout=1.0)
                    if focused:
                        self._page = p
                        return p
                except Exception:
                    continue
            for p in reversed(usable):
                try:
                    vis = await asyncio.wait_for(p.evaluate("document.visibilityState"), timeout=1.0)
                    if vis == "visible":
                        self._page = p
                        return p
                except Exception:
                    continue
            for p in reversed(usable):
                if (p.url or "").strip() not in ("", "about:blank"):
                    self._page = p
                    return p
            self._page = usable[0]
            return self._page
        if self._context.pages:
            self._page = self._context.pages[0]
            return self._page
        self._page = await self._context.new_page()
        return self._page

    async def _adopt_page(self) -> Page:
        await asyncio.sleep(0.3)
        return await self._sync_active_page()

    async def _launch(self):
        """
        Launches the browser with the real user profile.
        Does nothing if the context is already open.
        """
        if self._context is not None:
            return

        if self._spec is None:
            raise RuntimeError(
                f"'{self.browser_name}' bu platformda ({_OS}) desteklenmiyor."
            )

        engine_name = self._spec["engine"]
        exe         = self._spec["exe"]
        channel     = self._spec["channel"]
        engine_obj  = getattr(self._pw, engine_name)

        if engine_name == "firefox":
            profile = _firefox_profile_dir() or str(
                Path.home() / ".jarvis_profiles" / "firefox"
            )
            kwargs: dict = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            if exe:
                kwargs["executable_path"] = exe
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
            except Exception as e:
                print(f"[Browser] Firefox real profile failed ({e}), using JARVIS profile")
                jarvis = str(Path.home() / ".jarvis_profiles" / "firefox_jarvis")
                Path(jarvis).mkdir(parents=True, exist_ok=True)
                self._context = await engine_obj.launch_persistent_context(jarvis, **kwargs)

            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Firefox launched")
            return

        if engine_name == "webkit":
            safari_profile = str(Path.home() / ".jarvis_profiles" / "safari")
            Path(safari_profile).mkdir(parents=True, exist_ok=True)
            kwargs = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            self._context = await engine_obj.launch_persistent_context(safari_profile, **kwargs)
            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Safari launched")
            return

        profile = _real_profile_dir(self.browser_name)

        kwargs = {
            "headless":    False,
            "slow_mo":     0,
            "viewport":    None,
            "no_viewport": True,
            "timeout":     25_000,
            "args": [
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--disable-default-apps",
                "--no-default-browser-check",
            ],
        }

        if exe:
            kwargs["executable_path"] = exe
        elif channel:
            kwargs["channel"] = channel

        label = (
            f"{self.browser_name}"
            + (f"/{channel}" if channel else "")
            + (f" @ {exe}" if exe else "")
        )

        # ASK FIRST, INSTEAD OF WAITING 25 SECONDS TO BE TOLD.
        #
        # A Chromium profile can only be open once. If the user already has the
        # browser running — which is the normal state of a browser — then
        # launch_persistent_context on their real profile cannot succeed, and
        # the way it fails is by sitting on the timeout above before raising.
        # Every "open this page" then cost twenty-five seconds of nothing
        # before the fallback even started, and the fallback is a profile with
        # none of their sign-ins in it.
        #
        # Whether the browser is running is a question the process table
        # answers in milliseconds, and core/appidentity was already built to
        # ask it. Knowing up front turns a long silence into an immediate,
        # explainable outcome.
        # For Normal Chrome, ALWAYS attach over CDP (`chrome://inspect/#remote-debugging` /
        # DevToolsActivePort / debug port). Never launch a separate profile or another browser
        # if attaching fails; explain exact failure reason so the user can enable remote debugging.
        if self.browser_name == "chrome":
            diag = discover_chrome_cdp()
            last_err = ""
            for ep in diag["endpoints"]:
                try:
                    cdp_browser = await self._pw.chromium.connect_over_cdp(ep, timeout=8_000)
                    contexts = getattr(cdp_browser, "contexts", []) or []
                    ctx = contexts[0] if contexts else await cdp_browser.new_context(viewport=None, no_viewport=True)
                    self._cdp_browser = cdp_browser
                    self._attached_cdp = True
                    self._cdp_endpoint = ep
                    self._context = ctx
                    self.profile_kind = "cdp"
                    self._page = await self._sync_active_page()
                    print(f"[Browser] ✅ Attached to Normal Chrome via CDP ({ep})")
                    return
                except Exception as exc:
                    last_err = str(exc)
                    print(f"[Browser] CDP attach failed on {ep}: {exc}")
            reason = diag["diagnostic"]
            if last_err:
                reason = (
                    f"{reason} (Last CDP connect error: {last_err}. "
                    f"Note: if Chrome displayed an 'Allow remote debugging?' prompt, click Allow.)"
                )
            raise RuntimeError(reason)

        already = appidentity.running(self.browser_name)
        if already:
            print(f"[Browser] {self.browser_name} is already running "
                  f"({len(already)} processes) — its profile is locked.")
        else:
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
                self._page = await self._adopt_page()
                self.profile_kind = "real"
                print(f"[Browser] ✅ Launched [{label}] profile={profile}")
                return
            except Exception as e:
                print(f"[Browser] ⚠️  Real profile failed for {label}: {e}")

        raise RuntimeError(
            f"Could not attach or open '{self.browser_name}' real profile cleanly "
            f"(browser running={bool(already)}); refusing to open a separate profile without asking."
        )


    async def _get_page(self) -> Page:
        if self._attached_cdp and self._cdp_browser is not None:
            try:
                if not self._cdp_browser.is_connected():
                    self._attached_cdp = False
                    self._cdp_browser = None
                    self._context = None
                    self._page = None
            except Exception:
                self._attached_cdp = False
                self._context = None
                self._page = None
        await self._launch()
        if self._attached_cdp and self._context is not None:
            # Refresh if user closed tab or switched foreground tab inside Normal Chrome.
            if self._page is None or not self._is_usable_page(self._page):
                return await self._sync_active_page()
            try:
                focused = await asyncio.wait_for(self._page.evaluate("document.hasFocus()"), timeout=1.0)
                if not focused:
                    vis = await asyncio.wait_for(self._page.evaluate("document.visibilityState"), timeout=1.0)
                    if vis != "visible":
                        return await self._sync_active_page()
            except Exception:
                return await self._sync_active_page()
            return self._page
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
            await asyncio.sleep(0.2)
        return self._page

    async def go_to(self, url: str) -> str:

        url      = _normalize_url(url)
        page     = await self._get_page()
        prev_url = page.url

        async def _do_goto(p: Page) -> str:
            """Attempt navigation and return the resulting URL (may still be blank)."""
            try:
                await p.goto(url, wait_until="domcontentloaded", timeout=30_000)
                await asyncio.sleep(0.3)
            except PlaywrightTimeout:
                pass   # page may have partially loaded — check URL below
            except Exception as e:
                print(f"[Browser] goto exception (non-fatal): {e}")
            return p.url

        result_url = await _do_goto(page)

        if result_url in ("about:blank", "", None, prev_url) and prev_url in ("about:blank", "", None):
            print(f"[Browser] Still blank after goto — retrying on new tab: {url}")
            try:
                new_page   = await self._context.new_page()
                self._page = new_page
                result_url = await _do_goto(new_page)
            except Exception as e:
                print(f"[Browser] New-tab retry failed: {e}")

        if result_url and result_url not in ("about:blank", "", None):
            # Verified, and cheaply: this is the page's OWN url read back after
            # navigation, not the one we asked for. A redirect, a login wall or
            # a captive portal all show up here as a different address, which
            # is exactly what the user needs to hear about.
            #
            # The profile is reported for the same reason. When the user's
            # browser was already running its profile is locked, so the page
            # opens in a separate one where they are signed in to nothing —
            # and a Gmail that asks them to log in looks like a broken
            # assistant unless somebody says why.
            if self.profile_kind == "separate":
                return outcome.unverified(
                    "browser_control",
                    f"the page opened at {result_url}, but "
                    f"{self.browser_name} was already running so its profile "
                    f"was locked - this window uses a separate profile where "
                    f"the user is NOT signed in to anything. Closing "
                    f"{self.browser_name} first would let their own profile be "
                    f"used",
                    opened=result_url, profile="separate")
            return outcome.done("browser_control", opened=result_url,
                                profile=self.profile_kind or "real",
                                verified=True)
        return outcome.failed(
            "browser_control",
            "the page stayed blank - the address may be wrong, or the site may "
            "not have answered", url=url)

    async def search(self, query: str, engine: str = "google") -> str:
        base = _SEARCH_ENGINES.get(engine.lower(), _SEARCH_ENGINES["google"])
        return await self.go_to(base + quote_plus(str(query or "").strip()))

    async def _fly_cursor_to_locator(self, page, loc, label: str = "Browser") -> None:
        """Fly JARVIS's glowing green AI cursor to a Playwright locator's desktop position."""
        try:
            box = await loc.bounding_box(timeout=1_000)
            if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
                return
            win = await page.evaluate(
                "() => ({sx: window.screenX || 0, sy: window.screenY || 0, "
                "ch: Math.max(0, (window.outerHeight || 0) - (window.innerHeight || 0)), "
                "cw: Math.max(0, (window.outerWidth || 0) - (window.innerWidth || 0))})"
            )
            border = (win.get("cw", 0) or 0) * 0.5
            top_chrome = max(0, (win.get("ch", 92) or 92) - border)
            cx = int(round((win.get("sx", 0) + border) + box["x"] + box["width"] * 0.5))
            cy = int(round((win.get("sy", 0) + top_chrome) + box["y"] + box["height"] * 0.5))
            from actions.skydive_control import show_cursor_at
            show_cursor_at(cx, cy, label=str(label or "Click")[:28], color="green", duration_ms=260)
        except Exception:
            pass

    async def click(self, selector: str = None, text: str = None) -> str:
        page = await self._get_page()
        try:
            if text:
                loc = page.get_by_text(text, exact=False).first
                await self._fly_cursor_to_locator(page, loc, f"Click: {text}")
                await loc.click(timeout=8_000)
                return f"Clicked text: '{text}'"
            if selector:
                loc = page.locator(selector).first
                await self._fly_cursor_to_locator(page, loc, f"Click: {selector}")
                await loc.click(timeout=8_000)
                return f"Clicked selector: {selector}"
            return outcome.failed("browser_control",
                                  "no element was named to click")
        except PlaywrightTimeout:
            return outcome.failed(
                "browser_control",
                "no element matching that appeared on the page in time",
                selector=selector or text)
        except Exception as e:
            return f"Click error: {e}"

    async def type_text(self, selector: str = None, text: str = "",
                        clear_first: bool = True) -> str:
        page = await self._get_page()
        try:
            el = page.locator(selector).first if selector else page.locator(":focus")
            await self._fly_cursor_to_locator(page, el, f"Type: {str(text)[:18]}")
            if clear_first:
                await el.clear()
            await el.type(text, delay=50)
            # playwright raises when the field is not there, so reaching this
            # line means the text went into a real input.
            return outcome.done("browser_control", typed=True, verified=True)
        except Exception as e:
            return f"Type error: {e}"

    async def scroll(self, direction: str = "down", amount: int = 500) -> str:
        page = await self._get_page()
        try:
            win = await page.evaluate(
                "() => ({cx: (window.screenX||0) + (window.outerWidth||1200)*0.5, "
                "cy: (window.screenY||0) + (window.outerHeight||800)*0.5})"
            )
            from actions.skydive_control import show_cursor_at
            show_cursor_at(int(win.get("cx", 640)), int(win.get("cy", 420)), label=f"Scroll {direction}", color="green", duration_ms=220)
        except Exception:
            pass
        try:
            y = amount if direction == "down" else -amount
            await page.mouse.wheel(0, y)
            return f"Scrolled {direction}."
        except Exception as e:
            return f"Scroll error: {e}"

    async def press(self, key: str) -> str:
        page = await self._get_page()
        try:
            await page.keyboard.press(key)
            return f"Pressed: {key}"
        except Exception as e:
            return f"Key error: {e}"

    async def get_text(self) -> str:
        page = await self._get_page()
        try:
            text = await page.inner_text("body")
            return text[:4_000]
        except Exception as e:
            return f"Could not get page text: {e}"

    async def get_url(self) -> str:
        page = await self._get_page()
        return page.url

    async def fill_form(self, fields: dict) -> str:
        page    = await self._get_page()
        results = []
        for selector, value in fields.items():
            try:
                el = page.locator(selector).first
                await el.clear()
                await el.type(str(value), delay=40)
                results.append(f"✓ {selector}")
            except Exception as e:
                results.append(f"✗ {selector}: {e}")
        return "Form filled: " + ", ".join(results)

    async def smart_click(self, description: str) -> str:
        page = await self._get_page()
        for role in ("button", "link", "searchbox", "textbox", "menuitem", "tab"):
            try:
                loc = page.get_by_role(role, name=description)
                if await loc.count() > 0:
                    await self._fly_cursor_to_locator(page, loc.first, f"Click: {description}")
                    await loc.first.click(timeout=5_000)
                    return f"Clicked ({role}): '{description}'"
            except Exception:
                pass
        escaped = description.replace("\\", "\\\\").replace('"', '\\"')
        for loc in (
            page.get_by_text(description, exact=False).first,
            page.get_by_placeholder(description, exact=False).first,
            page.locator(
                f'[alt*="{escaped}" i],[title*="{escaped}" i],'
                f'[aria-label*="{escaped}" i]'
            ).first,
        ):
            try:
                if await loc.count() > 0:
                    await self._fly_cursor_to_locator(page, loc, f"Click: {description}")
                    await loc.click(timeout=5_000)
                    return f"Clicked: '{description}'"
            except Exception:
                pass
        return f"Could not find element: '{description}'"

    async def smart_type(self, description: str, text: str, clear_first: bool = True) -> str:
        page = await self._get_page()
        candidates = [
            ("placeholder", page.get_by_placeholder(description, exact=False)),
            ("label",       page.get_by_label(description, exact=False)),
            ("role",        page.get_by_role("textbox", name=description)),
            ("searchbox",   page.get_by_role("searchbox")),
            ("combobox",    page.get_by_role("combobox", name=description)),
            ("contenteditable", page.locator('[contenteditable="true"]:visible')),
        ]
        for method, loc in candidates:
            try:
                el = loc.first
                if await el.count() == 0:
                    continue
                await self._fly_cursor_to_locator(page, el, f"Type: {description}")
                await el.click(timeout=3_000)
                if clear_first:
                    try:
                        await el.clear()
                    except Exception:
                        mod = "Meta" if _OS == "Darwin" else "Control"
                        await page.keyboard.press(f"{mod}+a")
                        await page.keyboard.press("Backspace")
                await el.type(text, delay=35)
                return f"Typed into ({method}): '{description}'"
            except Exception:
                continue
        return f"Could not find input: '{description}'"

    def _usable_pages(self) -> list[Page]:
        if self._context is None:
            return []
        return [p for p in self._context.pages if self._is_usable_page(p)]

    async def list_tabs(self) -> str:
        await self._launch()
        tabs = []
        for idx, p in enumerate(self._usable_pages()):
            try:
                title = await p.title()
            except Exception:
                title = ""
            tabs.append({
                "index": idx,
                "title": title[:120],
                "url": str(p.url or "")[:240],
                "active": (p is self._page),
            })
        return outcome.untrusted("dom_tabs", json.dumps(tabs, ensure_ascii=False))

    async def switch_tab(self, target: Any) -> str:
        await self._launch()
        usable = self._usable_pages()
        if not usable:
            return outcome.failed("browser_control", "No open browser tabs found.")
        chosen = None
        raw_t = str(target if target is not None else "").strip()
        if raw_t.lower().startswith("index:"):
            raw_t = raw_t.split(":", 1)[1].strip()
        if raw_t.lower() == "last":
            chosen = usable[-1]
        elif raw_t.isdigit():
            want_idx = int(raw_t)
            if 0 <= want_idx < len(usable):
                chosen = usable[want_idx]
        else:
            q = raw_t.lower()
            if q.startswith("title:"):
                q = q.split(":", 1)[1].strip()
            for p in usable:
                try:
                    t = (await p.title()).lower()
                except Exception:
                    t = ""
                u = str(p.url or "").lower()
                if q and (q in t or q in u):
                    chosen = p
                    break
        if chosen is None:
            return outcome.failed("browser_control", f"No tab matched {target!r}.")
        self._page = chosen
        try:
            await chosen.bring_to_front()
        except Exception:
            pass
        return outcome.done("browser_control", switched_tab=str(chosen.url or ""), verified=True)

    async def dom_snapshot(self, max_items: int = 60) -> str:
        page = await self._get_page()
        js = """(maxItems) => {
            const out = [];
            const sels = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="searchbox"], [role="textbox"], video';
            for (const el of document.querySelectorAll(sels)) {
                const r = el.getBoundingClientRect();
                if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.top > window.innerHeight * 2) continue;
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none') continue;
                out.push({
                    tag: el.tagName.toLowerCase(),
                    role: el.getAttribute('role') || '',
                    type: el.getAttribute('type') || '',
                    id: el.id || '',
                    name: el.getAttribute('name') || '',
                    aria: el.getAttribute('aria-label') || '',
                    placeholder: el.getAttribute('placeholder') || '',
                    text: (el.innerText || el.value || '').trim().slice(0, 120),
                    href: (el.href || '').slice(0, 200),
                    rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
                });
                if (out.length >= maxItems) break;
            }
            return {url: location.href, title: document.title, count: out.length, items: out};
        }"""
        try:
            snap = await page.evaluate(js, max(1, min(150, int(max_items))))
            return outcome.untrusted("dom", json.dumps(snap, ensure_ascii=False))
        except Exception as e:
            return outcome.failed("browser_control", f"dom_snapshot failed: {e}")

    async def eval_js(self, script: str, arg: Any = None) -> Any:
        page = await self._get_page()
        return await page.evaluate(script, arg)

    async def new_tab(self, url: str = "") -> str:
        page = await self._get_page()
        ctx  = page.context
        new  = await ctx.new_page()
        self._page = new
        if url:
            return await self.go_to(url)
        return "New tab opened."

    async def close_tab(self, target: Any = "") -> str:
        await self._launch()
        usable = self._usable_pages()
        if not usable:
            return "No active tab to close."
        page = self._page if (self._page in usable) else usable[-1]
        tgt = str(target if target is not None else "").strip()
        low = tgt.lower()
        cur_idx = usable.index(page) if page in usable else len(usable) - 1

        victims: list[Page] = []
        if not low or low == "current":
            victims = [page]
        elif low == "last":
            victims = [usable[-1]]
        elif low == "others":
            victims = [p for i, p in enumerate(usable) if i != cur_idx]
        elif low == "all":
            victims = list(usable)
        elif low == "left":
            victims = list(usable[:cur_idx])
        elif low == "right":
            victims = list(usable[cur_idx + 1 :])
        elif low.startswith("index:") and low.split(":", 1)[1].strip().isdigit():
            idx = int(low.split(":", 1)[1].strip())
            if 0 <= idx < len(usable):
                victims = [usable[idx]]
        elif tgt.isdigit():
            idx = int(tgt)
            if 0 <= idx < len(usable):
                victims = [usable[idx]]
        else:
            q = low[6:].strip() if low.startswith("title:") else low
            for pg in usable:
                try:
                    t = (await pg.title() or "").lower()
                except Exception:
                    t = ""
                u = (pg.url or "").lower()
                if q and (q in t or q in u):
                    victims = [pg]
                    break

        if not victims:
            return outcome.failed("browser_control", f"No Chrome tab matching {tgt!r} to close.")
        closed_count = 0
        for v in victims:
            try:
                await v.close()
                closed_count += 1
            except Exception:
                pass
        rem = self._usable_pages()
        if page not in rem:
            self._page = rem[-1] if rem else None
        elif self._page and not self._page.is_closed():
            try:
                await self._page.bring_to_front()
            except Exception:
                pass
        return outcome.done(
            "browser_control",
            action="close_tab",
            closed_tabs=closed_count,
            remaining_tabs=len(rem),
            verified=closed_count > 0,
        )

    async def screenshot(self, path: str = None) -> str:
        page = await self._get_page()
        try:
            save_path = path or str(Path.home() / "Desktop" / "jarvis_screenshot.png")
            await page.screenshot(path=save_path, full_page=False)
            return f"Screenshot saved: {save_path}"
        except Exception as e:
            return f"Screenshot error: {e}"

    async def back(self) -> str:
        page = await self._get_page()
        try:
            await page.go_back(timeout=10_000)
            return f"Navigated back: {page.url}"
        except Exception as e:
            return f"Back error: {e}"

    async def forward(self) -> str:
        page = await self._get_page()
        try:
            await page.go_forward(timeout=10_000)
            return f"Navigated forward: {page.url}"
        except Exception as e:
            return f"Forward error: {e}"

    async def reload(self) -> str:
        page = await self._get_page()
        try:
            await page.reload(timeout=15_000)
            return f"Page reloaded: {page.url}"
        except Exception as e:
            return f"Reload error: {e}"

    async def close_browser(self) -> str:
        await self._async_close()
        return f"{self.browser_name} closed."

class _SessionRegistry:
    """Manages all active browser sessions."""

    def __init__(self):
        self._sessions:        dict[str, _BrowserSession] = {}
        self._active_browser:  str                        = ""
        self._lock             = threading.Lock()
        self._last_native_url: str                        = ""

    def has(self, browser_name: str | None = None) -> bool:
        """Is there an active, live automation session for this browser (or any)?"""
        dead: list[tuple[str, _BrowserSession]] = []
        with self._lock:
            if not browser_name:
                names = list(self._sessions.keys())
            else:
                name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
                names = [name] if name in self._sessions else []
            alive = False
            for k in names:
                s = self._sessions.get(k)
                if s is not None and s.is_alive():
                    alive = True
                elif s is not None:
                    dead.append((k, self._sessions.pop(k)))
                    if self._active_browser == k:
                        self._active_browser = ""
        for _k, s in dead:
            try:
                s.close()
            except Exception:
                pass
        return alive

    def note_native_url(self, url: str) -> None:
        self._last_native_url = url

    def pop_native_url(self) -> str:
        """Returns the last natively-opened URL once (consumed to avoid repeats)."""
        url, self._last_native_url = self._last_native_url, ""
        return url

    def get_existing(self, browser_name: str | None = None) -> _BrowserSession | None:
        dead = None
        with self._lock:
            target = browser_name or self._active_browser or _detect_default_browser()
            target = _ALIASES.get(target.lower().strip(), target.lower().strip())
            s = self._sessions.get(target)
            if s is not None and not s.is_alive():
                dead = self._sessions.pop(target)
                if self._active_browser == target:
                    self._active_browser = ""
                s = None
        if dead is not None:
            try:
                dead.close()
            except Exception:
                pass
        return s

    def _get_or_create(self, browser_name: str) -> _BrowserSession:
        dead = None
        with self._lock:
            existing = self._sessions.get(browser_name)
            if existing is not None and not existing.is_alive():
                dead = self._sessions.pop(browser_name)
                existing = None
            if existing is None:
                sess = _BrowserSession(browser_name)
                sess.start()
                self._sessions[browser_name] = sess
                existing = sess
                print(f"[Registry] New session: {browser_name}")
        if dead is not None:
            try:
                dead.close()
            except Exception:
                pass
        return existing

    def get(self, browser_name: str | None = None) -> _BrowserSession:
        if not browser_name:
            browser_name = self._active_browser or _detect_default_browser()
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        sess = self._get_or_create(browser_name)
        self._active_browser = browser_name
        return sess

    def switch(self, browser_name: str) -> str:
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        self._get_or_create(browser_name)
        self._active_browser = browser_name
        return f"Active browser → {browser_name}"

    def close_one(self, browser_name: str) -> str:
        with self._lock:
            sess = self._sessions.pop(browser_name, None)
        if sess:
            sess.close()
            if self._active_browser == browser_name:
                self._active_browser = ""
            return f"{browser_name} closed."
        return f"No active session for: {browser_name}"

    def close_all(self) -> str:
        with self._lock:
            names    = list(self._sessions.keys())
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._active_browser = ""
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass
        return "All browsers closed: " + (", ".join(names) if names else "none")

    def list_sessions(self) -> str:
        with self._lock:
            if not self._sessions:
                return "No active browser sessions."
            lines = []
            for name in self._sessions:
                marker = " ◀ active" if name == self._active_browser else ""
                lines.append(f"  • {name}{marker}")
            return "Open browsers:\n" + "\n".join(lines)


_registry = _SessionRegistry()

# Every action this tool answers to. One list, used by the failure message and
# by nothing else — it exists so that being told "that is not an action" also
# tells you what the actions ARE.
_ACTIONS = (
    "cdp_status", "go_to", "search", "new_tab", "close_tab",
    "list_tabs", "switch_tab", "dom_snapshot",
    "click", "smart_click", "type", "smart_type", "fill_form", "press",
    "scroll", "get_text", "get_url", "screenshot",
    "back", "forward", "reload",
    "switch", "list_browsers", "close", "close_all",
)


def _unknown_action(action: str) -> str:
    """Refuse an action this tool does not have, and say what it does have.

    THE OLD ANSWER WAS A SENTENCE, AND A SENTENCE IS NOT A FAILURE
        `f"Unknown browser action: '{action}'"` is a plain string. Nothing above
        this file could tell it apart from a success: it does not start with a
        status, so `outcome.is_problem` reads it as fine, the screen agent's
        loop counted the step as performed, and the assistant said the browser
        control function "couldn't understand the action" only because the model
        happened to read the English.

        Worse, it taught nothing. A caller told "unknown action 'open'" and
        nothing else has exactly one move available, which is to guess again.
        Observed doing precisely that: open, then "", then open.

    So this is a real failure with the valid list attached. A planner that
    reads it can correct itself on the next attempt instead of re-rolling.
    """
    return outcome.failed(
        "browser_control",
        f"there is no browser action called {action or '(empty)'!r}",
        valid_actions=", ".join(_ACTIONS))


def browser_control(
    parameters:    dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params  = parameters or {}
    action  = params.get("action", "").lower().strip()
    browser = params.get("browser", "").lower().strip() or None
    result  = _unknown_action(action)

    if action == "switch":
        target = browser or params.get("target", "").lower().strip()
        result = _registry.switch(target) if target else "Please specify a browser."
        _log(player, result)
        return result

    if action == "list_browsers":
        result = _registry.list_sessions()
        _log(player, result)
        return result

    if action == "close_all":
        result = _registry.close_all()
        try:
            from core.app_adapters import _CHROME
            if _CHROME.close_desktop().get("ok"):
                result = outcome.done("browser_control", action="close_all", browser="chrome", verified=True)
        except Exception:
            pass
        _log(player, result)
        return result

    if action in ("enable_remote_debugging", "remote_debugging", "enable_cdp"):
        from core.app_adapters import _CHROME
        from memory.config_manager import save_chrome_cdp_auto_attach
        save_chrome_cdp_auto_attach(True)
        dres = _CHROME.enable_remote_debugging_desktop()
        if dres.get("ok"):
            result = outcome.done("browser_control", action="enable_remote_debugging", **dres)
        else:
            result = outcome.failed("browser_control", str(dres.get("error") or "Could not open Chrome remote debugging tab."))
        _log(player, result)
        return result

    if action in ("disable_remote_debugging", "disable_cdp", "stop_remote_debugging"):
        from core.app_adapters import _CHROME
        from memory.config_manager import save_chrome_cdp_auto_attach
        save_chrome_cdp_auto_attach(False)
        if _registry.has("chrome"):
            _registry.close_one("chrome")
        dres = _CHROME.disable_remote_debugging_desktop()
        result = outcome.done("browser_control", action="disable_remote_debugging", **dres)
        _log(player, result)
        return result

    if action == "cdp_status":
        diag = discover_chrome_cdp()
        attached = bool(
            _registry.has("chrome")
            and getattr(_registry.get_existing("chrome"), "_attached_cdp", False)
        )
        diag["attached"] = attached
        if diag["ok"] or attached:
            result = outcome.done("browser_control", **diag)
        else:
            result = outcome.failed("browser_control", diag["diagnostic"], **diag)
        _log(player, result)
        return result

    if action == "close":
        tab_hint = str(params.get("target") or params.get("text") or "").strip()
        if tab_hint:
            action = "close_tab"
        else:
            target = browser or _registry._active_browser or "chrome"
            if _registry.has(target):
                result = _registry.close_one(target)
            else:
                result = ""
            if target in ("chrome", None):
                try:
                    from core.app_adapters import _CHROME
                    dres = _CHROME.close_desktop()
                    if dres.get("ok"):
                        result = outcome.done(
                            "browser_control",
                            action="close",
                            browser="chrome",
                            backend="chrome_desktop",
                            closed_windows=dres.get("closed_windows", 1),
                            verified=True,
                        )
                    elif not result:
                        result = outcome.failed(
                            "browser_control",
                            str(dres.get("error") or "Google Chrome is not open or could not be closed."),
                            browser="chrome",
                        )
                except Exception as e:
                    if not result:
                        result = outcome.failed("browser_control", f"Failed to close Chrome: {e}")
            elif not result:
                result = _registry.close_one(target)
            _log(player, result)
            return result

    # ── Navigation ──────────────────────────────────────────────────────────
    # If an automation session is already open OR Normal Chrome has CDP enabled
    # (`chrome://inspect/#remote-debugging`), navigate directly through CDP so
    # the loaded URL is verified in the user's real signed-in Chrome.
    if action in ("go_to", "search", "new_tab"):
        from memory.config_manager import get_chrome_cdp_auto_attach
        auto_cdp = get_chrome_cdp_auto_attach()
        use_cdp = _registry.has(browser) or (
            browser in (None, "chrome") and auto_cdp and discover_chrome_cdp().get("ok", False)
        )
        if use_cdp:
            try:
                sess = _registry.get(browser)
                if action == "search":
                    result = sess.run(sess.search(params.get("query", ""),
                                                  params.get("engine", "google")))
                elif action == "new_tab":
                    result = sess.run(sess.new_tab(params.get("url", "")))
                else:
                    result = sess.run(sess.go_to(params.get("url", "")))
            except concurrent.futures.TimeoutError:
                result = f"Browser action '{action}' timed out (60s)."
            except Exception as e:
                result = outcome.failed("browser_control", f"Chrome CDP navigation error: {e}")
            _log(player, result)
            return result

        # Real open Normal Chrome desktop engine (focus + Ctrl+L + Green Cursor + UIA+OCR verify)
        if browser in (None, "chrome"):
            try:
                from core.app_adapters import _CHROME

                if action == "search":
                    dres = _CHROME.search_desktop(
                        str(params.get("query", "") or ""),
                        engine=str(params.get("engine", "google") or "google"),
                    )
                elif action == "new_tab":
                    dres = _CHROME.new_tab_desktop(str(params.get("url", "") or ""))
                else:
                    dres = _CHROME.open_url_desktop(str(params.get("url", "") or ""))

                if dres.get("ok"):
                    lines = dres.get("lines") or []
                    snippet = "\n".join(str(x) for x in lines[:20])
                    if snippet:
                        result = outcome.done(
                            "browser_control",
                            action=action,
                            backend=dres.get("backend", "chrome_desktop"),
                            url=dres.get("url", ""),
                            title=dres.get("title", ""),
                            verified=True,
                            preview=outcome.untrusted("browser", snippet),
                        )
                    else:
                        result = outcome.done(
                            "browser_control",
                            action=action,
                            backend=dres.get("backend", "chrome_desktop"),
                            url=dres.get("url", ""),
                            title=dres.get("title", ""),
                            verified=True,
                        )
                else:
                    result = outcome.failed(
                        "browser_control",
                        str(dres.get("error") or f"Chrome {action} failed."),
                        backend="chrome_desktop",
                    )
                _log(player, result)
                return result
            except Exception as e:
                result = outcome.failed("browser_control", f"Chrome desktop {action} error: {e}")
                _log(player, result)
                return result

        if action == "search":
            base    = _SEARCH_ENGINES.get(params.get("engine", "google").lower(),
                                          _SEARCH_ENGINES["google"])
            nav_url = base + quote_plus(str(params.get("query", "") or "").strip())
        else:
            nav_url = params.get("url", "").strip()

        result = _open_native(nav_url, browser)
        if nav_url and not result.startswith(f"status={outcome.FAILED} "):
            _registry.note_native_url(_normalize_url(nav_url))
        _log(player, result)
        return result

    # ── Interactive actions (click/type/read/tabs/dom…) ──────────────────────
    from memory.config_manager import get_chrome_cdp_auto_attach
    auto_cdp_i = get_chrome_cdp_auto_attach()
    use_cdp_interactive = _registry.has(browser) or (
        browser in (None, "chrome")
        and (auto_cdp_i or action in ("dom_snapshot", "fill_form"))
        and discover_chrome_cdp().get("ok", False)
    )
    if not use_cdp_interactive and browser in (None, "chrome"):
        result = _desktop_chrome_interactive(action, params)
        _log(player, result)
        return result

    try:
        sess = _registry.get(browser)
    except Exception as e:
        result = outcome.failed("browser_control", f"Could not attach Chrome CDP session: {e}")
        _log(player, result)
        return result

    try:
        if action in ("list_tabs", "switch_tab", "dom_snapshot"):
            # Do not overwrite an existing tab cleanly when just listing/switching/inspecting DOM
            last = ""
        else:
            last = _registry.pop_native_url()
        if last:
            try:
                cur_u = sess.run(sess.get_url())
                if not cur_u or cur_u in ("about:blank", "chrome://newtab/") or last.split("?")[0] not in cur_u:
                    sess.run(sess.go_to(last))
            except Exception as e:
                print(f"[Browser] Could not resume last page ({last}): {e}")

        if action == "list_tabs":
            result = sess.run(sess.list_tabs())
        elif action == "switch_tab":
            target = params.get("target") if params.get("target") is not None else params.get("text", "")
            result = sess.run(sess.switch_tab(target))
        elif action == "dom_snapshot":
            result = sess.run(sess.dom_snapshot(int(params.get("amount", 60))))
        elif action == "click":
            result = sess.run(sess.click(params.get("selector"), params.get("text")))
        elif action == "type":
            result = sess.run(sess.type_text(
                params.get("selector"), params.get("text", ""), params.get("clear_first", True)))
        elif action == "scroll":
            result = sess.run(sess.scroll(params.get("direction", "down"), int(params.get("amount", 500))))
        elif action == "fill_form":
            result = sess.run(sess.fill_form(params.get("fields", {})))
        elif action == "smart_click":
            result = sess.run(sess.smart_click(params.get("description", "")))
        elif action == "smart_type":
            result = sess.run(sess.smart_type(
                params.get("description", ""),
                params.get("text", ""),
                bool(params.get("clear_first", True)),
            ))
        elif action == "get_text":
            result = sess.run(sess.get_text())
        elif action == "get_url":
            result = sess.run(sess.get_url())
        elif action == "press":
            result = sess.run(sess.press(params.get("key", "Enter")))
        elif action == "close_tab":
            target = params.get("target") if params.get("target") is not None else params.get("text", "")
            result = sess.run(sess.close_tab(target))
        elif action == "screenshot":
            result = sess.run(sess.screenshot(params.get("path")))
        elif action == "back":
            result = sess.run(sess.back())
        elif action == "forward":
            result = sess.run(sess.forward())
        elif action == "reload":
            result = sess.run(sess.reload())
        else:
            result = _unknown_action(action)

    except concurrent.futures.TimeoutError:
        result = f"Browser action '{action}' timed out (60s)."
    except Exception as e:
        _registry.close_one(browser or _registry._active_browser or "chrome")
        result = outcome.failed("browser_control", f"Browser error ({action}): {e}")

    _log(player, result)
    return result


def _desktop_chrome_interactive(action: str, params: dict) -> str:
    """Execute interactive browser commands against open Normal Chrome via UIA+OCR+Green Cursor."""
    from core import action_logger, screenact
    from core.app_adapters import _CHROME

    if action == "list_tabs":
        res = _CHROME.list_tabs()
        if res.get("ok"):
            return outcome.untrusted("browser", json.dumps(res.get("tabs", []), ensure_ascii=False, indent=2))
        return outcome.failed("browser_control", str(res.get("error") or "No open Chrome window found."))

    if action == "switch_tab":
        target = params.get("target") if params.get("target") is not None else params.get("text", "")
        res = _CHROME.switch_tab(target)
        return outcome.done("browser_control", **res) if res.get("ok") else outcome.failed("browser_control", str(res.get("error") or "Could not switch Chrome tab."))

    if action in ("get_text", "dom_snapshot"):
        lim = max(10, min(160, int(params.get("amount") or 70)))
        res = _CHROME.read_page_desktop(max_lines=lim)
        if not res.get("ok"):
            return outcome.failed("browser_control", str(res.get("error") or "Could not read Chrome page."))
        header = f"Title: {res.get('title', '')}\nSource: {res.get('source', '')}\n"
        body = "\n".join(str(x) for x in (res.get("lines") or []))
        return outcome.untrusted("browser", header + body)

    if action == "get_url":
        foc = _CHROME.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return outcome.failed("browser_control", str(foc.get("error") or "Chrome is not open."))
        return outcome.done("browser_control", backend="chrome_desktop", title=str(foc.get("title") or ""))

    if action in ("click", "smart_click"):
        target = str(params.get("description") or params.get("text") or params.get("selector") or "").strip()
        if not target:
            return outcome.failed("browser_control", "No target description provided for Chrome click.")
        res = _CHROME.smart_click_desktop(target)
        if res.get("ok"):
            return outcome.done(
                "browser_control",
                backend="chrome_desktop",
                label=res.get("label", target),
                point=str(res.get("point", "")),
                verified=bool(res.get("verified", True)),
            )
        return outcome.failed("browser_control", str(res.get("error") or f"Could not click {target!r} in Chrome."))

    if action in ("type", "smart_type"):
        target = str(params.get("description") or params.get("selector") or "").strip()
        text = str(params.get("text") or "")
        clear_first = bool(params.get("clear_first", True))
        submit = bool(params.get("submit", False))
        if target:
            res = _CHROME.smart_type_desktop(target, text, clear_first=clear_first, submit=submit)
        else:
            foc = _CHROME.focus_or_launch(launch_if_closed=False)
            if not foc.get("ok"):
                return outcome.failed("browser_control", str(foc.get("error") or "Chrome is not open."))
            r = screenact.type_text(text)
            if getattr(r, "ok", False) and submit:
                screenact.press("enter")
            res = {"ok": bool(getattr(r, "ok", False)), "error": getattr(r, "error", ""), "detail": getattr(r, "detail", "")}
        if res.get("ok"):
            return outcome.done("browser_control", backend="chrome_desktop", typed=len(text), target=target or "focused")
        return outcome.failed("browser_control", str(res.get("error") or "Chrome typing failed."))

    if action == "scroll":
        res = _CHROME.scroll_desktop(str(params.get("direction") or "down"), int(params.get("amount") or 500))
        return outcome.done("browser_control", backend="chrome_desktop", detail=res.get("detail", "")) if res.get("ok") else outcome.failed("browser_control", str(res.get("error") or "Scroll failed."))

    if action == "press":
        res = _CHROME.press_desktop(str(params.get("key") or "Enter"))
        return outcome.done("browser_control", backend="chrome_desktop", detail=res.get("detail", "")) if res.get("ok") else outcome.failed("browser_control", str(res.get("error") or "Key press failed."))

    if action in ("back", "forward", "reload"):
        res = _CHROME.nav_shortcut_desktop(action)
        return outcome.done("browser_control", backend="chrome_desktop", action=action, title=res.get("title", "")) if res.get("ok") else outcome.failed("browser_control", str(res.get("error") or f"{action} failed."))

    if action == "close_tab":
        target = params.get("target") if params.get("target") is not None else params.get("text", "")
        res = _CHROME.close_tab_desktop(target=target)
        return outcome.done("browser_control", backend="chrome_desktop", closed_tab=res.get("closed_tab", ""), title=res.get("title", ""), verified=bool(res.get("verified", True))) if res.get("ok") else outcome.failed("browser_control", str(res.get("error") or "close_tab failed."))

    if action == "screenshot":
        from actions import computer_control
        return computer_control.computer_control({"action": "screenshot", "path": params.get("path")})

    if action == "fill_form":
        fields = params.get("fields") or {}
        if not isinstance(fields, dict) or not fields:
            return outcome.failed("browser_control", "No form fields provided.")
        filled = 0
        for desc, val in fields.items():
            r = _CHROME.smart_type_desktop(str(desc), str(val), clear_first=True, submit=False)
            if not r.get("ok"):
                return outcome.failed("browser_control", str(r.get("error") or f"Failed typing into {desc!r}"))
            filled += 1
        return outcome.done("browser_control", backend="chrome_desktop", filled=filled)

    try:
        action_logger.log_action("browser_unknown", origin="chrome_desktop", target=action, ok=False)
    except Exception:
        pass
    return _unknown_action(action)


def _log(player, text: str):
    # ONE line, once. This printed the same string twice whenever a player was
    # attached - which is always, in the real app - and the second copy read in
    # the terminal like a second navigation. "Opened in operagx: <url>" twice in
    # a row looks exactly like the browser being opened twice, and time was
    # spent looking for a double-open that had never happened.
    print(f"[Browser] {str(text)[:80]}")


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "browser_control",
    "description": (
        "Controls the web browser and everything INSIDE a web page: open an "
        "address, search, click, type, scroll, read the page, manage tabs, go "
        "back and forward. Anything happening on a website is this tool - it "
        "reads the page itself, which nothing else in the assistant can do. "
        "THIS TOOL OPENS THE BROWSER ITSELF. Never call open_app for the "
        "browser first - doing both launches it twice, the second copy on a "
        "different profile with none of the user's sign-ins. 'Open Chrome and "
        "go to YouTube' is ONE call to this tool. "
        "NEVER INVENT AN ADDRESS. Only pass a url you actually know. Anything "
        "belonging to the user personally - their own channel, profile, "
        "account page, inbox or playlist - has an address you do NOT know, and "
        "guessing a path produces an error page that looks like a working one. "
        "When the exact address is not known: open the site's own address "
        "(youtube.com, instagram.com) and get to the rest with smart_click on "
        "what the page shows, or use action='search', or ask the user. A "
        "guessed path is never acceptable. "
        "TO CLICK OR TYPE ON A PAGE, PREFER action='smart_click' or "
        "action='smart_type' with a 'description' of what the thing SAYS on "
        "screen - the visible label, in the page's own language. They search "
        "the page by role, label, placeholder and text and find it. Plain "
        "'click' with a 'selector' needs a CSS selector that is exactly right "
        "for that site's markup, which is not something to guess at; use it "
        "only when the selector is known. "
        "For a job on a page that takes several steps - open a site, then find "
        "and click something on it - call 'skydive_control' instead: it plans the "
        "steps, checks the live screen after every one, and recovers cleanly. "
        "Read the status it returns. 'done' means it was confirmed - for an "
        "open, the url reported back is the page's OWN address, so if it "
        "differs from what was asked for the site redirected and the user "
        "should be told. 'unverified' means the address was handed to a browser "
        "that does not report back: whether the page loaded, redirected or does "
        "not exist is unknown, so say it was opened but NOT confirmed and never "
        "that the page is up. 'failed' means nothing happened."
    ),
    "brief": (
        "Controls the web browser: open a URL, navigate, click, read the page."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "cdp_status | enable_remote_debugging | disable_remote_debugging | go_to | search | click | type | scroll | fill_form | smart_click | smart_type | get_text | get_url | dom_snapshot | list_tabs | switch_tab | press | new_tab | close_tab | screenshot | back | forward | reload | switch | list_browsers | close | close_all"
            },
            "browser": {
                "type": "STRING",
                "description": "Target browser: chrome | edge | firefox | opera | operagx | brave | vivaldi | safari. Omit to use the currently active browser."
            },
            "url": {
                "type": "STRING",
                "description": "URL for go_to / new_tab action"
            },
            "target": {
                "type": "STRING",
                "description": "Tab index (from list_tabs), title/URL match, or 'current'/'others'/'all'/'left'/'right'/'last' for switch_tab/close_tab, or browser for switch"
            },
            "fields": {
                "type": "OBJECT",
                "description": "Field label/selector to text mapping for fill_form"
            },
            "query": {
                "type": "STRING",
                "description": "Search query for search action"
            },
            "engine": {
                "type": "STRING",
                "description": "Search engine: google | bing | duckduckgo | yandex (default: google)"
            },
            "selector": {
                "type": "STRING",
                "description": "CSS selector for click/type"
            },
            "text": {
                "type": "STRING",
                "description": "Text to click or type"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for smart_click/smart_type"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down for scroll"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount in pixels (default: 500)"
            },
            "key": {
                "type": "STRING",
                "description": "Key name for press action (e.g. Enter, Escape, F5)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": browser_control,
}
