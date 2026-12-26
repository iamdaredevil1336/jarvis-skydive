"""
actions/window_manager.py — Smart Windows Workspace, Snapping, and Split-Screen Control.

Auto-discovered by core/action_loader.py. Strictly free of Qt widget imports.
"""
from __future__ import annotations

import json
import platform
import time
from typing import Any

from core import outcome

_IS_WINDOWS = platform.system() == "Windows"


def _fly_cursor_to_rect(rect: tuple[int, int, int, int], label: str) -> None:
    try:
        from actions.skydive_control import show_cursor_at
        l, t, r, b = rect
        cx = int((l + r) // 2)
        cy = int(min(b, t + 18))
        show_cursor_at(cx, cy, label=label[:28], color="green", duration_ms=240)
    except Exception:
        pass


def _enum_desktop_windows() -> list[dict[str, Any]]:
    """Return visible non-assistant top-level desktop windows (foreground first)."""
    if not _IS_WINDOWS:
        return []
    import ctypes
    from ctypes import wintypes
    import psutil
    from core import platform_support, screenview

    platform_support.ensure_dpi_awareness()
    scale = float(screenview._physical_to_logical() or 1.0)
    user32 = ctypes.WinDLL("user32", use_last_error=False)
    fg = int(user32.GetForegroundWindow() or 0)
    pid_name_cache: dict[int, str] = {}
    rows: list[dict[str, Any]] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _visit(hwnd, _lp):
        ih = int(hwnd or 0)
        if not ih or not user32.IsWindowVisible(hwnd):
            return True
        try:
            dwmapi = ctypes.windll.dwmapi
            cloaked = ctypes.c_int(0)
            if dwmapi.DwmGetWindowAttribute(ih, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                return True
        except Exception:
            pass
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        p_int = int(pid.value or 0)
        if not p_int:
            return True
        try:
            if screenview.is_own_pid(p_int):
                return True
        except Exception:
            pass
        ln = int(user32.GetWindowTextLengthW(hwnd) or 0)
        if ln <= 0:
            return True
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(hwnd, buf, ln + 1)
        title = (buf.value or "").strip()
        if not title or title in ("Program Manager", "Windows Input Experience"):
            return True
        pname = pid_name_cache.get(p_int)
        if pname is None:
            try:
                pname = str(psutil.Process(p_int).name() or "")
            except Exception:
                pname = ""
            pid_name_cache[p_int] = pname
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
        if w < 100 or h < 60:
            return True
        rows.append({
            "hwnd": ih,
            "pid": p_int,
            "app": pname.removesuffix(".exe"),
            "title": title,
            "active": ih == fg,
            "rect": rect,
        })
        return True

    user32.EnumWindows(WNDENUMPROC(_visit), 0)
    rows.sort(key=lambda r: (0 if r["active"] else 1))
    return rows


def _match_window(query: str, windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    q = str(query or "").strip().lower()
    if not windows:
        return None
    if not q:
        return windows[0]
    for w in windows:
        if q == w["app"].lower() or q == w["title"].lower():
            return w
    for w in windows:
        if q in w["app"].lower() or q in w["title"].lower():
            return w
    return None


def _monitor_work_area(hwnd: int) -> tuple[int, int, int, int]:
    """Return physical (left, top, right, bottom) work-area for the monitor containing hwnd."""
    import ctypes
    from ctypes import wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=False)
    hmon = user32.MonitorFromWindow(int(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        r = mi.rcWork
        return int(r.left), int(r.top), int(r.right), int(r.bottom)
    wa = wintypes.RECT()
    if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0):  # SPI_GETWORKAREA
        return int(wa.left), int(wa.top), int(wa.right), int(wa.bottom)
    return 0, 0, 1920, 1040


def _dwm_frame_insets(hwnd: int) -> tuple[int, int, int, int]:
    """Return invisible DWM border offsets (left, top, right, bottom) to compensate MoveWindow."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        dwmapi = ctypes.windll.dwmapi
        win_r = wintypes.RECT()
        ext_r = wintypes.RECT()
        if (
            user32.GetWindowRect(int(hwnd), ctypes.byref(win_r))
            and dwmapi.DwmGetWindowAttribute(int(hwnd), 9, ctypes.byref(ext_r), ctypes.sizeof(ext_r)) == 0
        ):
            dl = max(0, min(16, int(ext_r.left - win_r.left)))
            dt = max(0, min(16, int(ext_r.top - win_r.top)))
            dr = max(0, min(16, int(win_r.right - ext_r.right)))
            db = max(0, min(16, int(win_r.bottom - ext_r.bottom)))
            return (dl, dt, dr, db)
    except Exception:
        pass
    return (0, 0, 0, 0)


def _place_window(
    hwnd: int,
    side: str,
    *,
    work_area: tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    import ctypes
    from core import screenact, screenview

    user32 = ctypes.WinDLL("user32", use_last_error=False)
    s = str(side or "").strip().lower().replace("-", "_").replace(" ", "_")

    if s in ("minimize", "min"):
        user32.ShowWindow(int(hwnd), 6)  # SW_MINIMIZE
        return {"ok": True, "placement": "minimize"}
    if s in ("maximize", "max", "fullscreen"):
        user32.ShowWindow(int(hwnd), 3)  # SW_MAXIMIZE
        screenact._win_focus_hwnd(int(hwnd))
        return {"ok": True, "placement": "maximize"}
    if s == "restore":
        if user32.IsIconic(int(hwnd)):
            user32.ShowWindow(int(hwnd), 9)  # SW_RESTORE
        screenact._win_focus_hwnd(int(hwnd))
        return {"ok": True, "placement": "restore"}

    # Un-maximize / un-minimize before MoveWindow so coordinates take effect cleanly.
    if user32.IsZoomed(int(hwnd)) or user32.IsIconic(int(hwnd)):
        user32.ShowWindow(int(hwnd), 9)  # SW_RESTORE
    wl, wt, wr, wb = work_area if work_area is not None else _monitor_work_area(hwnd)
    ww = max(320, wr - wl)
    wh = max(240, wb - wt)

    if s in ("left", "left_half"):
        nx, ny, nw, nh = wl, wt, ww // 2, wh
    elif s in ("right", "right_half"):
        nx, ny, nw, nh = wl + (ww // 2), wt, ww - (ww // 2), wh
    elif s in ("top", "top_half"):
        nx, ny, nw, nh = wl, wt, ww, wh // 2
    elif s in ("bottom", "bottom_half"):
        nx, ny, nw, nh = wl, wt + (wh // 2), ww, wh - (wh // 2)
    elif s in ("center", "middle"):
        cw = int(ww * 0.72)
        ch = int(wh * 0.80)
        nx, ny, nw, nh = wl + (ww - cw) // 2, wt + (wh - ch) // 2, cw, ch
    else:
        return {"ok": False, "error": f"Unknown placement: {side!r}"}

    il, it, ir, ib = _dwm_frame_insets(hwnd)
    ok = bool(user32.MoveWindow(int(hwnd), int(nx - il), int(ny - it), int(nw + il + ir), int(nh + it + ib), True))
    if ok:
        screenact._win_focus_hwnd(int(hwnd))
        scale = float(screenview._physical_to_logical() or 1.0)
        _fly_cursor_to_rect(
            (int(nx * scale), int(ny * scale), int((nx + nw) * scale), int((ny + nh) * scale)),
            f"Snap {s}",
        )
    return {"ok": ok, "placement": s, "rect": (nx, ny, nx + nw, ny + nh)}


def window_manager(parameters: dict, player=None, **_ctx) -> str:
    """Manage desktop windows: list_windows, snap_window, split_screen, minimize_others."""
    p = parameters or {}
    action = str(p.get("action") or "list_windows").strip().lower()

    if not _IS_WINDOWS:
        return outcome.failed("window_manager", "Window snapping/split-screen is currently supported on Windows only.")

    try:
        windows = _enum_desktop_windows()
        if action in ("list", "list_windows"):
            compact = [
                {"app": w["app"], "title": w["title"][:90], "active": w["active"]}
                for w in windows[:25]
            ]
            return outcome.done(
                "window_manager",
                action="list_windows",
                count=len(compact),
                windows=json.dumps(compact, ensure_ascii=False),
            )

        if action in ("snap", "snap_window", "move_window"):
            target = str(p.get("target") or p.get("app_name") or "").strip()
            side = str(p.get("side") or p.get("placement") or "left").strip()
            win = _match_window(target, windows)
            if win is None:
                return outcome.failed("window_manager", f"No matching open window found for {target!r}.")
            res = _place_window(win["hwnd"], side)
            if res.get("ok"):
                return outcome.done("window_manager", action="snap_window", app=win["app"], title=win["title"][:60], side=side, verified=True)
            return outcome.failed("window_manager", res.get("error") or "snap_window failed.")

        if action in ("split", "split_screen"):
            left_q = str(p.get("left_app") or p.get("target") or "").strip()
            right_q = str(p.get("right_app") or p.get("second_target") or "").strip()
            if not left_q or not right_q:
                return outcome.failed("window_manager", "split_screen requires both left_app and right_app.")
            w_left = _match_window(left_q, windows)
            remaining = [w for w in windows if not (w_left and w["hwnd"] == w_left["hwnd"])]
            w_right = _match_window(right_q, remaining)
            if w_left is None or w_right is None:
                missing = left_q if w_left is None else right_q
                return outcome.failed("window_manager", f"Open window not found for {missing!r}.")
            wa = _monitor_work_area(w_left["hwnd"])
            r1 = _place_window(w_left["hwnd"], "left", work_area=wa)
            time.sleep(0.08)
            r2 = _place_window(w_right["hwnd"], "right", work_area=wa)
            if r1.get("ok") and r2.get("ok"):
                return outcome.done(
                    "window_manager",
                    action="split_screen",
                    left=w_left["app"],
                    right=w_right["app"],
                    verified=True,
                )
            return outcome.failed("window_manager", "Could not split one or both windows.")

        if action in ("minimize_others", "focus_clean"):
            keep_q = str(p.get("target") or p.get("app_name") or "").strip()
            keep_win = _match_window(keep_q, windows) if keep_q else (windows[0] if windows else None)
            if keep_win is None:
                return outcome.failed("window_manager", "No active window found to keep open.")
            minimized = 0
            for w in windows:
                if w["hwnd"] != keep_win["hwnd"]:
                    if _place_window(w["hwnd"], "minimize").get("ok"):
                        minimized += 1
            _place_window(keep_win["hwnd"], "restore")
            return outcome.done(
                "window_manager",
                action="minimize_others",
                kept=keep_win["app"],
                minimized=minimized,
                verified=True,
            )

        return outcome.failed("window_manager", f"Unknown window_manager action: {action!r}")
    except Exception as exc:
        return outcome.failed("window_manager", f"window_manager error: {exc}")


TOOL = {
    "name": "window_manager",
    "description": (
        "Manages open desktop windows: list_windows, snap_window (left, right, top, "
        "bottom, maximize, minimize, restore, center), split_screen (two apps side-by-side "
        "50/50), and minimize_others (clear workspace except one app)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "list_windows | snap_window | split_screen | minimize_others",
            },
            "target": {
                "type": "STRING",
                "description": "Window/app name or title substring for snap_window or minimize_others (omit for current foreground window).",
            },
            "side": {
                "type": "STRING",
                "description": "For snap_window: left | right | top | bottom | maximize | minimize | restore | center",
            },
            "left_app": {
                "type": "STRING",
                "description": "For split_screen: app/window to snap on the left half.",
            },
            "right_app": {
                "type": "STRING",
                "description": "For split_screen: app/window to snap on the right half.",
            },
        },
        "required": ["action"],
    },
    "handler": window_manager,
}
