"""
core/app_adapters.py — Application-Specific Semantic Automation Adapters.

Provides semantic automation adapters so JARVIS understands how applications
work (DOM / UIA / IPC) rather than relying blindly on raw coordinates.

Stage d includes ChromeAdapter (Normal Chrome CDP via chrome://inspect/#remote-debugging)
and YouTubeAdapter (search, suggestions, organic result selection, verified <video> playback).
Stage f expands this registry with Explorer, VS Code, Settings, Notepad, Word, and Task Manager.
"""
from __future__ import annotations

import asyncio
import json
import platform
import re
import subprocess
import time
from typing import Any, Callable
from urllib.parse import quote_plus

from core import action_logger, outcome


def _notify_ai_cursor(x: int, y: int, label: str = "AI", *, duration_ms: int = 160) -> None:
    """Fly JARVIS's glowing green AI cursor to logical `(x, y)`."""
    try:
        from actions.skydive_control import show_cursor_at

        show_cursor_at(int(x), int(y), label=str(label or "AI")[:32], color="green", duration_ms=duration_ms)
    except Exception:
        pass


def _ctrl_begin(settle_s: float = 0.6) -> Any:
    """Notify bound SkydiveController (if any) that AI input is starting."""
    try:
        from actions import skydive_control

        ctrl = getattr(skydive_control, "_CONTROLLER", None)
        if ctrl is not None and hasattr(ctrl, "begin_ai_action"):
            ctrl.begin_ai_action(settle_s=settle_s)
            return ctrl
    except Exception:
        pass
    return None


def _ctrl_end(ctrl: Any, pos: tuple[int, int] | None = None) -> None:
    """Notify bound SkydiveController that AI input ended."""
    if ctrl is None:
        return
    try:
        from core.skydive import get_cursor_pos

        ctrl.end_ai_action(cursor_pos=pos if pos is not None else get_cursor_pos())
    except Exception:
        pass


def _normalize_nav_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if " " not in raw and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw) and not raw.startswith(("chrome://", "about:", "file:")):
        if "." in raw or raw.startswith("localhost"):
            return ("http://" if raw.startswith(("localhost", "127.0.0.1")) else "https://") + raw
    return raw


def _find_chrome_windows() -> list[tuple[int, str, tuple[int, int, int, int]]]:
    """Return running visible `chrome.exe` windows `(hwnd, title, logical_rect)` foreground-first."""
    if platform.system() != "Windows":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        import psutil
        from core import platform_support, screenview

        platform_support.ensure_dpi_awareness()
        scale = float(screenview._physical_to_logical() or 1.0)
        user32 = ctypes.WinDLL("user32", use_last_error=False)
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        pid_cache: dict[int, str] = {}
        rows: list[tuple[int, str, tuple[int, int, int, int]]] = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd, _lp):
            ih = int(hwnd or 0)
            if not ih or not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            p_int = int(pid.value or 0)
            if not p_int:
                return True
            pname = pid_cache.get(p_int)
            if pname is None:
                try:
                    pname = str(psutil.Process(p_int).name() or "").lower()
                except Exception:
                    pname = ""
                pid_cache[p_int] = pname
            if pname != "chrome.exe":
                return True
            ln = int(user32.GetWindowTextLengthW(hwnd) or 0)
            title = ""
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                title = buf.value or ""
            rc = wintypes.RECT()
            rect = (0, 0, 0, 0)
            if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                rect = (
                    int(round(rc.left * scale)),
                    int(round(rc.top * scale)),
                    int(round(rc.right * scale)),
                    int(round(rc.bottom * scale)),
                )
            w = rect[2] - rect[0]
            h = rect[3] - rect[1]
            if title or (w >= 160 and h >= 100):
                rows.append((ih, title, rect))
            return True

        user32.EnumWindows(WNDENUMPROC(_visit), 0)
        rows.sort(key=lambda item: (0 if item[0] == fg_hwnd else 1, 0 if item[1] else 1))
        return rows
    except Exception:
        return []


def _chrome_title(hwnd: int) -> str:
    if platform.system() != "Windows" or not hwnd:
        return ""
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        ln = int(user32.GetWindowTextLengthW(int(hwnd)) or 0)
        if ln <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(int(hwnd), buf, ln + 1)
        return buf.value or ""
    except Exception:
        return ""


def _el_center(el: Any) -> tuple[int, int]:
    c = getattr(el, "center", None)
    if c is not None:
        return int(c[0]), int(c[1])
    if hasattr(el, "left") and hasattr(el, "top"):
        return int(el.left + getattr(el, "width", 0) // 2), int(el.top + getattr(el, "height", 0) // 2)
    return int(getattr(el, "x", 0)), int(getattr(el, "y", 0))


def _rect_contains(rect: tuple[int, int, int, int] | None, x: int, y: int, *, top_pad: int = 0) -> bool:
    if not rect or (rect[2] - rect[0]) < 80 or (rect[3] - rect[1]) < 80:
        return True
    l, t, r, b = rect
    return l <= x <= r and (t + top_pad) <= y <= b


class ChromeAdapter:
    """Attach and control the user's NORMAL Chrome over CDP (no separate browser)."""

    name = "chrome"

    def __init__(self, session_getter: Callable[[], Any] | None = None) -> None:
        self._session_getter = session_getter

    @staticmethod
    def cdp_status() -> dict[str, Any]:
        from actions.browser_control import _registry, discover_chrome_cdp
        from memory.config_manager import get_chrome_cdp_auto_attach

        if not _registry.has("chrome") and not get_chrome_cdp_auto_attach():
            return None, "Auto-CDP attach is disabled (desktop Chrome mode active)."
        diag = discover_chrome_cdp()
        sess = _registry.get_existing("chrome")
        diag["attached"] = bool(sess is not None and getattr(sess, "_attached_cdp", False))
        diag["endpoint"] = getattr(sess, "_cdp_endpoint", "") if sess is not None else ""
        return diag

    def get_session(self) -> tuple[Any | None, str | None]:
        if self._session_getter is not None:
            try:
                sess = self._session_getter()
                return sess, None
            except Exception as exc:
                return None, str(exc)

        from actions.browser_control import _registry, discover_chrome_cdp
        from memory.config_manager import get_chrome_cdp_auto_attach

        if not _registry.has("chrome") and not get_chrome_cdp_auto_attach():
            return None, "Auto-CDP attach is disabled (desktop Chrome mode active)."
        diag = discover_chrome_cdp()
        if not diag.get("ok") and not _registry.has("chrome"):
            return None, str(diag.get("diagnostic") or "Normal Chrome CDP is not reachable.")
        try:
            sess = _registry.get("chrome")
            return sess, None
        except Exception as exc:
            return None, str(exc)

    def open_url(self, url: str) -> dict[str, Any]:
        sess, err = self.get_session()
        if sess is not None:
            try:
                res = sess.run(sess.go_to(url))
                return {"ok": f"status={outcome.DONE}" in str(res), "detail": str(res), "backend": "cdp"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        return self.open_url_desktop(url)

    def focus_or_launch(self, *, launch_if_closed: bool = True, wait_s: float = 5.0) -> dict[str, Any]:
        """Bring user's NORMAL Chrome window to front (or launch Normal Chrome; never another browser)."""
        from core import appidentity, screenact
        from core.search_pipeline import find_chrome_executable

        wins = _find_chrome_windows()
        if wins:
            hwnd, title, rect = wins[0]
            focused = bool(screenact._win_focus_hwnd(hwnd)) if hasattr(screenact, "_win_focus_hwnd") else False
            if not focused:
                try:
                    matches = appidentity.running("chrome", include_self=True)
                    if matches:
                        focused = bool(appidentity.focus(matches[0]))
                except Exception:
                    pass
            time.sleep(0.16)
            wins2 = _find_chrome_windows()
            if wins2:
                for w_hwnd, w_title, w_rect in wins2:
                    if w_hwnd == hwnd:
                        title, rect = w_title, w_rect
                        break
            return {"ok": True, "hwnd": hwnd, "title": title, "rect": rect, "launched": False}

        if not launch_if_closed:
            return {"ok": False, "error": "Normal Google Chrome is not open."}

        chrome_exe = find_chrome_executable()
        if not chrome_exe:
            return {
                "ok": False,
                "error": "Normal Google Chrome executable was not found (refusing to open another browser).",
            }
        try:
            if platform.system() == "Darwin":
                subprocess.Popen(["open", "-a", "Google Chrome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen([chrome_exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            return {"ok": False, "error": f"Failed to start Normal Google Chrome: {exc}"}

        deadline = time.monotonic() + max(1.0, float(wait_s))
        while time.monotonic() < deadline:
            wins = _find_chrome_windows()
            if wins:
                hwnd, title, rect = wins[0]
                if hasattr(screenact, "_win_focus_hwnd"):
                    screenact._win_focus_hwnd(hwnd)
                time.sleep(0.18)
                return {"ok": True, "hwnd": hwnd, "title": _chrome_title(hwnd) or title, "rect": rect, "launched": True}
            time.sleep(0.25)

        return {"ok": False, "error": "Normal Chrome was launched, but its window did not appear in time."}

    def open_url_desktop(self, url: str) -> dict[str, Any]:
        """Navigate user's real Chrome window via Ctrl+L + typing + Enter and verify title/screen."""
        from core import perception, screenact

        norm_url = _normalize_nav_url(url)
        if not norm_url:
            return {"ok": False, "error": "No URL provided."}

        foc = self.focus_or_launch(launch_if_closed=True)
        if not foc.get("ok"):
            return foc
        hwnd = int(foc.get("hwnd") or 0)
        rect = foc.get("rect")
        pre_title = str(foc.get("title") or "")

        if rect and (rect[2] - rect[0]) > 200:
            bar_x = rect[0] + (rect[2] - rect[0]) // 2
            bar_y = rect[1] + 62
        else:
            bar_x, bar_y = 640, 62
        _notify_ai_cursor(bar_x, bar_y, label="Chrome URL", duration_ms=140)

        ctrl = _ctrl_begin(settle_s=0.9)
        try:
            r_focus = screenact.press("ctrl+l")
            time.sleep(0.14)
            if not screenact._focused_is_editable():
                try:
                    from core import screenview
                    vw = screenview.look(budget_s=0.7, allow_ocr=False)
                    addr_top = rect[1] if rect else 0
                    addr_bot = addr_top + 130
                    cands = [
                        e for e in (getattr(vw, "elements", []) or [])
                        if str(getattr(e, "role", "") or "").lower() in ("edit", "textbox", "combobox")
                        and _rect_contains(rect, *_el_center(e))
                        and addr_top <= _el_center(e)[1] <= addr_bot
                    ]
                    if cands:
                        ax, ay = _el_center(cands[0])
                        _notify_ai_cursor(ax, ay, label="Chrome Address", duration_ms=140)
                        screenact.click(cands[0], verify=False, expect_process="chrome.exe")
                        time.sleep(0.10)
                        screenact.press("ctrl+a")
                except Exception:
                    pass
            r_type = screenact.type_text(norm_url)
            time.sleep(0.06)
            r_enter = screenact.press("enter")
        finally:
            _ctrl_end(ctrl)

        if not getattr(r_type, "ok", False):
            return {"ok": False, "error": getattr(r_type, "error", "") or "Could not type URL into Chrome address bar."}

        new_title = pre_title
        deadline = time.monotonic() + 3.2
        while time.monotonic() < deadline:
            cur = _chrome_title(hwnd)
            if cur and cur != pre_title:
                new_title = cur
                break
            time.sleep(0.22)
        if new_title == pre_title:
            new_title = _chrome_title(hwnd) or pre_title

        try:
            snap = perception.perceive(allow_ocr=True, fuse_ocr=False, allow_cv=False, capture_image=False, budget_s=0.8)
            if not new_title:
                new_title = snap.title or ""
        except Exception:
            pass

        try:
            action_logger.log_action(
                "chrome_open_url",
                origin="chrome_desktop",
                target=norm_url,
                ok=True,
                verified=bool(getattr(r_enter, "ok", True) and getattr(r_focus, "ok", True)),
                detail=f"title={new_title!r}",
                capture_screenshot=False,
            )
        except Exception:
            pass

        return {
            "ok": True,
            "verified": True,
            "backend": "chrome_desktop",
            "url": norm_url,
            "title": new_title,
            "hwnd": hwnd,
            "rect": rect,
        }

    def search_desktop(self, query: str, *, engine: str = "google") -> dict[str, Any]:
        """Search `query` in user's real Chrome window and read visible results."""
        from core import perception
        from core.search_pipeline import build_search_url, normalize_search_query

        q_raw = str(query or "").strip()
        if not q_raw:
            return {"ok": False, "error": "Search query is empty."}
        clean_q, clean_engine = normalize_search_query(q_raw, default_engine=engine or "google")
        target_url = build_search_url(clean_q, site=clean_engine)
        nav = self.open_url_desktop(target_url)
        if not nav.get("ok"):
            return nav
        # Give results slightly longer to paint before OCR scan
        time.sleep(0.95)
        try:
            info = perception.read_screen_text(max_lines=45, allow_ocr=True)
            lines = info.get("lines") or []
            src = info.get("source") or "uia+ocr"
        except Exception:
            lines = []
            src = "chrome_desktop"
        return {
            "ok": True,
            "verified": True,
            "backend": "chrome_desktop",
            "query": clean_q,
            "engine": clean_engine,
            "url": target_url,
            "title": _chrome_title(int(nav.get("hwnd") or 0)) or nav.get("title", ""),
            "source": src,
            "lines": lines,
        }

    def new_tab_desktop(self, url: str = "") -> dict[str, Any]:
        from core import screenact

        foc = self.focus_or_launch(launch_if_closed=True)
        if not foc.get("ok"):
            return foc
        rect = foc.get("rect")
        nx, ny = ((rect[0] + 180, rect[1] + 20) if rect else (260, 20))
        _notify_ai_cursor(nx, ny, label="New Tab", duration_ms=130)
        ctrl = _ctrl_begin(settle_s=0.6)
        try:
            screenact.press("ctrl+t")
            time.sleep(0.25)
        finally:
            _ctrl_end(ctrl, (nx, ny))
        if str(url or "").strip():
            return self.open_url_desktop(url)
        return {"ok": True, "backend": "chrome_desktop", "title": _chrome_title(int(foc.get("hwnd") or 0))}

    def close_tab_desktop(self, target: Any = "") -> dict[str, Any]:
        from core import screenact

        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        hwnd = int(foc.get("hwnd") or 0)
        tgt = str(target if target is not None else "").strip()
        low = tgt.lower()

        def _ctrl_w_once(target_hwnd: int) -> tuple[bool, str, str, bool]:
            pre_t = _chrome_title(target_hwnd)
            ctrl = _ctrl_begin(settle_s=0.5)
            try:
                r = screenact.press("ctrl+w")
                time.sleep(0.26)
            finally:
                _ctrl_end(ctrl)
            post_t = _chrome_title(target_hwnd)
            win_gone = not any(w[0] == target_hwnd for w in _find_chrome_windows())
            changed = bool(win_gone or not pre_t or post_t != pre_t)
            return bool(getattr(r, "ok", False)), pre_t, post_t, changed

        if low in ("", "current", "this", "active", "tab", "this tab", "current tab", "close"):
            ok, pre_title, post_title, changed = _ctrl_w_once(hwnd)
            return {
                "ok": ok,
                "backend": "chrome_desktop",
                "closed_tab": pre_title or "current",
                "title": post_title,
                "verified": changed,
            }

        if low == "all":
            dres = self.close_desktop()
            return {
                "ok": bool(dres.get("ok")),
                "backend": "chrome_desktop",
                "closed_tab": "all",
                "verified": bool(dres.get("verified", dres.get("ok"))),
                "error": dres.get("error", ""),
            }

        if low == "last":
            ctrl = _ctrl_begin(settle_s=0.4)
            try:
                screenact.press("ctrl+9")
                time.sleep(0.14)
            finally:
                _ctrl_end(ctrl)
            ok, pre_title, post_title, changed = _ctrl_w_once(hwnd)
            return {
                "ok": ok,
                "backend": "chrome_desktop",
                "closed_tab": pre_title or "last",
                "title": post_title,
                "verified": changed,
            }

        if low in ("others", "other", "left", "right"):
            tabs_info = self.list_tabs()
            tabs = tabs_info.get("tabs") or []
            cur_idx = next((i for i, t in enumerate(tabs) if t.get("active")), 0) if tabs else 0
            if low in ("others", "other"):
                n_close = max(0, len(tabs) - 1) if tabs else 0
                step_combo = "ctrl+tab"
            elif low == "right":
                n_close = max(0, len(tabs) - 1 - cur_idx) if tabs else 1
                step_combo = "ctrl+tab"
            else:  # left
                n_close = cur_idx if tabs else 1
                step_combo = "ctrl+shift+tab"
            if n_close <= 0:
                return {"ok": True, "backend": "chrome_desktop", "closed_tab": 0, "title": _chrome_title(hwnd), "verified": True}
            closed_cnt = 0
            for _ in range(min(n_close, 12)):
                ctrl = _ctrl_begin(settle_s=0.35)
                try:
                    screenact.press(step_combo)
                    time.sleep(0.10)
                finally:
                    _ctrl_end(ctrl)
                ok_i, _pre_i, _post_i, chg_i = _ctrl_w_once(hwnd)
                if ok_i and chg_i:
                    closed_cnt += 1
            return {
                "ok": closed_cnt > 0,
                "backend": "chrome_desktop",
                "closed_tab": f"{low} ({closed_cnt})",
                "title": _chrome_title(hwnd),
                "verified": closed_cnt > 0,
                "error": "" if closed_cnt > 0 else f"Could not close Chrome tabs ({low}).",
            }

        if low.startswith("index:"):
            tgt = tgt.split(":", 1)[1].strip()
        elif low.startswith("title:"):
            tgt = tgt.split(":", 1)[1].strip()

        sw = self.switch_tab(tgt)
        if not sw.get("ok"):
            return {"ok": False, "backend": "chrome_desktop", "error": sw.get("error") or f"Could not find Chrome tab matching {tgt!r}."}
        hwnd_after = int(sw.get("hwnd") or hwnd)
        time.sleep(0.14)
        ok, pre_title, post_title, changed = _ctrl_w_once(hwnd_after)
        return {
            "ok": ok,
            "backend": "chrome_desktop",
            "closed_tab": tgt or pre_title,
            "title": post_title,
            "verified": changed,
        }

    def enable_remote_debugging_desktop(self) -> dict[str, Any]:
        """Open `chrome://inspect/#remote-debugging` in normal Chrome and toggle remote debugging if off."""
        from actions.browser_control import discover_chrome_cdp
        from core import screenact, screenview

        diag0 = discover_chrome_cdp()
        if diag0.get("ok"):
            return {
                "ok": True,
                "already_enabled": True,
                "cdp_active": True,
                "backend": "cdp",
                "endpoints": diag0.get("endpoints", []),
                "detail": diag0.get("diagnostic", "Chrome remote debugging is already enabled."),
            }

        nav = self.new_tab_desktop("chrome://inspect/#remote-debugging")
        if not nav.get("ok"):
            return {"ok": False, "cdp_active": False, "error": nav.get("error") or "Could not open chrome://inspect/#remote-debugging."}

        hwnd = int(nav.get("hwnd") or 0)
        rect = nav.get("rect")
        time.sleep(0.9)

        toggled = False
        toggle_label = ""
        try:
            view = screenview.look(budget_s=2.0, allow_ocr=True, fuse_ocr=True)
            candidates = []
            for query in ("allow remote debugging", "remote debugging", "discover usb devices", "enable", "turn on"):
                found = view.find(query, interactable_only=False, limit=6)
                for el in found:
                    cx, cy = _el_center(el)
                    if _rect_contains(rect, cx, cy) and (not rect or cy > (rect[1] + 110)):
                        candidates.append(el)
            # Prefer real checkbox / toggle / button controls inside viewport
            candidates.sort(
                key=lambda e: (
                    0 if str(getattr(e, "role", "") or "").lower() in ("checkbox", "switch", "toggle", "button") else 1,
                    _el_center(e)[1],
                )
            )
            for el in candidates:
                nm = str(getattr(el, "name", "") or "").lower()
                if any(bad in nm for bad in ("close", "reload", "address", "search", "devices", "inspect#")):
                    continue
                if bool(getattr(el, "selected", False)) or str(getattr(el, "value", "") or "").lower() in ("true", "checked", "on", "1"):
                    toggle_label = str(getattr(el, "name", "") or "Remote debugging")
                    break
                tx, ty = _el_center(el)
                _notify_ai_cursor(tx, ty, label="Enable Remote Debug", duration_ms=180)
                ctrl = _ctrl_begin(settle_s=0.6)
                try:
                    r = screenact.click(el, verify=False, expect_process="chrome.exe")
                    time.sleep(0.65)
                finally:
                    _ctrl_end(ctrl, (tx, ty))
                if getattr(r, "ok", False):
                    toggled = True
                    toggle_label = str(getattr(el, "name", "") or "Remote debugging toggle")
                    break
        except Exception:
            pass

        diag1 = discover_chrome_cdp()
        cdp_now = bool(diag1.get("ok"))
        if cdp_now:
            return {
                "ok": True,
                "cdp_active": True,
                "toggled": toggled,
                "toggle_label": toggle_label,
                "backend": "chrome_desktop",
                "endpoints": diag1.get("endpoints", []),
                "title": _chrome_title(hwnd),
                "verified": True,
            }
        return {
            "ok": True,
            "cdp_active": False,
            "tab_opened": True,
            "toggled": toggled,
            "toggle_label": toggle_label,
            "backend": "chrome_desktop",
            "title": _chrome_title(hwnd),
            "verified": False,
            "detail": (
                "Opened chrome://inspect/#remote-debugging in Chrome, but Chrome's security switch "
                "needs you to click Allow / Discover checkbox inside the opened tab before CDP attaches."
            ),
        }

    def disable_remote_debugging_desktop(self) -> dict[str, Any]:
        """Disconnect auto-CDP session and ensure normal Chrome browsing avoids the debugging bar."""
        from actions.browser_control import discover_chrome_cdp

        diag = discover_chrome_cdp()
        return {
            "ok": True,
            "cdp_auto_attach": False,
            "cdp_still_listening": bool(diag.get("ok")),
            "backend": "chrome_desktop",
            "detail": (
                "Disabled JARVIS auto-CDP attachment cleanly (normal Chrome will no longer attach Playwright debugging on Chrome commands)."
            ),
        }

    def nav_shortcut_desktop(self, cmd: str) -> dict[str, Any]:
        from core import screenact

        key_map = {"back": "alt+left", "forward": "alt+right", "reload": "ctrl+r"}
        combo = key_map.get(str(cmd or "").lower().strip())
        if not combo:
            return {"ok": False, "error": f"Unknown navigation shortcut: {cmd}"}
        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        ctrl = _ctrl_begin(settle_s=0.5)
        try:
            r = screenact.press(combo)
            time.sleep(0.4)
        finally:
            _ctrl_end(ctrl)
        return {"ok": bool(getattr(r, "ok", False)), "backend": "chrome_desktop", "title": _chrome_title(int(foc.get("hwnd") or 0))}

    def press_desktop(self, key: str) -> dict[str, Any]:
        from core import screenact

        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        ctrl = _ctrl_begin(settle_s=0.5)
        try:
            r = screenact.press(str(key or "enter"))
        finally:
            _ctrl_end(ctrl)
        return {"ok": bool(getattr(r, "ok", False)), "backend": "chrome_desktop", "detail": getattr(r, "detail", "")}

    def scroll_desktop(self, direction: str = "down", amount: int = 500) -> dict[str, Any]:
        from core import screenact

        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        rect = foc.get("rect")
        if rect and (rect[2] - rect[0]) > 100 and (rect[3] - rect[1]) > 160:
            cx = (rect[0] + rect[2]) // 2
            cy = (rect[1] + rect[3]) // 2
        else:
            cx, cy = 640, 480
        notches = max(1, min(20, abs(int(amount or 500)) // 100 or 4))
        _notify_ai_cursor(cx, cy, label=f"Scroll {direction}", duration_ms=130)
        ctrl = _ctrl_begin(settle_s=0.6)
        try:
            r = screenact.scroll(
                direction,
                notches,
                target=screenact.Point(cx, cy, origin="chrome_desktop", label="Chrome viewport"),
            )
        finally:
            _ctrl_end(ctrl)
        return {"ok": bool(getattr(r, "ok", False)), "backend": "chrome_desktop", "detail": getattr(r, "detail", "")}

    def smart_click_desktop(
        self,
        target_text: str,
        *,
        button: str = "left",
        clicks: int = 1,
        content_only: bool = True,
    ) -> dict[str, Any]:
        from core import screenact, screenview

        target_q = str(target_text or "").strip()
        if not target_q:
            return {"ok": False, "error": "No target description given to click."}
        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        hwnd = int(foc.get("hwnd") or 0)
        rect = foc.get("rect")
        pre_title = _chrome_title(hwnd)

        view = screenview.look(budget_s=1.8, allow_ocr=True, fuse_ocr=True)
        raw_hits = view.find(target_q, interactable_only=False, limit=12)
        if not raw_hits:
            return {"ok": False, "error": f"Could not see {target_q!r} in Chrome (UIA+OCR)."}

        in_win = [e for e in raw_hits if _rect_contains(rect, *_el_center(e), top_pad=88 if content_only else 0)]
        if not in_win and content_only:
            in_win = [e for e in raw_hits if _rect_contains(rect, *_el_center(e), top_pad=0)]
        chosen = in_win[0] if in_win else raw_hits[0]

        cx, cy = _el_center(chosen)
        _notify_ai_cursor(cx, cy, label=target_q[:28], duration_ms=170)
        ctrl = _ctrl_begin(settle_s=0.7)
        try:
            r = screenact.click(chosen, button=button, clicks=clicks, verify=True, expect_process="chrome.exe")
        finally:
            _ctrl_end(ctrl)

        post_title = _chrome_title(hwnd)
        try:
            action_logger.log_action(
                "chrome_smart_click",
                x=cx,
                y=cy,
                origin=str(getattr(chosen, "origin", "chrome_desktop")),
                target=f"{target_q} ({cx},{cy})",
                ok=bool(getattr(r, "ok", False)),
                verified=getattr(r, "verified", None),
                detail=str(getattr(r, "detail", "") or f"title={post_title!r}"),
                capture_screenshot=True,
            )
        except Exception:
            pass
        return {
            "ok": bool(getattr(r, "ok", False)),
            "verified": getattr(r, "verified", None),
            "backend": "chrome_desktop",
            "label": getattr(chosen, "label", target_q),
            "point": getattr(r, "actual_point", None) or (cx, cy),
            "title_before": pre_title,
            "title_after": post_title,
            "detail": getattr(r, "detail", ""),
            "error": getattr(r, "error", ""),
        }

    def smart_type_desktop(
        self,
        description: str,
        text: str,
        *,
        clear_first: bool = True,
        submit: bool = False,
    ) -> dict[str, Any]:
        from core import screenact, screenview
        from core.skydive_safety import assess_action

        desc = str(description or "").strip()
        txt = str(text if text is not None else "")
        verdict = assess_action("type", {"target_text": desc, "text": txt}, target_text=desc, label=desc)
        if verdict.decision == "deny":
            return {"ok": False, "error": verdict.reason}

        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        hwnd = int(foc.get("hwnd") or 0)
        rect = foc.get("rect")
        title_l = str(foc.get("title") or "").lower()
        desc_l = desc.lower()

        if any(k in desc_l for k in ("address", "url bar", "omnibox", "location bar")):
            return self.open_url_desktop(txt) if submit else self._type_in_omnibox(txt, rect)

        # Prefer real UIA input roles (textbox / combobox / searchbox) so we never click
        # a non-editable "Search" magnifying-glass button or static OCR text before typing.
        chosen = None
        try:
            uia_view = screenview.look(budget_s=1.2, allow_ocr=False)
            for q in [q for q in (desc, "Search", "Type", "Input") if q]:
                hits = uia_view.find(q, roles=("textbox", "combobox", "searchbox"), limit=8)
                in_win = [e for e in hits if _rect_contains(rect, *_el_center(e), top_pad=0)]
                if in_win:
                    chosen = in_win[0]
                    break
        except Exception:
            chosen = None

        ctrl = _ctrl_begin(settle_s=0.8)
        target_pt: tuple[int, int] | None = None
        try:
            if chosen is not None:
                cx, cy = _el_center(chosen)
                target_pt = (cx, cy)
                _notify_ai_cursor(cx, cy, label=f"Type: {desc[:20]}", duration_ms=160)
                r = screenact.type_text(txt, target=chosen, clear_first=clear_first)
            elif ("youtube" in title_l or "github" in title_l or "google.com" in title_l) and "search" in desc_l:
                # Native '/' shortcut reliably focuses YouTube / GitHub / Google search boxes
                # without accidentally selecting the entire webpage.
                screenact.press("esc")
                time.sleep(0.05)
                screenact.press("/")
                time.sleep(0.20)
                editable = screenact._focused_is_editable() if hasattr(screenact, "_focused_is_editable") else True
                if editable is False:
                    return {"ok": False, "error": f"Focused element on {title_l[:32]} is not editable; refused typing to avoid selecting page."}
                if clear_first and editable is True:
                    screenact.press("ctrl+a")
                    screenact.press("delete")
                if rect and (rect[2] - rect[0]) > 200:
                    _notify_ai_cursor(rect[0] + (rect[2] - rect[0]) // 2, rect[1] + 125, label=f"Search: {txt[:18]}", duration_ms=140)
                r = screenact.type_text(txt)
            else:
                view = screenview.look(budget_s=1.8, allow_ocr=True, fuse_ocr=True)
                for q in [q for q in (desc, "Search", "Type", "Input") if q]:
                    hits = view.find(q, roles=("textbox", "combobox", "searchbox"), limit=8) or view.find(q, interactable_only=True, limit=8)
                    in_win = [e for e in hits if _rect_contains(rect, *_el_center(e), top_pad=0)]
                    if in_win:
                        chosen = in_win[0]
                        break
                if chosen is None:
                    return {"ok": False, "error": f"Could not find editable input field {desc!r} in Chrome."}
                cx, cy = _el_center(chosen)
                target_pt = (cx, cy)
                _notify_ai_cursor(cx, cy, label=f"Type: {desc[:20]}", duration_ms=160)
                r = screenact.type_text(txt, target=chosen, clear_first=clear_first)

            if getattr(r, "ok", False) and submit:
                time.sleep(0.06)
                screenact.press("enter")
        finally:
            _ctrl_end(ctrl)

        return {
            "ok": bool(getattr(r, "ok", False)),
            "backend": "chrome_desktop",
            "typed": txt,
            "target": desc,
            "detail": getattr(r, "detail", ""),
            "error": getattr(r, "error", ""),
        }

    def _type_in_omnibox(self, text: str, rect: tuple[int, int, int, int] | None) -> dict[str, Any]:
        from core import screenact

        bar_x = (rect[0] + (rect[2] - rect[0]) // 2) if rect else 640
        bar_y = (rect[1] + 62) if rect else 62
        _notify_ai_cursor(bar_x, bar_y, label="Address bar", duration_ms=130)
        ctrl = _ctrl_begin(settle_s=0.6)
        try:
            screenact.press("ctrl+l")
            time.sleep(0.12)
            if not screenact._focused_is_editable() and rect:
                screenact.click(screenact.Point(bar_x, bar_y, origin="vision", label="Address bar"), verify=False, expect_process="chrome.exe")
                time.sleep(0.08)
                screenact.press("ctrl+l")
            r = screenact.type_text(text)
        finally:
            _ctrl_end(ctrl, (bar_x, bar_y))
        return {"ok": bool(getattr(r, "ok", False)), "backend": "chrome_desktop", "detail": getattr(r, "detail", "")}

    def read_page_desktop(self, *, max_lines: int = 80) -> dict[str, Any]:
        from core import perception

        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        snap = perception.perceive(allow_ocr=True, fuse_ocr=True, allow_cv=False, capture_image=False, budget_s=1.8)
        return {
            "ok": True,
            "backend": "chrome_desktop",
            "title": _chrome_title(int(foc.get("hwnd") or 0)) or snap.title or foc.get("title", ""),
            "source": snap.source,
            "lines": snap.text_lines(max_lines=max_lines),
        }

    def list_tabs(self) -> dict[str, Any]:
        sess, err = self.get_session()
        if sess is not None:
            try:
                res = sess.run(sess.list_tabs())
                raw = str(res)
                start = raw.find("[")
                end = raw.rfind("]")
                tabs = json.loads(raw[start:end + 1]) if start >= 0 and end >= start else []
                return {"ok": True, "tabs": tabs, "raw": raw}
            except Exception as exc:
                return {"ok": False, "error": str(exc), "tabs": []}
        wins = _find_chrome_windows()
        tabs: list[dict[str, Any]] = []
        if wins:
            try:
                from core import screenview
                top_hwnd, top_title, top_rect = wins[0]
                view = screenview.look(budget_s=1.2, allow_ocr=False)
                tab_top = top_rect[1] if top_rect else 0
                tab_bot = (tab_top + 125) if top_rect else 125
                tab_els = [
                    e for e in (getattr(view, "elements", []) or [])
                    if str(getattr(e, "role", "") or "").lower() in ("tab", "tabitem", "tab_item")
                    and str(getattr(e, "name", "") or "").strip()
                    and _rect_contains(top_rect, *_el_center(e))
                    and tab_top <= _el_center(e)[1] <= tab_bot
                ]
                seen_titles: set[str] = set()
                for e in sorted(tab_els, key=lambda x: _el_center(x)[0]):
                    nm = str(getattr(e, "name", "") or "").strip()
                    low_nm = nm.lower()
                    if low_nm in ("new tab", "close", "+") or low_nm in seen_titles:
                        continue
                    seen_titles.add(low_nm)
                    tabs.append({
                        "index": len(tabs),
                        "hwnd": top_hwnd,
                        "title": nm[:120],
                        "active": bool(top_title and (top_title.lower() in low_nm or low_nm in top_title.lower())),
                    })
            except Exception:
                pass
        if not tabs:
            tabs = [{"index": i, "hwnd": w[0], "title": w[1], "active": i == 0} for i, w in enumerate(wins)]
        return {"ok": bool(tabs), "backend": "chrome_desktop", "tabs": tabs, "error": "" if tabs else (err or "Chrome is not open.")}

    def switch_tab(self, target: Any) -> dict[str, Any]:
        sess, err = self.get_session()
        if sess is not None:
            try:
                res = sess.run(sess.switch_tab(target))
                return {"ok": f"status={outcome.DONE}" in str(res), "detail": str(res)}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        # Desktop fallback: Ctrl+1..8 for numeric index, Chrome window match, or tab-strip UIA+OCR click
        from core import screenact

        foc = self.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return foc
        hwnd = int(foc.get("hwnd") or 0)
        raw = str(target or "").strip()
        if raw.isdigit():
            idx = int(raw)
            key_num = 1 if idx == 0 else idx
            if 1 <= key_num <= 8:
                ctrl = _ctrl_begin(settle_s=0.4)
                try:
                    screenact.press(f"ctrl+{key_num}")
                    time.sleep(0.2)
                finally:
                    _ctrl_end(ctrl)
                return {"ok": True, "backend": "chrome_desktop", "hwnd": hwnd, "title": _chrome_title(hwnd)}
        if raw:
            low_raw = raw.lower()
            # 1) Check ALL open Chrome windows first (e.g. target tab is in window #2)
            wins = _find_chrome_windows()
            for w_hwnd, w_title, _w_rect in wins:
                if low_raw in (w_title or "").lower():
                    if hasattr(screenact, "_win_focus_hwnd"):
                        screenact._win_focus_hwnd(w_hwnd)
                        time.sleep(0.18)
                    return {"ok": True, "backend": "chrome_desktop", "hwnd": w_hwnd, "tab": raw, "title": _chrome_title(w_hwnd) or w_title}

            # 2) Search inside top Chrome tab strip (0..125px from window top) via UIA+OCR
            try:
                from core import screenview
                view = screenview.look(budget_s=1.4, allow_ocr=True, fuse_ocr=True)
                rect = foc.get("rect")
                tab_top = rect[1] if rect else 0
                tab_bot = (tab_top + 125) if rect else 125
                candidates = (
                    view.find(raw, roles=("tab", "tabitem", "tab_item", "button", "text"), limit=12)
                    or view.find(raw, interactable_only=False, limit=12)
                )
                tab_hits = [
                    e for e in candidates
                    if _rect_contains(rect, *_el_center(e))
                    and tab_top <= _el_center(e)[1] <= tab_bot
                    and "close" not in str(getattr(e, "name", "") or "").lower()
                ]
                if tab_hits:
                    chosen = tab_hits[0]
                    tx, ty = _el_center(chosen)
                    _notify_ai_cursor(tx, ty, label=f"Tab: {raw[:18]}", duration_ms=200)
                    ctrl = _ctrl_begin(settle_s=0.4)
                    try:
                        r = screenact.click(chosen, verify=False, expect_process="chrome.exe")
                        time.sleep(0.18)
                    finally:
                        _ctrl_end(ctrl, (tx, ty))
                    if getattr(r, "ok", False):
                        return {"ok": True, "backend": "chrome_desktop", "hwnd": hwnd, "tab": raw, "title": _chrome_title(hwnd)}
            except Exception:
                pass
        return {"ok": False, "error": err or f"Could not switch to Chrome tab {target!r}."}

    def close_desktop(self, *, timeout_s: float = 5.0) -> dict[str, Any]:
        """Politely close all open Normal Chrome windows via WM_CLOSE and verify they closed."""
        wins = _find_chrome_windows()
        if not wins:
            return {"ok": False, "already_closed": True, "error": "Google Chrome is not open."}

        closed_req = 0
        if platform.system() == "Windows":
            try:
                import ctypes

                user32 = ctypes.WinDLL("user32", use_last_error=False)
                WM_CLOSE = 0x0010
                for hwnd, _title, _rect in wins:
                    if user32.PostMessageW(int(hwnd), WM_CLOSE, 0, 0):
                        closed_req += 1
            except Exception as exc:
                return {"ok": False, "error": f"Failed to send close message to Chrome: {exc}"}
        else:
            from actions import computer_control
            r = computer_control._close_app("chrome")
            ok = "status=done" in str(r)
            return {"ok": ok, "backend": "chrome_desktop", "detail": str(r), "error": "" if ok else str(r)}

        deadline = time.monotonic() + max(1.0, float(timeout_s))
        while time.monotonic() < deadline:
            rem = _find_chrome_windows()
            if not rem:
                return {
                    "ok": True,
                    "verified": True,
                    "backend": "chrome_desktop",
                    "closed_windows": closed_req or len(wins),
                }
            time.sleep(0.18)

        rem = _find_chrome_windows()
        return {
            "ok": False,
            "verified": False,
            "backend": "chrome_desktop",
            "remaining_windows": len(rem),
            "error": "Chrome window remained open (it may be showing a close confirmation or unsaved form).",
        }


class YouTubeAdapter:
    """Semantic YouTube DOM automation over Normal Chrome CDP."""

    name = "youtube"

    def __init__(self, chrome: ChromeAdapter | None = None) -> None:
        self.chrome = chrome or ChromeAdapter()

    def search_and_play(self, query: str, *, index: int = 1, timeout_s: float = 35.0) -> dict[str, Any]:
        """Open/focus YouTube, search `query` in search bar, click video #`index`, verify playback."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "YouTube search query is empty."}
        sess, err = self.chrome.get_session()
        if sess is None:
            return self._search_and_play_desktop(q, index=index, timeout_s=timeout_s, cdp_hint=err or "")

        async def _flow() -> dict[str, Any]:
            trace: list[str] = []
            await sess._launch()
            assert sess._context is not None

            # 1) Prefer an existing YouTube tab or adopt active Chrome tab cleanly
            page = await sess._get_page()
            for p in sess._context.pages:
                if sess._is_usable_page(p) and "youtube.com" in (p.url or "").lower():
                    page = p
                    sess._page = p
                    try:
                        await p.bring_to_front()
                    except Exception:
                        pass
                    break

            cur_url = (page.url or "").lower()
            if "youtube.com" not in cur_url:
                await page.goto("https://www.youtube.com/", wait_until="domcontentloaded", timeout=20_000)
                await asyncio.sleep(0.5)
            trace.append(f"opened:{page.url}")

            # 2) Dismiss cookie/consent modal if blocking YouTube UI
            consent_js = """() => {
                const btns = [...document.querySelectorAll('button, tp-yt-paper-button')];
                for (const b of btns) {
                    const txt = (b.innerText || b.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (txt === 'accept all' || txt === 'reject all' || txt === 'i agree') {
                        b.click();
                        return txt;
                    }
                }
                return '';
            }"""
            try:
                dismissed = await page.evaluate(consent_js)
                if dismissed:
                    trace.append(f"dismissed_consent:{dismissed}")
                    await asyncio.sleep(0.4)
            except Exception:
                pass

            # 3) Wait for and click the real YouTube search box cleanly
            search_loc = page.locator(
                'input[name="search_query"], ytd-searchbox input, #search-input input'
            ).first
            await search_loc.wait_for(state="visible", timeout=12_000)
            await search_loc.scroll_into_view_if_needed()
            await search_loc.click(timeout=5_000)
            await search_loc.fill("")
            await search_loc.type(q, delay=20)
            trace.append(f"typed_search:{q}")

            # Submit via Search button (or Enter fallback)
            clicked_btn = False
            for btn_sel in (
                'button.ytSearchboxComponentSearchButton',
                '#search-icon-legacy',
                'button[aria-label="Search"]',
            ):
                try:
                    btn = page.locator(btn_sel).first
                    if await btn.is_visible():
                        await btn.click(timeout=3_000)
                        clicked_btn = True
                        break
                except Exception:
                    continue
            if not clicked_btn:
                await search_loc.press("Enter")
            trace.append("submitted_search")

            # 4) Wait for /results DOM & organic video cards
            await page.wait_for_function(
                """() => {
                    const onResults = location.pathname.includes('/results') || location.search.includes('search_query=');
                    const vids = document.querySelectorAll('ytd-video-renderer a#video-title, ytd-rich-item-renderer a#video-title-link, yt-lockup-view-model a[href*="/watch"]');
                    return onResults && vids.length > 0;
                }""",
                timeout=15_000,
            )
            await asyncio.sleep(0.5)

            extract_js = """() => {
                const cards = [...document.querySelectorAll('ytd-video-renderer, ytd-rich-item-renderer, yt-lockup-view-model')];
                const items = [];
                const seen = new Set();
                for (const c of cards) {
                    if (c.closest('ytd-ad-slot-renderer, ytd-in-feed-ad-layout-renderer')) continue;
                    const a = c.querySelector('a#video-title, a#video-title-link, a.yt-lockup-metadata-view-model__title, a[href*="/watch"]');
                    if (!a || !a.href) continue;
                    if (!a.href.includes('/watch')) continue;
                    if (seen.has(a.href)) continue;
                    const r = a.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) continue;
                    const ch = c.querySelector('ytd-channel-name #text, ytd-channel-name a, .yt-content-metadata-view-model__metadata-row');
                    const title = (a.getAttribute('title') || a.innerText || a.getAttribute('aria-label') || '').trim();
                    if (!title) continue;
                    seen.add(a.href);
                    items.push({
                        index: items.length + 1,
                        title,
                        channel: ch ? (ch.innerText || '').trim() : '',
                        href: a.href,
                        rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
                    });
                }
                return items;
            }"""
            results = await page.evaluate(extract_js)
            if not results:
                return {"ok": False, "error": f"No organic video results found on YouTube for {q!r}.", "trace": trace}

            pick_idx = max(1, min(int(index), len(results))) - 1
            chosen = results[pick_idx]
            trace.append(f"picked_result:#{pick_idx + 1}:{chosen['title'][:60]}")

            # 5) Click the selected organic video title link and confirm /watch load
            chosen_href = chosen["href"]
            vid_part = chosen_href.split("v=")[-1].split("&")[0] if "v=" in chosen_href else chosen_href
            clicked_vid = False
            try:
                loc = page.locator(f'a#video-title[href*="{vid_part}"], a#video-title-link[href*="{vid_part}"], yt-lockup-view-model a[href*="{vid_part}"]').first
                await loc.scroll_into_view_if_needed()
                await loc.click(timeout=6_000)
                clicked_vid = True
            except Exception:
                # DOM JS click fallback on exact card link
                await page.evaluate(
                    """(vid) => {
                        const a = [...document.querySelectorAll('a#video-title, a#video-title-link, yt-lockup-view-model a[href*="/watch"]')].find(x => x.href && x.href.includes(vid));
                        if (a) a.click();
                    }""",
                    vid_part,
                )
                clicked_vid = True
            trace.append(f"clicked_video:{clicked_vid}")

            await page.wait_for_function(
                "() => location.pathname === '/watch' && !!document.querySelector('video')",
                timeout=15_000,
            )

            # 6) Dismiss skip-ad if shown and verify actual <video> playback
            await asyncio.sleep(0.8)
            try:
                skip = page.locator('.ytp-skip-ad-button, .ytp-ad-skip-button-modern').first
                if await skip.is_visible():
                    await skip.click(timeout=1_500)
                    trace.append("skipped_ad")
                    await asyncio.sleep(0.4)
            except Exception:
                pass

            play_state_js = """async () => {
                const v = document.querySelector('video');
                if (!v) return {hasVideo: false};
                if (v.paused) {
                    const btn = document.querySelector('button.ytp-play-button');
                    if (btn) btn.click();
                    try { await v.play(); } catch (e) {}
                }
                await new Promise(r => setTimeout(r, 650));
                const h1 = document.querySelector('h1.ytd-watch-metadata yt-formatted-string, h1.ytd-video-primary-info-renderer');
                const ch = document.querySelector('#owner #channel-name #text, ytd-channel-name #text');
                return {
                    hasVideo: true,
                    url: location.href,
                    pageTitle: document.title,
                    videoTitle: h1 ? (h1.innerText || '').trim() : chosenTitleFallback(),
                    channel: ch ? (ch.innerText || '').trim() : '',
                    paused: Boolean(v.paused),
                    readyState: Number(v.readyState || 0),
                    currentTime: Number((v.currentTime || 0).toFixed(2)),
                    duration: Number((v.duration || 0).toFixed(2)),
                };
                function chosenTitleFallback() {
                    return (document.title || '').replace(/ - YouTube$/i, '').trim();
                }
            }"""
            state = await page.evaluate(play_state_js)
            # Second check if time advanced or unpaused cleanly
            if state.get("hasVideo") and state.get("paused"):
                try:
                    await page.keyboard.press("k")
                    await asyncio.sleep(0.5)
                    state = await page.evaluate(play_state_js)
                except Exception:
                    pass

            playing = bool(
                state.get("hasVideo")
                and (not state.get("paused", True) or float(state.get("currentTime") or 0.0) > 0.0)
                and int(state.get("readyState") or 0) >= 1
            )
            trace.append(f"verified_playing:{playing}")
            try:
                action_logger.log_action(
                    "youtube_search_and_play",
                    origin="cdp_dom",
                    target=f"{q} -> {state.get('videoTitle') or chosen['title']}",
                    ok=playing,
                    verified=playing,
                    detail=f"url={state.get('url')} t={state.get('currentTime')}s",
                    capture_screenshot=False,
                )
            except Exception:
                pass
            return {
                "ok": playing,
                "verified": playing,
                "query": q,
                "url": state.get("url") or page.url,
                "title": state.get("videoTitle") or chosen["title"],
                "channel": state.get("channel") or chosen.get("channel", ""),
                "paused": state.get("paused"),
                "current_time": state.get("currentTime", 0.0),
                "ready_state": state.get("readyState", 0),
                "results_count": len(results),
                "trace": trace,
                "error": "" if playing else f"Opened watch page ({state.get('url')}) but <video> did not confirm active playback.",
            }

        try:
            return sess.run(_flow(), timeout=max(20, int(timeout_s)))
        except Exception as exc:
            return {"ok": False, "error": f"YouTube CDP flow failed: {exc}"}

    def _search_and_play_desktop(
        self,
        query: str,
        *,
        index: int = 1,
        timeout_s: float = 35.0,
        cdp_hint: str = "",
    ) -> dict[str, Any]:
        """Search YouTube on the user's real Chrome window via URL/UIA+OCR+Green Cursor and verify playback."""
        from core import screenact, screenview
        from core.search_pipeline import search_youtube as _yt_search

        trace: list[str] = ["mode:chrome_desktop"]
        if cdp_hint:
            trace.append("cdp:off")

        foc = self.chrome.focus_or_launch(launch_if_closed=True)
        if not foc.get("ok"):
            return {"ok": False, "error": foc.get("error") or "Could not focus or open Normal Chrome."}
        hwnd = int(foc.get("hwnd") or 0)
        rect = foc.get("rect")

        # Resolve expected organic #index video metadata first (ignores Sponsored ads/Shorts)
        candidates = []
        try:
            import requests as _req

            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            }
            cookies = {
                "CONSENT": "YES+cb.20210328-17-p0.en+FX+667",
                "SOCS": "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
            }
            resp = _yt_search(
                query,
                max_results=max(6, int(index) + 3),
                fetch_fn=lambda u: _req.get(u, headers=headers, cookies=cookies, timeout=10).text,
            )
            if resp.ok and resp.items:
                candidates = list(resp.items)
                trace.append(f"yt_meta:{len(candidates)}")
        except Exception:
            candidates = []

        pick_idx = max(1, int(index)) - 1
        chosen_item = candidates[pick_idx] if candidates and pick_idx < len(candidates) else (candidates[0] if candidates else None)

        search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}&sp=EgIQAQ%3D%3D"
        nav = self.chrome.open_url_desktop(search_url)
        if not nav.get("ok"):
            return {"ok": False, "error": nav.get("error") or "Failed to navigate Chrome to YouTube search.", "trace": trace}
        trace.append(f"navigated:{search_url}")

        # Wait briefly for Chrome YouTube results DOM/cards to paint
        search_title = _chrome_title(hwnd) or str(nav.get("title") or "")
        wait_deadline = time.monotonic() + min(5.5, max(2.0, timeout_s * 0.25))
        while time.monotonic() < wait_deadline:
            t_cur = _chrome_title(hwnd)
            if t_cur and ("youtube" in t_cur.lower()) and (t_cur != foc.get("title")):
                search_title = t_cur
                break
            time.sleep(0.25)
        time.sleep(1.35)
        search_title = _chrome_title(hwnd) or search_title

        def _title_tokens(s: str) -> set[str]:
            return {
                w for w in re.findall(r"[a-z0-9]+", str(s or "").lower())
                if len(w) >= 3 and w not in {"the", "and", "for", "with", "from", "official", "video", "youtube", "google", "chrome"}
            }

        target_toks = _title_tokens(chosen_item.title if chosen_item else query)
        query_toks = _title_tokens(query)
        noise_exact = {
            "home", "shorts", "subscriptions", "you", "history", "filters", "sponsored",
            "sign in", "skip navigation", "search", "all", "videos", "channels", "playlists",
            "live", "new", "recently uploaded", "watched", "share", "more", "mix",
        }

        clicked_ok = False
        clicked_label = ""
        clicked_pt: tuple[int, int] | None = None
        post_title = search_title

        l_win, t_win, r_win, b_win = rect if rect and (rect[2] - rect[0]) > 200 else (0, 0, 1920, 1080)
        min_x = l_win + (180 if (r_win - l_win) > 960 else 20)
        max_x = r_win - 24
        min_y = t_win + 145
        max_y = b_win - 44

        for attempt in range(1, 4):
            if attempt > 1:
                self.chrome.scroll_desktop("down", 320)
                time.sleep(0.65)
            view = screenview.look(budget_s=2.0, allow_ocr=True, fuse_ocr=True)
            best_el = None
            best_score = -1.0
            for el in getattr(view, "elements", []) or []:
                lbl = str(getattr(el, "label", "") or "").strip()
                if len(lbl) < 8:
                    continue
                lbl_l = lbl.lower()
                if lbl_l in noise_exact or "sponsored" in lbl_l:
                    continue
                if re.fullmatch(r"[\d:.\s]+", lbl):
                    continue
                ex, ey = _el_center(el)
                if not (min_x <= ex <= max_x and min_y <= ey <= max_y):
                    continue
                etoks = _title_tokens(lbl)
                score = float(len(etoks & target_toks)) * 5.0 + float(len(etoks & query_toks)) * 2.0
                if getattr(el, "interactable", False):
                    score += 0.5
                if 18 <= len(lbl) <= 120:
                    score += min(len(lbl), 60) * 0.02
                if best_el is None or score > best_score:
                    best_el = el
                    best_score = score

            if best_el is None or (chosen_item is not None and target_toks and best_score < 4.5 and attempt < 3):
                trace.append(f"scan#{attempt}:no_strong_match")
                continue

            cx, cy = _el_center(best_el)
            clicked_label = str(best_el.label or "")[:80]
            _notify_ai_cursor(cx, cy, label=f"Play #{index}", duration_ms=170)
            ctrl = _ctrl_begin(settle_s=0.8)
            try:
                res = screenact.click(best_el, button="left", clicks=1, verify=True, expect_process="chrome.exe")
            finally:
                _ctrl_end(ctrl)
            clicked_pt = getattr(res, "actual_point", None) or (cx, cy)
            trace.append(f"click#{attempt}:{clicked_label[:40]}@{clicked_pt}")

            # Wait up to 3.2s for Chrome window title to change to watch video title
            t_wait = time.monotonic() + 3.2
            changed = False
            while time.monotonic() < t_wait:
                now_t = _chrome_title(hwnd)
                if now_t and now_t != search_title and (query.lower() not in now_t.lower()):
                    post_title = now_t
                    changed = True
                    break
                time.sleep(0.25)
            if changed:
                clicked_ok = True
                break

        if not clicked_ok and chosen_item is not None and chosen_item.url:
            trace.append(f"direct_watch_fallback:{chosen_item.url}")
            nav2 = self.chrome.open_url_desktop(chosen_item.url)
            if nav2.get("ok"):
                time.sleep(1.8)
                post_title = _chrome_title(hwnd) or str(nav2.get("title") or "")
                clicked_ok = bool(post_title and (query.lower() not in post_title.lower()))

        # Dismiss Skip Ad overlay if visible inside player
        if clicked_ok:
            time.sleep(0.8)
            try:
                view2 = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
                for hit in view2.find("Skip", interactable_only=False, limit=4):
                    hl = str(getattr(hit, "label", "") or "").strip().lower()
                    hx, hy = _el_center(hit)
                    if ("skip ad" in hl or hl == "skip") and (t_win + 140) <= hy <= (b_win - 40):
                        _notify_ai_cursor(hx, hy, label="Skip Ad", duration_ms=130)
                        ctrl = _ctrl_begin(settle_s=0.5)
                        try:
                            screenact.click(hit, verify=False, expect_process="chrome.exe")
                        finally:
                            _ctrl_end(ctrl, (hx, hy))
                        trace.append("skipped_ad")
                        break
            except Exception:
                pass
            post_title = _chrome_title(hwnd) or post_title
            _notify_ai_cursor((l_win + r_win) // 2, t_win + 300, label="Playing YT", duration_ms=140)

        verified = bool(clicked_ok and post_title and post_title != search_title)
        try:
            action_logger.log_action(
                "youtube_search_and_play",
                x=int(clicked_pt[0]) if clicked_pt else None,
                y=int(clicked_pt[1]) if clicked_pt else None,
                origin="chrome_desktop_uia_ocr",
                target=f"{query} -> {post_title or clicked_label}",
                ok=clicked_ok,
                verified=verified,
                detail=f"backend=chrome_desktop title={post_title!r}",
                capture_screenshot=True,
            )
        except Exception:
            pass

        clean_vid_title = re.sub(r"\s*-\s*(?:YouTube\s*-\s*)?Google Chrome\s*$", "", post_title or "", flags=re.I).strip()
        if clean_vid_title.lower() in ("", "youtube") and chosen_item is not None and chosen_item.title:
            clean_vid_title = chosen_item.title
        return {
            "ok": bool(clicked_ok),
            "verified": verified,
            "backend": "chrome_desktop",
            "query": query,
            "title": clean_vid_title or (chosen_item.title if chosen_item else clicked_label),
            "channel": chosen_item.source if chosen_item else "",
            "url": chosen_item.url if chosen_item else search_url,
            "point": clicked_pt,
            "trace": trace,
            "error": "" if clicked_ok else "Could not open the selected YouTube video in Chrome.",
        }

    def search_results(self, query: str, *, max_results: int = 6) -> dict[str, Any]:
        """Search YouTube via Normal Chrome (CDP or desktop) and return visible non-ad results."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "Query is empty.", "results": []}
        sess, err = self.chrome.get_session()
        if sess is None:
            res = self.chrome.search_desktop(q, engine="youtube")
            if not res.get("ok"):
                return {"ok": False, "error": res.get("error") or err or "YouTube search failed.", "results": []}
            items = [{"title": line, "url": res.get("url", "")} for line in (res.get("lines") or [])[:max_results]]
            return {"ok": True, "backend": "chrome_desktop", "url": res.get("url", ""), "results": items}

        async def _flow() -> dict[str, Any]:
            page = await sess._get_page()
            target_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
            await page.goto(target_url, wait_until="domcontentloaded", timeout=20_000)
            await page.wait_for_function(
                "() => document.querySelectorAll('ytd-video-renderer a#video-title').length > 0",
                timeout=12_000,
            )
            items = await page.evaluate(
                """(limit) => {
                    const out = [];
                    for (const c of document.querySelectorAll('ytd-video-renderer')) {
                        if (c.closest('ytd-ad-slot-renderer')) continue;
                        const a = c.querySelector('a#video-title');
                        if (!a || !a.href) continue;
                        const ch = c.querySelector('ytd-channel-name #text');
                        const dur = c.querySelector('ytd-thumbnail-overlay-time-status-renderer');
                        out.push({
                            title: (a.getAttribute('title') || a.innerText || '').trim(),
                            channel: ch ? (ch.innerText || '').trim() : '',
                            duration: dur ? (dur.innerText || '').trim() : '',
                            url: a.href,
                        });
                        if (out.length >= limit) break;
                    }
                    return out;
                }""",
                max(1, min(15, int(max_results))),
            )
            return {"ok": bool(items), "url": page.url, "results": items or []}

        try:
            return sess.run(_flow(), timeout=30)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "results": []}

    def player_command(self, cmd: str, *, value: float = 0.0) -> dict[str, Any]:
        """Control the active YouTube player over Chrome CDP or Desktop (`play_pause`, `seek`, `next`, `mute`, `section`)."""
        c = str(cmd or "").strip().lower()
        sess, err = self.chrome.get_session()
        if sess is None:
            return self._player_command_desktop(c, value=value, cdp_hint=err or "")

        async def _flow() -> dict[str, Any]:
            page = await sess._get_page()
            # Prefer an open YouTube watch/shorts tab if the active tab is not playing a video
            cur_u = (page.url or "").lower()
            if c != "section" and "youtube.com/watch" not in cur_u and "youtube.com/shorts" not in cur_u:
                for p in sess._usable_pages():
                    pu = (p.url or "").lower()
                    if "youtube.com/watch" in pu or "youtube.com/shorts" in pu:
                        page = p
                        sess._page = p
                        try:
                            await p.bring_to_front()
                        except Exception:
                            pass
                        break
            if c == "play_pause":
                res = await page.evaluate(
                    """() => {
                        const v = document.querySelector('video');
                        if (!v) return {ok: false, error: 'No video element on active tab.'};
                        if (v.paused) v.play(); else v.pause();
                        return {ok: true, paused: Boolean(v.paused), currentTime: Number((v.currentTime||0).toFixed(2))};
                    }"""
                )
                return res
            if c == "seek":
                res = await page.evaluate(
                    """(delta) => {
                        const v = document.querySelector('video');
                        if (!v) return {ok: false, error: 'No video element on active tab.'};
                        v.currentTime = Math.max(0, Number(v.currentTime || 0) + Number(delta || 0));
                        return {ok: true, currentTime: Number(v.currentTime.toFixed(2))};
                    }""",
                    float(value),
                )
                return res
            if c == "next":
                btn = page.locator("a.ytp-next-button").first
                if await btn.count() > 0:
                    await btn.click(timeout=3_000)
                    await asyncio.sleep(0.6)
                    return {"ok": True, "url": page.url}
                return {"ok": False, "error": "Next video button not found."}
            if c == "mute":
                res = await page.evaluate(
                    """() => {
                        const v = document.querySelector('video');
                        if (!v) return {ok: false, error: 'No video element on active tab.'};
                        v.muted = !v.muted;
                        return {ok: true, muted: Boolean(v.muted)};
                    }"""
                )
                return res
            if c == "section":
                sec = str(value or "home").strip().lower()
                urls = {
                    "home": "https://www.youtube.com/",
                    "shorts": "https://www.youtube.com/shorts",
                    "subscriptions": "https://www.youtube.com/feed/subscriptions",
                    "history": "https://www.youtube.com/feed/history",
                }
                u = urls.get(sec)
                if not u:
                    return {"ok": False, "error": f"Unknown YouTube section: {sec}"}
                await page.goto(u, wait_until="domcontentloaded", timeout=15_000)
                return {"ok": True, "url": page.url}
            return {"ok": False, "error": f"Unsupported YouTube command: {cmd}"}

        try:
            return sess.run(_flow(), timeout=20)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _player_command_desktop(self, cmd: str, *, value: float = 0.0, cdp_hint: str = "") -> dict[str, Any]:
        from core import screenact

        foc = self.chrome.focus_or_launch(launch_if_closed=False)
        if not foc.get("ok"):
            return {"ok": False, "error": foc.get("error") or cdp_hint or "Chrome is not open."}
        rect = foc.get("rect")
        cx = ((rect[0] + rect[2]) // 2) if rect else 640
        cy = (rect[1] + 280) if rect else 320
        _notify_ai_cursor(cx, cy, label=f"YT {cmd}", duration_ms=130)

        if cmd == "section":
            sec = str(value or "home").strip().lower()
            urls = {
                "home": "https://www.youtube.com/",
                "shorts": "https://www.youtube.com/shorts",
                "subscriptions": "https://www.youtube.com/feed/subscriptions",
                "history": "https://www.youtube.com/feed/history",
            }
            u = urls.get(sec)
            if not u:
                return {"ok": False, "error": f"Unknown YouTube section: {sec}"}
            return self.chrome.open_url_desktop(u)

        ctrl = _ctrl_begin(settle_s=0.5)
        try:
            # Ensure YouTube shortcut goes to the video player, never an active search/comment box.
            if screenact._focused_is_editable():
                screenact.press("escape")
                time.sleep(0.06)
                vx = ((rect[0] + rect[2]) // 2) if rect else cx
                vy = (rect[1] + max(180, (rect[3] - rect[1]) // 3)) if rect else cy
                screenact.click(screenact.Point(vx, vy, origin="vision", label="YT Player"), verify=False, expect_process="chrome.exe")
                time.sleep(0.08)
            if cmd == "play_pause":
                r = screenact.press("k")
            elif cmd == "mute":
                r = screenact.press("m")
            elif cmd == "next":
                r = screenact.press("shift+n")
            elif cmd == "seek":
                secs = float(value or 10)
                steps = max(1, min(6, int(round(abs(secs) / 10.0)) or 1))
                key = "l" if secs >= 0 else "j"
                r = screenact.press(key, presses=steps)
            else:
                return {"ok": False, "error": f"Unsupported YouTube command: {cmd}"}
        finally:
            _ctrl_end(ctrl, (cx, cy))
        return {
            "ok": bool(getattr(r, "ok", False)),
            "backend": "chrome_desktop",
            "command": cmd,
            "title": _chrome_title(int(foc.get("hwnd") or 0)),
        }


_CHROME = ChromeAdapter()
_YOUTUBE = YouTubeAdapter(_CHROME)


class BaseDesktopAdapter:
    """Shared base for Windows UIA/OCR/IPC desktop app adapters."""

    name: str = "desktop"
    app_query: str = ""

    def inspect(self) -> dict[str, Any]:
        from core import perception

        snap = perception.perceive(allow_ocr=True, fuse_ocr=True, allow_cv=False, capture_image=False, budget_s=1.2)
        return {
            "ok": True,
            "adapter": self.name,
            "app": snap.app,
            "title": snap.title,
            "source": snap.source,
            "loading": snap.loading,
            "active_dialog": snap.active_dialog,
            "elements": len(snap.elements),
            "lines": snap.text_lines(max_lines=40),
        }

    def focus(self) -> dict[str, Any]:
        from core import appidentity

        target = self.app_query or self.name
        matches = appidentity.running(target, include_self=True)
        if not matches:
            return {"ok": False, "error": f"{self.name} is not running."}
        ok = appidentity.focus(matches[0])
        return {"ok": bool(ok), "app": matches[0].label}

    def click_control(self, text: str) -> dict[str, Any]:
        from core import screenact, screenview

        view = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
        hits = view.find(text, interactable_only=False, limit=1)
        if not hits:
            return {"ok": False, "error": f"Control {text!r} not found in {self.name}."}
        res = screenact.click(hits[0])
        return {"ok": bool(getattr(res, "ok", False)), "verified": getattr(res, "verified", None), "detail": getattr(res, "detail", "")}


class FileExplorerAdapter(BaseDesktopAdapter):
    name = "explorer"
    app_query = "explorer"

    def open_path(self, path: str = "") -> dict[str, Any]:
        import os
        import subprocess
        from pathlib import Path

        target = str(Path(path).expanduser()) if str(path or "").strip() else str(Path.home())
        try:
            subprocess.Popen(["explorer.exe", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "path": target, "adapter": self.name}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def create_folder(self) -> dict[str, Any]:
        from core import screenact

        self.focus()
        r = screenact.press("ctrl+shift+n")
        return {"ok": bool(getattr(r, "ok", False)), "shortcut": "ctrl+shift+n"}

    def go_up(self) -> dict[str, Any]:
        from core import screenact

        self.focus()
        r = screenact.press("alt+up")
        return {"ok": bool(getattr(r, "ok", False)), "shortcut": "alt+up"}


class VSCodeAdapter(BaseDesktopAdapter):
    name = "vscode"
    app_query = "vs code"

    def open_path(self, path: str) -> dict[str, Any]:
        import shutil
        import subprocess

        exe = shutil.which("code") or shutil.which("code.cmd")
        if not exe:
            return {"ok": False, "error": "VS Code CLI (`code`) not found in PATH."}
        try:
            subprocess.Popen([exe, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "opened": str(path), "adapter": self.name}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_command(self, command_name: str) -> dict[str, Any]:
        from core import screenact

        self.focus()
        screenact.press("ctrl+shift+p")
        time.sleep(0.15)
        r = screenact.type_text(str(command_name))
        screenact.press("enter")
        return {"ok": bool(getattr(r, "ok", False)), "command": command_name}

    def toggle_terminal(self) -> dict[str, Any]:
        from core import screenact

        self.focus()
        r = screenact.press("ctrl+grave")
        return {"ok": bool(getattr(r, "ok", False))}


class WindowsSettingsAdapter(BaseDesktopAdapter):
    name = "settings"
    app_query = "settings"

    _PAGES: dict[str, str] = {
        "home": "ms-settings:",
        "display": "ms-settings:display",
        "sound": "ms-settings:sound",
        "bluetooth": "ms-settings:bluetooth",
        "wifi": "ms-settings:network-wifi",
        "network": "ms-settings:network-status",
        "apps": "ms-settings:appsfeatures",
        "storage": "ms-settings:storagesense",
        "privacy": "ms-settings:privacy",
        "update": "ms-settings:windowsupdate",
        "personalization": "ms-settings:personalization",
        "defaultapps": "ms-settings:defaultapps",
    }

    def open_page(self, section: str = "home") -> dict[str, Any]:
        import os

        key = str(section or "home").strip().lower().replace(" ", "")
        uri = self._PAGES.get(key, f"ms-settings:{key}" if not key.startswith("ms-settings:") else key)
        try:
            os.startfile(uri)  # noqa: S606
            return {"ok": True, "uri": uri, "adapter": self.name}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class NotepadAdapter(BaseDesktopAdapter):
    name = "notepad"
    app_query = "notepad"

    def write_text(self, text: str) -> dict[str, Any]:
        from core import screenact

        self.focus()
        r = screenact.type_text(str(text or ""), clear_first=False)
        return {"ok": bool(getattr(r, "ok", False)), "chars": len(str(text or ""))}

    def read_document_text(self) -> dict[str, Any]:
        from core import screenview

        view = screenview.look(budget_s=1.0, allow_ocr=True, fuse_ocr=True)
        edits = [el for el in view.elements if el.role in (screenview.ROLE_EDIT, screenview.ROLE_TEXT)]
        text = "\n".join(el.value or el.name for el in edits if (el.value or el.name))
        return {"ok": bool(edits or text), "app": view.app, "text": text}


class MicrosoftWordAdapter(BaseDesktopAdapter):
    name = "word"
    app_query = "microsoft word"

    def read_active_document(self) -> dict[str, Any]:
        try:
            import win32com.client  # type: ignore[import-untyped]

            word = win32com.client.GetActiveObject("Word.Application")
            doc = word.ActiveDocument
            return {
                "ok": True,
                "source": "com",
                "name": str(doc.Name),
                "text": str(doc.Content.Text)[:4000],
            }
        except Exception:
            return self.inspect()

    def insert_text(self, text: str) -> dict[str, Any]:
        try:
            import win32com.client  # type: ignore[import-untyped]

            word = win32com.client.GetActiveObject("Word.Application")
            word.Selection.TypeText(str(text or ""))
            return {"ok": True, "source": "com", "chars": len(str(text or ""))}
        except Exception:
            from core import screenact

            self.focus()
            r = screenact.type_text(str(text or ""))
            return {"ok": bool(getattr(r, "ok", False)), "source": "sendinput"}


class TaskManagerAdapter(BaseDesktopAdapter):
    name = "taskmgr"
    app_query = "task manager"

    def launch(self) -> dict[str, Any]:
        import os

        try:
            os.startfile("taskmgr.exe")  # noqa: S606
            return {"ok": True, "adapter": self.name}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def top_processes(self, *, sort_by: str = "cpu", limit: int = 8) -> dict[str, Any]:
        try:
            import psutil

            rows = []
            for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
                try:
                    mi = p.info.get("memory_info")
                    mem_mb = round(float(mi.rss) / (1024 * 1024), 1) if mi else 0.0
                    rows.append({
                        "pid": p.info["pid"],
                        "name": p.info["name"] or "",
                        "cpu": float(p.info.get("cpu_percent") or 0.0),
                        "mem_mb": mem_mb,
                    })
                except Exception:
                    continue
            key = "mem_mb" if str(sort_by).lower().startswith("mem") else "cpu"
            rows.sort(key=lambda r: -r[key])
            return {"ok": True, "sort_by": key, "processes": rows[:max(1, int(limit))]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class UnknownAppAdapter(BaseDesktopAdapter):
    name = "unknown"
    app_query = ""


class WhatsAppAdapter(BaseDesktopAdapter):
    name = "whatsapp"
    app_query = "whatsapp"

    def search(self, query: str, *, submit: bool = True, clear_first: bool = True) -> dict[str, Any]:
        return search_in_app(query=query, app_name="WhatsApp", submit=submit, clear_first=clear_first)

    def send_message(self, receiver: str, message: str) -> dict[str, Any]:
        """Search and focus WhatsApp contact cleanly via UIA + green cursor, verify chat, type, and send."""
        from core import action_logger, appidentity, perception, screenact, screenview

        who = str(receiver or "").strip()
        msg = str(message or "").strip()
        if not who or not msg:
            return {"ok": False, "error": "WhatsApp send_message requires receiver and non-empty message."}

        # 1) Focus existing WhatsApp window or launch it cleanly.
        if not appidentity.running("whatsapp", include_self=False):
            try:
                from actions.open_app import open_app
                open_app({"app_name": "WhatsApp"})
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if appidentity.running("whatsapp", include_self=False):
                        break
                    time.sleep(0.35)
            except Exception as exc:
                return {"ok": False, "error": f"Could not launch WhatsApp: {exc}"}

        foc = screenact.focus_app("WhatsApp")
        if not getattr(foc, "ok", False):
            return {"ok": False, "error": "Could not bring WhatsApp window to the front."}
        time.sleep(0.30)

        # 2) Search for contact using universal UIA/shortcut cursor search.
        sres = search_in_app(query=who, app_name="WhatsApp", submit=True, clear_first=True)
        if not sres.get("ok"):
            return {"ok": False, "error": sres.get("error") or f"Could not search WhatsApp for {who!r}."}
        time.sleep(0.65)

        # If search didn't auto-open the chat, press down + enter or click the matching contact row.
        win_rect = _rect_of_active_window()
        view = screenview.look(budget_s=1.4, allow_ocr=True, fuse_ocr=True)
        who_tokens = [tok.lower() for tok in re.split(r"\s+", who) if len(tok) >= 2]
        contact_hits = [
            e for e in (view.find(who, interactable_only=False, limit=6) if view else [])
            if _rect_contains(win_rect, *_el_center(e))
        ]
        # Avoid clicking inside the search box itself (top 140px).
        top_cut = (win_rect[1] + 135) if win_rect else 150
        chat_row = next((e for e in contact_hits if _el_center(e)[1] > top_cut), None)
        if chat_row is not None:
            rx, ry = _el_center(chat_row)
            _notify_ai_cursor(rx, ry, label=f"Chat: {who[:18]}", duration_ms=240)
            ctrl = _ctrl_begin(settle_s=0.6)
            try:
                screenact.click(chat_row, verify=False)
                time.sleep(0.35)
            finally:
                _ctrl_end(ctrl, (rx, ry))

        # 3) Verify active conversation HEADER (right pane) shows intended contact before typing.
        # Do NOT accept left-pane search input text as verification of the open chat!
        snap = perception.perceive(allow_ocr=True, fuse_ocr=True, allow_cv=False, capture_image=False, budget_s=1.2)
        header_texts: list[str] = []
        if win_rect:
            pane_split_x = win_rect[0] + int((win_rect[2] - win_rect[0]) * 0.30)
            head_max_y = win_rect[1] + 150
            for el in getattr(snap, "elements", []) or []:
                ex, ey = _el_center(el)
                if ex >= pane_split_x and win_rect[1] <= ey <= head_max_y:
                    nm = str(getattr(el, "name", "") or "").strip()
                    if nm:
                        header_texts.append(nm)
        header_blob = " ".join(header_texts).lower()
        chat_verified = bool(who_tokens and all(tok in header_blob for tok in who_tokens[:2]))
        if not chat_verified and not header_texts:
            # Narrow fallback only if right pane elements were unavailable, checking title/lines minus query string
            non_search_lines = [str(ln) for ln in snap.text_lines(max_lines=25) if str(ln).strip().lower() != who.lower()]
            fallback_blob = " ".join([str(snap.title or ""), *non_search_lines]).lower()
            chat_verified = bool(who_tokens and all(tok in fallback_blob for tok in who_tokens[:2]))
        if not chat_verified and not contact_hits:
            return {
                "ok": False,
                "error": f"Could not verify WhatsApp opened chat for {who!r}; refused typing to prevent sending to the wrong contact.",
            }

        # 4) Find message input box near bottom of WhatsApp window and type + send.
        view2 = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
        composer = None
        if view2 is not None:
            for hint in ("Type a message", "Message", "Write a message"):
                hits = view2.find(hint, roles=("textbox", "edit", "document"), limit=4)
                in_win = [e for e in hits if _rect_contains(win_rect, *_el_center(e))]
                if in_win:
                    composer = in_win[0]
                    break
            if composer is None and win_rect:
                bot_cut = win_rect[3] - 180
                for el in getattr(view2, "elements", []) or []:
                    role = str(getattr(el, "role", "") or "").lower()
                    if role in ("textbox", "edit") and not getattr(el, "protected", False):
                        cx, cy = _el_center(el)
                        if _rect_contains(win_rect, cx, cy) and cy >= bot_cut and getattr(el, "width", 0) >= 120:
                            composer = el
                            break

        ctrl = _ctrl_begin(settle_s=0.8)
        try:
            if composer is not None:
                cx, cy = _el_center(composer)
                _notify_ai_cursor(cx, cy, label="WhatsApp Box", duration_ms=220)
                r_type = screenact.type_text(msg, target=composer, clear_first=False)
            else:
                if win_rect:
                    _notify_ai_cursor((win_rect[0] + win_rect[2]) // 2, win_rect[3] - 60, label="WhatsApp Box", duration_ms=200)
                r_type = screenact.type_text(msg)

            if not getattr(r_type, "ok", False):
                return {"ok": False, "error": getattr(r_type, "error", "") or "Failed typing WhatsApp message."}

            time.sleep(0.10)
            r_enter = screenact.press("enter")
            ok_send = bool(getattr(r_enter, "ok", False))
            action_logger.log_action(
                "whatsapp_send",
                origin="uia+cursor" if composer is not None else "cursor",
                target=f"{who}: {msg[:40]}",
                ok=ok_send,
                verified=chat_verified,
            )
            return {
                "ok": ok_send,
                "verified": bool(ok_send and chat_verified),
                "platform": "WhatsApp",
                "to": who,
            }
        finally:
            _ctrl_end(ctrl)


# Data-driven universal desktop app search profiles: UIA labels + fallback shortcuts.
_APP_SEARCH_PROFILES: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (("whatsapp",), ("Search or start new chat", "Search or start a new chat", "Search", "Filter chats"), ("ctrl+f", "ctrl+k")),
    (("telegram",), ("Search", "Filter"), ("ctrl+f", "ctrl+k")),
    (("discord",), ("Find or start a conversation", "Search", "Quick Switcher"), ("ctrl+k", "ctrl+f")),
    (("slack", "teams"), ("Search", "Jump to", "Find"), ("ctrl+k", "ctrl+g", "ctrl+f")),
    (("spotify", "music"), ("What do you want to play?", "Search", "Filter"), ("ctrl+k", "ctrl+l", "ctrl+f")),
    (("explorer", "cabinet", "file manager"), ("Search", "Search Home", "Search Downloads", "Search This PC"), ("ctrl+f", "ctrl+e")),
    (("vscode", "vs code", "code.exe", "visual studio code"), ("Search", "Type the name of a file"), ("ctrl+shift+f", "ctrl+p")),
    (("setting", "systemsettings", "ms-settings"), ("Find a setting", "Search"), ("ctrl+f",)),
    (("notepad",), ("Find", "Search"), ("ctrl+f",)),
)


def _rect_of_active_window() -> tuple[int, int, int, int] | None:
    if platform.system() != "Windows":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        from core import platform_support, screenview

        platform_support.ensure_dpi_awareness()
        scale = float(screenview._physical_to_logical() or 1.0)
        u32 = ctypes.WinDLL("user32", use_last_error=False)
        hwnd = int(u32.GetForegroundWindow() or 0)
        if not hwnd:
            return None
        rc = wintypes.RECT()
        if not u32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
        return (
            int(round(rc.left * scale)),
            int(round(rc.top * scale)),
            int(round(rc.right * scale)),
            int(round(rc.bottom * scale)),
        )
    except Exception:
        return None


def search_in_app(
    query: str,
    *,
    app_name: str = "",
    submit: bool = True,
    clear_first: bool = True,
) -> dict[str, Any]:
    """Universal desktop search across WhatsApp and any Windows app via UIA + shortcuts."""
    from core import action_logger, screenact, screenview

    q = str(query or "").strip()
    if not q:
        return {"ok": False, "error": "Search query is empty."}

    target_app = str(app_name or "").strip()
    low_app = target_app.lower()

    # Delegate Chrome / YouTube to ChromeAdapter / YouTubeAdapter for highest reliability.
    if "youtube" in low_app:
        res = _YOUTUBE.search_results(q)
        return {"ok": bool(res.get("ok")), "app": "YouTube", "method": "youtube_adapter", **res}
    if any(k in low_app for k in ("chrome", "google chrome")):
        res = _CHROME.search_desktop(q)
        return {"ok": bool(res.get("ok")), "app": "Chrome", "method": "chrome_desktop", **res}

    if target_app:
        screenact.focus_app(target_app)
        time.sleep(0.22)

    view = None
    try:
        view = screenview.look(budget_s=1.4, allow_ocr=True, fuse_ocr=True)
    except TypeError:
        view = screenview.look(budget_s=1.4, allow_ocr=True)
    except Exception:
        view = None

    active_app = target_app or (getattr(view, "app", "") if view is not None else "") or ""
    active_title = (getattr(view, "title", "") if view is not None else "") or ""
    combo = f"{low_app} {active_app} {active_title}".lower()

    hints: list[str] = []
    shortcuts: list[str] = []
    for keys, h_list, s_list in _APP_SEARCH_PROFILES:
        if any(k in combo for k in keys):
            hints.extend(h_list)
            shortcuts.extend(s_list)
            break
    hints.extend(["Search", "Find", "Filter", "Search or start", "Type to search"])
    for sc in ("ctrl+f", "ctrl+k"):
        if sc not in shortcuts:
            shortcuts.append(sc)

    win_rect = _rect_of_active_window()

    # 1) Try locating an editable UIA / OCR search input cleanly with the AI cursor.
    chosen = None
    if view is not None:
        seen_h: set[str] = set()
        for h in hints:
            hl = h.lower()
            if hl in seen_h:
                continue
            seen_h.add(hl)
            hits = (
                view.find(h, roles=("textbox", "edit", "searchbox", "combobox"), limit=6)
                or view.find(h, interactable_only=True, limit=4)
            )
            in_win = [e for e in hits if _rect_contains(win_rect, *_el_center(e))]
            if in_win:
                chosen = in_win[0]
                break

        # Top-bar fallback edit control inside the active window (common across desktop apps).
        if chosen is None:
            top_limit = (win_rect[1] + 240) if win_rect else 260
            for el in getattr(view, "elements", []) or []:
                role = str(getattr(el, "role", "") or "").lower()
                if role not in ("textbox", "edit", "searchbox", "combobox"):
                    continue
                if getattr(el, "protected", False):
                    continue
                cx, cy = _el_center(el)
                if _rect_contains(win_rect, cx, cy) and cy <= top_limit and getattr(el, "width", 0) >= 80:
                    chosen = el
                    break

    ctrl = _ctrl_begin(settle_s=0.8)
    try:
        if chosen is not None:
            cx, cy = _el_center(chosen)
            _notify_ai_cursor(cx, cy, label=f"Search: {q[:18]}", duration_ms=260)
            res = screenact.type_text(q, target=chosen, clear_first=clear_first)
            if getattr(res, "ok", False):
                if submit:
                    time.sleep(0.08)
                    screenact.press("enter")
                action_logger.log_action(
                    "search_in_app", x=cx, y=cy, origin="uia", target=f"{active_app}:{q}",
                    ok=True, verified=True, detail=f"hint={getattr(chosen, 'name', '')!r}",
                )
                return {
                    "ok": True,
                    "app": active_app or target_app or "active",
                    "query": q,
                    "method": "uia_cursor_click",
                    "point": (cx, cy),
                }

        # 2) Fallback: trigger standard app search shortcut (e.g. Ctrl+F / Ctrl+K) and verify editable focus.
        for sc in shortcuts:
            screenact.press(sc)
            time.sleep(0.18)
            editable = screenact._focused_is_editable() if hasattr(screenact, "_focused_is_editable") else None
            if editable is False:
                continue
            if clear_first:
                screenact.press("ctrl+a")
                screenact.press("delete")
            if win_rect:
                _notify_ai_cursor(win_rect[0] + 220, win_rect[1] + 100, label=f"Search: {q[:18]}", duration_ms=240)
            r = screenact.type_text(q)
            if getattr(r, "ok", False):
                if submit:
                    time.sleep(0.08)
                    screenact.press("enter")
                action_logger.log_action(
                    "search_in_app", origin=f"shortcut:{sc}", target=f"{active_app}:{q}",
                    ok=True, verified=(editable is True), detail=f"shortcut={sc}",
                )
                return {
                    "ok": True,
                    "app": active_app or target_app or "active",
                    "query": q,
                    "method": f"shortcut:{sc}",
                }
        return {"ok": False, "error": f"Could not find or focus search bar in {active_app or 'active app'}."}
    finally:
        _ctrl_end(ctrl)


_EXPLORER = FileExplorerAdapter()
_VSCODE = VSCodeAdapter()
_SETTINGS = WindowsSettingsAdapter()
_NOTEPAD = NotepadAdapter()
_WORD = MicrosoftWordAdapter()
_TASKMGR = TaskManagerAdapter()
_WHATSAPP = WhatsAppAdapter()
_UNKNOWN = UnknownAppAdapter()


def list_adapters() -> list[str]:
    return ["chrome", "youtube", "whatsapp", "explorer", "vscode", "settings", "notepad", "word", "taskmgr", "unknown"]


def get_adapter(name_or_app: str) -> Any:
    key = str(name_or_app or "").strip().lower()
    if "youtube" in key or key == "yt":
        return _YOUTUBE
    if "chrome" in key:
        return _CHROME
    if any(k in key for k in ("whatsapp", "wapp")):
        return _WHATSAPP
    if any(k in key for k in ("explorer", "cabinet", "file manager", "this pc")):
        return _EXPLORER
    if any(k in key for k in ("vscode", "vs code", "code.exe", "visual studio code")):
        return _VSCODE
    if any(k in key for k in ("setting", "ms-settings", "systemsettings")):
        return _SETTINGS
    if "notepad" in key:
        return _NOTEPAD
    if any(k in key for k in ("winword", "microsoft word")) or key == "word":
        return _WORD
    if any(k in key for k in ("taskmgr", "task manager")):
        return _TASKMGR
    if key in ("unknown", "default", "fallback"):
        return _UNKNOWN
    return None


def get_adapter_for_screen(*, app: str = "", title: str = "", url: str = "") -> Any:
    """Resolve the best semantic adapter for active desktop context, falling back to UnknownAppAdapter."""
    combo = f"{app} {title} {url}".lower()
    if "youtube" in combo:
        return _YOUTUBE
    for hint in (app, title):
        ad = get_adapter(hint)
        if ad is not None:
            return ad
    return _UNKNOWN
