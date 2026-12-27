#computer_control.py
import io
import json
import platform
import re
import string
import subprocess
import sys

if platform.system() == "Windows":
    _WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_HIDE: dict = {}
import time
import random
from pathlib import Path

from core import appidentity, outcome
from core.lazyimport import LazyModule, installed

# pyautogui and pyperclip are imported on first USE, not at launch — see
# core/lazyimport.py for why and for what stays the same. The flags still mean
# "is it installed?" and still answer without importing anything.
_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    """Settings that used to sit beside the import, run once when it happens."""
    module.FAILSAFE = True
    module.PAUSE    = 0.05


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE         = _base_dir()
_CONFIG_PATH  = _BASE / "config" / "api_keys.json"
_MEMORY_PATH  = _BASE / "memory" / "long_term.json"

def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _platform_os() -> str:
    return {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(
        platform.system(), "linux"
    )

def _get_os() -> str:
    return _load_config().get("os_system", _platform_os()).lower()


def _get_api_key() -> str:
    return _load_config().get("gemini_api_key", "")

_SAFE_SCREENSHOT_ROOTS = (
    Path.home(),
)

def _safe_screenshot_path(requested: str | None) -> Path:
    fallback = Path.home() / "Desktop" / "jarvis_screenshot.png"
    if not requested:
        return fallback
    try:
        p = Path(requested).expanduser().resolve()
        for root in _SAFE_SCREENSHOT_ROOTS:
            if p.is_relative_to(root.resolve()):
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return fallback

def _require_pyautogui():
    """Refuse early, with the sentence that says what to install.

    The import itself is the module `__getattr__`'s job; this stays exactly
    what it was — the check that turns a missing optional dependency into an
    instruction rather than a traceback.
    """
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _require_pyperclip() -> bool:
    """Is the clipboard usable? Returns a bool rather than raising, because
    every caller already has a hotkey fallback written for the case where it
    is not — turning that into an exception would break the path built to
    survive it."""
    return _PYPERCLIP

_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn",
    "Avery", "Blake", "Cameron", "Dakota", "Emerson", "Finley", "Harper",
]
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Moore", "Taylor", "Anderson", "Thomas", "Jackson",
]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me", "mail.com"]


def _random_data(data_type: str) -> str:
    dt = data_type.lower().strip()

    if dt == "first_name":
        return random.choice(_FIRST_NAMES)

    if dt == "last_name":
        return random.choice(_LAST_NAMES)

    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"

    if dt == "email":
        first = random.choice(_FIRST_NAMES).lower()
        last  = random.choice(_LAST_NAMES).lower()
        num   = random.randint(10, 999)
        return f"{first}.{last}{num}@{random.choice(_DOMAINS)}"

    if dt == "username":
        return f"{random.choice(_FIRST_NAMES).lower()}{random.randint(100, 9999)}"

    if dt == "password":
        chars = string.ascii_letters + string.digits + "!@#$%"
        raw   = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.digits)
            + random.choice("!@#$%")
            + "".join(random.choices(chars, k=9))
        )
        return "".join(random.sample(raw, len(raw)))

    if dt == "phone":
        return f"+1{random.randint(200,999)}{random.randint(1_000_000, 9_999_999)}"

    if dt == "birthday":
        y = random.randint(1980, 2000)
        m = random.randint(1, 12)
        d = random.randint(1, 28)
        return f"{m:02d}/{d:02d}/{y}"

    if dt == "address":
        num    = random.randint(100, 9999)
        street = random.choice(["Main St", "Oak Ave", "Park Blvd", "Elm St", "Cedar Ln"])
        return f"{num} {street}"

    if dt == "zip_code":
        return str(random.randint(10000, 99999))

    if dt == "city":
        return random.choice(["New York", "Los Angeles", "Chicago", "Houston", "Phoenix"])

    return f"random_{data_type}_{random.randint(1000, 9999)}"

def _user_profile() -> dict:
    """Read identity fields from long-term memory (SQLite + JSON)."""
    try:
        from memory.memory_manager import load_memory

        data = load_memory()
        identity = data.get("identity", {})
        if isinstance(identity, dict):
            return {k: (v.get("value", "") if isinstance(v, dict) else str(v or "")) for k, v in identity.items()}
    except Exception:
        pass
    try:
        if _MEMORY_PATH.exists():
            data     = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
            identity = data.get("identity", {})
            return {k: v.get("value", "") for k, v in identity.items()}
    except Exception:
        pass
    return {}

def _focus_previous_non_self_window() -> bool:
    """Bring the top-most visible non-assistant application window to the foreground."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        from core import appidentity, screenview

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        skip_classes = {"progman", "workerw", "shell_traywnd", "shell_secondarytraywnd", "windows.ui.core.corewindow"}
        found_pid = 0
        found_hwnd = 0

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd, _lp):
            nonlocal found_pid, found_hwnd
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            if cls_buf.value.strip().lower() in skip_classes:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            p = int(pid.value)
            if not p or screenview.is_own_pid(p):
                return True
            found_pid = p
            found_hwnd = int(hwnd)
            return False

        user32.EnumWindows(WNDENUMPROC(_visit), 0)
        if not found_hwnd:
            return False
        try:
            from core import screenact
            if hasattr(screenact, "restore_non_self_hwnd"):
                return screenact.restore_non_self_hwnd(found_hwnd)
            if user32.IsIconic(found_hwnd):
                user32.ShowWindow(found_hwnd, 9)  # SW_RESTORE only if minimized
            user32.SetForegroundWindow(found_hwnd)
            time.sleep(0.08)
            return True
        except Exception:
            if found_pid:
                import psutil
                nm = psutil.Process(found_pid).name()
                ms = appidentity.running(nm)
                return bool(ms and appidentity.focus(ms[0]))
    except Exception:
        return False
    return False


def _ensure_keyboard_target(params: dict | None = None) -> tuple[Any, str | None]:
    """Ensure keyboard focus is in the target window/field and return `(screenact_target, err)`."""
    p = params or {}
    want_app = str(p.get("app_name") or "").strip()
    want_title = str(p.get("title") or "").strip()
    has_point_arg = (
        p.get("x") is not None and p.get("y") is not None
    ) or bool(str(p.get("target_text") or p.get("description") or "").strip())

    if want_app:
        try:
            from core import screenact
            screenact.focus_app(want_app)
            time.sleep(0.08)
        except Exception:
            pass
    elif want_title:
        _focus_window(want_title)

    if has_point_arg:
        pt, el = _resolve_target(p, prefer_roles=("edit", "textbox", "combobox", "searchbox"))
        if pt is None:
            lbl = str(p.get("target_text") or p.get("description") or "").strip()
            return None, f"Element not found on screen: '{lbl}'"
        from core import screenact
        lbl = str(p.get("target_text") or p.get("description") or "field").strip()
        _notify_cursor(pt[0], pt[1], lbl or "type")
        orig = f"uia:{getattr(el, 'role', '')}" if (el is not None and getattr(el, "role", "")) else "vision"
        return screenact.Point(
            pt[0],
            pt[1],
            origin=orig,
            label=lbl,
            protected=bool(getattr(el, "protected", False)),
            enabled=bool(getattr(el, "enabled", True)),
            role=str(getattr(el, "role", "") or ""),
        ), None

    try:
        from core import screenact
        if screenact._self_has_keyboard():
            _focus_previous_non_self_window()
    except Exception:
        pass
    return None, None


def _type(text: str, interval: float = 0.03, *, target=None, clear_first: bool = False, sensitive: bool = False) -> str:
    txt = str(text if text is not None else "")
    if not txt:
        return outcome.failed("computer_control", "type requires non-empty text")
    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        if screenact.available()[0]:
            res = screenact.type_text(txt, target=target, clear_first=clear_first)
            pt = res.point if getattr(res, "point", (0, 0)) != (0, 0) else (
                (target.x, target.y) if target is not None and hasattr(target, "x") else None
            )
            action_logger.log_action(
                "type",
                x=pt[0] if pt else None,
                y=pt[1] if pt else None,
                origin=getattr(res, "origin", "") or (getattr(target, "origin", "") if target is not None else "keyboard"),
                target=txt[:48],
                ok=bool(res.ok),
                verified=res.ok,
                detail=getattr(res, "detail", ""),
                error=getattr(res, "error", ""),
                sensitive=sensitive,
                capture_screenshot=False,
            )
            if res.ok:
                return f"Typed: {txt[:60]}{'…' if len(txt) > 60 else ''}"
            return outcome.failed("computer_control", res.error or "typing failed")
    except Exception as exc:
        return outcome.failed("computer_control", f"typing error: {exc}")
    finally:
        _skydive_guard_end()
    _require_pyautogui()
    time.sleep(0.15)
    pyautogui.typewrite(txt, interval=interval)
    return f"Typed: {txt[:60]}{'…' if len(txt) > 60 else ''}"


def _smart_type(text: str, clear_first: bool = True, *, target=None, sensitive: bool = False) -> str:
    txt = str(text if text is not None else "")
    if not txt:
        return outcome.failed("computer_control", "smart_type requires non-empty text")
    if clear_first and target is None:
        clr_res = _clear_field()
        if "status=failed" in str(clr_res):
            return clr_res
        time.sleep(0.06)

    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        if screenact.available()[0]:
            res = screenact.type_text(txt, target=target, clear_first=(clear_first and target is not None))
            pt = res.point if getattr(res, "point", (0, 0)) != (0, 0) else (
                (target.x, target.y) if target is not None and hasattr(target, "x") else None
            )
            action_logger.log_action(
                "smart_type",
                x=pt[0] if pt else None,
                y=pt[1] if pt else None,
                origin=getattr(res, "origin", "") or (getattr(target, "origin", "") if target is not None else "keyboard"),
                target=txt[:48],
                ok=bool(res.ok),
                verified=res.ok,
                detail=getattr(res, "detail", ""),
                error=getattr(res, "error", ""),
                sensitive=sensitive,
                capture_screenshot=False,
            )
            if res.ok:
                return f"Smart-typed: {txt[:60]}{'…' if len(txt) > 60 else ''}"
            return outcome.failed("computer_control", res.error or "smart_type failed")
    except Exception as exc:
        return outcome.failed("computer_control", f"smart_type error: {exc}")
    finally:
        _skydive_guard_end()

    _require_pyautogui()
    if len(txt) > 20 and _require_pyperclip():
        pyperclip.copy(txt)
        time.sleep(0.1)
        paste_key = "command" if _get_os() == "mac" else "ctrl"
        pyautogui.hotkey(paste_key, "v")
        return f"Smart-typed (clipboard): {txt[:60]}{'…' if len(txt) > 60 else ''}"

    pyautogui.typewrite(txt, interval=0.03)
    return f"Smart-typed: {txt[:60]}{'…' if len(txt) > 60 else ''}"


def _notify_cursor(x: int | None, y: int | None, label: str, duration_ms: int = 240) -> None:
    try:
        from actions.skydive_control import show_cursor_at
        from core.skydive import get_cursor_pos

        if x is None or y is None:
            pos = get_cursor_pos()
            if pos is None:
                return
            x, y = pos
        show_cursor_at(int(x), int(y), label=label, color="green", duration_ms=duration_ms)
    except Exception:
        pass


def _skydive_guard_begin() -> None:
    try:
        from actions.skydive_control import get_controller
        get_controller().begin_ai_action(settle_s=0.7)
    except Exception:
        pass


def _skydive_guard_end(pos: tuple[int, int] | None = None) -> None:
    try:
        from core import screenact
        from actions.skydive_control import get_controller
        from core.skydive import get_cursor_pos
        # Always anchor physical override tracking at the actual current Windows pointer
        # position (after any PRESERVE_PERSONAL_CURSOR restore) so restoring the user's
        # pointer never triggers a false 'mouse_override' pause.
        hw_pos = get_cursor_pos() if getattr(screenact, "PRESERVE_PERSONAL_CURSOR", False) else None
        final_pos = hw_pos if hw_pos is not None else (pos if pos is not None else get_cursor_pos())
        get_controller().end_ai_action(cursor_pos=final_pos)
    except Exception:
        pass


def _convert_coords(
    fx: float,
    fy: float,
    *,
    coord_space: str = "",
    monitor_index: int | None = None,
    frame_size: tuple[int, int] | None = None,
) -> tuple[int, int]:
    cs = str(coord_space or "").strip().lower()
    if cs in ("normalized", "image") or frame_size is not None:
        from core.skydive import normalized_to_logical
        lx, ly, _, _ = normalized_to_logical(
            fx,
            fy,
            coord_space=cs or "image",
            monitor_index=monitor_index,
            frame_size=frame_size,
        )
        return lx, ly
    return int(round(fx)), int(round(fy))


_DISMISS_ALIASES: tuple[str, ...] = (
    "Cancel", "Close", "Dismiss", "No thanks", "Not now", "Skip", "Got it", "✕", "×",
)


def _find_dismiss_target(view, *, extra_labels: tuple[str, ...] = ()):
    """Find a safe close/cancel/dismiss control in a ScreenView."""
    if view is None:
        return None
    seen: set[str] = set()
    labels: list[str] = []
    for raw in (*extra_labels, *_DISMISS_ALIASES):
        low = str(raw or "").strip().lower()
        if low and low not in seen:
            seen.add(low)
            labels.append(str(raw).strip())
    for roles in (("button", "menuitem", "hyperlink"), ()):
        for cand in labels:
            matches = view.find(text=cand, roles=roles, limit=2) if roles else view.find(text=cand, limit=2)
            for m in matches:
                if not getattr(m, "protected", False):
                    return m
    return None


def _resolve_target(params: dict, *, prefer_roles: tuple[str, ...] = ()) -> tuple[tuple[int, int] | None, Any]:
    """Resolve logical desktop `(x, y)` and optional UIA/OCR `Element` from params."""
    x = params.get("x")
    y = params.get("y")
    cs = str(params.get("coord_space") or "").strip().lower()
    mon_idx = int(params["monitor_index"]) if params.get("monitor_index") is not None else None
    fw = params.get("frame_width")
    fh = params.get("frame_height")
    frame_size = (int(fw), int(fh)) if (fw and fh) else None
    if x is not None and y is not None:
        return _convert_coords(
            float(x),
            float(y),
            coord_space=cs,
            monitor_index=mon_idx,
            frame_size=frame_size,
        ), None

    label = str(params.get("target_text") or params.get("description") or "").strip()
    if not label:
        return None, None
    try:
        from core import screenview
        view = screenview.look(budget_s=1.0, allow_ocr=False)
        if view is not None:
            if prefer_roles:
                matches_pref = view.find(text=label, roles=prefer_roles, limit=1)
                if matches_pref:
                    return matches_pref[0].center, matches_pref[0]
            matches = view.find(text=label, limit=1)
            if matches:
                return matches[0].center, matches[0]
        try:
            view2 = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
        except TypeError:
            view2 = screenview.look(budget_s=1.2, allow_ocr=True)
        if view2 is not None:
            if prefer_roles:
                matches_pref2 = view2.find(text=label, roles=prefer_roles, limit=1)
                if matches_pref2:
                    return matches_pref2[0].center, matches_pref2[0]
            matches2 = view2.find(text=label, limit=1)
            if matches2:
                return matches2[0].center, matches2[0]
        if label.lower() in {"cancel", "close", "dismiss", "skip", "no thanks", "not now", "got it"}:
            syn = _find_dismiss_target(view2 or view, extra_labels=(label,))
            if syn is not None:
                return syn.center, syn
    except Exception:
        pass
    return _screen_find(label), None


def _resolve_target_point(params: dict) -> tuple[int, int] | None:
    """Resolve logical desktop `(x, y)` from explicit coords, `coord_space`, or `target_text`/`description`."""
    pt, _el = _resolve_target(params)
    return pt


def _resolve_drag_endpoints(params: dict) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Resolve `(start_pt, end_pt)` across `(x1,y1,x2,y2)`, `(x,y,end_x,end_y)`, and `target_text`/`end_text`."""
    cs = str(params.get("coord_space") or "").strip().lower()
    mon_idx = int(params["monitor_index"]) if params.get("monitor_index") is not None else None
    fw = params.get("frame_width")
    fh = params.get("frame_height")
    frame_size = (int(fw), int(fh)) if (fw and fh) else None

    sx, sy = params.get("x1"), params.get("y1")
    if sx is None or sy is None:
        sx, sy = params.get("x"), params.get("y")
    ex, ey = params.get("x2"), params.get("y2")
    if ex is None or ey is None:
        ex, ey = params.get("end_x"), params.get("end_y")

    start_pt = (
        _convert_coords(float(sx), float(sy), coord_space=cs, monitor_index=mon_idx, frame_size=frame_size)
        if (sx is not None and sy is not None)
        else _resolve_target({"target_text": params.get("start_text") or params.get("target_text"), "description": params.get("description")})[0]
    )
    end_pt = (
        _convert_coords(float(ex), float(ey), coord_space=cs, monitor_index=mon_idx, frame_size=frame_size)
        if (ex is not None and ey is not None)
        else _resolve_target({"target_text": params.get("end_text") or ""})[0]
    )
    return start_pt, end_pt


def _click(x=None, y=None, button: str = "left", clicks: int = 1, target_label: str = "", target_el=None) -> str:
    from core import action_logger

    if x is not None and y is not None:
        ix, iy = int(x), int(y)
        _notify_cursor(ix, iy, target_label or f"{'double ' if clicks == 2 else ''}{button} click")
        _skydive_guard_begin()
        res = None
        try:
            from core import screenact
            if screenact.available()[0]:
                orig = f"uia:{getattr(target_el, 'role', '')}" if (target_el is not None and getattr(target_el, "role", "")) else "vision"
                click_tgt = screenact.Point(
                    ix,
                    iy,
                    origin=orig,
                    label=target_label or "click",
                    protected=bool(getattr(target_el, "protected", False)),
                    enabled=bool(getattr(target_el, "enabled", True)),
                    role=str(getattr(target_el, "role", "") or ""),
                )
                res = screenact.click(
                    click_tgt,
                    button=button,
                    clicks=clicks,
                )
                ap = getattr(res, "actual_point", None) or (ix, iy)
                action_logger.log_action(
                    "double_click" if clicks == 2 else ("right_click" if button == "right" else "click"),
                    x=ap[0],
                    y=ap[1],
                    rect=getattr(target_el, "rect", None),
                    origin=getattr(res, "origin", "vision") or "vision",
                    target=target_label,
                    button=button,
                    ok=bool(res.ok),
                    verified=getattr(res, "verified", None),
                    attempts=int(getattr(res, "attempts", 1) or 1),
                    detail=getattr(res, "verify_detail", "") or getattr(res, "detail", ""),
                    error=getattr(res, "error", ""),
                )
                if res.ok and getattr(res, "verified", None) is False and (getattr(target_el, "name", "") or target_label):
                    # Surface explicit unverified state cleanly when UI did not respond
                    return f"{'Double-c' if clicks == 2 else 'C'}licked ({ix}, {iy}) [{button}] (unverified: {getattr(res, 'verify_detail', 'no_ui_delta')})"
                if res.ok:
                    return f"{'Double-c' if clicks == 2 else 'C'}licked ({ix}, {iy}) [{button}]"
                return outcome.failed("computer_control", res.error or "click failed", point=(ix, iy))
        except Exception as exc:
            return outcome.failed("computer_control", f"click error: {exc}", point=(ix, iy))
        finally:
            _skydive_guard_end((getattr(res, "actual_point", None) or (ix, iy)) if res is not None else (ix, iy))
        _require_pyautogui()
        pyautogui.moveTo(ix, iy, duration=0.10)
        pyautogui.click(ix, iy, button=button, clicks=clicks)
        action_logger.log_action(
            "double_click" if clicks == 2 else ("right_click" if button == "right" else "click"),
            x=ix, y=iy, origin="pyautogui", target=target_label, button=button, ok=True,
        )
        return f"{'Double-c' if clicks == 2 else 'C'}licked ({ix}, {iy}) [{button}]"

    _notify_cursor(None, None, f"{button} click")
    _skydive_guard_begin()
    try:
        from core import screenact
        from core.skydive import get_cursor_pos
        cur_pos = get_cursor_pos()
        if cur_pos is not None and screenact.available()[0]:
            cx, cy = cur_pos
            res = screenact.click(
                screenact.Point(cx, cy, origin="user", label="cursor-click"),
                button=button,
                clicks=clicks,
                move_duration=0.0,
            )
            action_logger.log_action(
                "double_click" if clicks == 2 else ("right_click" if button == "right" else "click"),
                x=cx, y=cy, origin="user", target=target_label, button=button,
                ok=bool(res.ok), verified=getattr(res, "verified", None),
                attempts=int(getattr(res, "attempts", 1) or 1), error=getattr(res, "error", ""),
            )
            if res.ok:
                return f"{'Double-c' if clicks == 2 else 'C'}licked at current position ({cx}, {cy}) [{button}]"
            return outcome.failed("computer_control", res.error or "click failed", point=(cx, cy))
    except Exception as exc:
        return outcome.failed("computer_control", f"click error: {exc}")
    finally:
        _skydive_guard_end()
    _require_pyautogui()
    pyautogui.click(button=button, clicks=clicks)
    return f"Clicked at current position [{button}]"


def _hotkey(*keys) -> str:
    parts = [str(k).strip() for k in keys if str(k).strip()]
    if not parts:
        return outcome.failed("computer_control", "hotkey requires keys")
    chord = "+".join(parts)
    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        if screenact.available()[0]:
            res = screenact.press(chord)
            action_logger.log_action(
                "hotkey", target=chord, origin="keyboard", ok=bool(res.ok),
                verified=res.ok, error=getattr(res, "error", ""), capture_screenshot=False,
            )
            if res.ok:
                return f"Hotkey: {chord}"
            return outcome.failed("computer_control", res.error or f"hotkey failed: {chord}")
    except Exception as exc:
        return outcome.failed("computer_control", f"hotkey error: {exc}")
    finally:
        _skydive_guard_end()
    _require_pyautogui()
    pyautogui.hotkey(*parts)
    return f"Hotkey: {chord}"


def _press(key: str) -> str:
    k = str(key or "").strip()
    if not k:
        return outcome.failed("computer_control", "press requires a key")
    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        if screenact.available()[0]:
            res = screenact.press(k)
            action_logger.log_action(
                "press", target=k, origin="keyboard", ok=bool(res.ok),
                verified=res.ok, error=getattr(res, "error", ""), capture_screenshot=False,
            )
            if res.ok:
                return f"Pressed: {k}"
            return outcome.failed("computer_control", res.error or f"press failed: {k}")
    except Exception as exc:
        return outcome.failed("computer_control", f"press error: {exc}")
    finally:
        _skydive_guard_end()
    _require_pyautogui()
    pyautogui.press(k)
    return f"Pressed: {k}"


def _scroll(direction: str = "down", amount: int = 3) -> str:
    scroll_pt = None
    try:
        from core import app_adapters, screenview
        if not screenview.is_own_pid(screenview.foreground_pid()):
            rect = app_adapters._rect_of_active_window()
            if rect and (rect[2] - rect[0]) > 120 and (rect[3] - rect[1]) > 120:
                scroll_pt = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
    except Exception:
        scroll_pt = None
    _notify_cursor(
        scroll_pt[0] if scroll_pt else None,
        scroll_pt[1] if scroll_pt else None,
        f"Scroll {direction}",
        duration_ms=240,
    )
    amt = max(1, min(50, abs(int(amount))))
    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        from core.skydive import get_cursor_pos
        if screenact.available()[0]:
            tgt = screenact.Point(scroll_pt[0], scroll_pt[1], origin="foreground", label="scroll") if scroll_pt else None
            res = screenact.scroll(direction, amt, target=tgt)
            pos = scroll_pt or get_cursor_pos()
            action_logger.log_action(
                "scroll",
                x=pos[0] if pos else None,
                y=pos[1] if pos else None,
                origin="mouse",
                target=f"{direction} x{amt}",
                ok=bool(res.ok),
                verified=res.ok,
                error=getattr(res, "error", ""),
                capture_screenshot=False,
            )
            if res.ok:
                return f"Scrolled {direction} ×{amt}"
            return outcome.failed("computer_control", res.error or f"scroll {direction} failed")
    except Exception as exc:
        return outcome.failed("computer_control", f"scroll error: {exc}")
    finally:
        _skydive_guard_end(scroll_pt)
    _require_pyautogui()
    vertical = direction in ("up", "down")
    units = amt * 120 if sys.platform == "win32" else amt
    clicks = units if direction in ("up", "right") else -units
    pyautogui.scroll(clicks) if vertical else pyautogui.hscroll(clicks)
    return f"Scrolled {direction} ×{amt}"


def _move(x: int, y: int, duration: float = 0.08) -> str:
    ix, iy = int(x), int(y)
    _notify_cursor(ix, iy, "move", duration_ms=max(80, int(duration * 1000)))
    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        if screenact.available()[0]:
            res = screenact.hover(screenact.Point(ix, iy, origin="vision", label="move"), duration=duration)
            ap = getattr(res, "actual_point", None) or (ix, iy)
            action_logger.log_action(
                "move",
                x=ap[0],
                y=ap[1],
                origin="vision",
                target=f"({ix},{iy})",
                ok=bool(res.ok),
                verified=getattr(res, "verified", None),
                error=getattr(res, "error", ""),
            )
            if res.ok:
                return f"Mouse → ({ix}, {iy})"
            return outcome.failed("computer_control", res.error or "move failed", point=(ix, iy))
    except Exception as exc:
        return outcome.failed("computer_control", f"move error: {exc}", point=(ix, iy))
    finally:
        _skydive_guard_end((ix, iy))
    _require_pyautogui()
    pyautogui.moveTo(ix, iy, duration=duration)
    return f"Mouse → ({ix}, {iy})"


def _drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> str:
    ix1, iy1, ix2, iy2 = int(x1), int(y1), int(x2), int(y2)
    _notify_cursor(ix1, iy1, "drag start", duration_ms=140)
    _notify_cursor(ix2, iy2, "drag", duration_ms=max(140, int(duration * 1000)))
    _skydive_guard_begin()
    try:
        from core import action_logger, screenact
        if screenact.available()[0]:
            res = screenact.drag(
                screenact.Point(ix1, iy1, origin="vision", label="drag-start"),
                screenact.Point(ix2, iy2, origin="vision", label="drag-end"),
                duration=duration,
            )
            action_logger.log_action(
                "drag",
                x=ix1,
                y=iy1,
                end_x=ix2,
                end_y=iy2,
                origin="vision",
                target=f"({ix1},{iy1})->({ix2},{iy2})",
                ok=bool(res.ok),
                verified=res.ok,
                error=getattr(res, "error", ""),
            )
            if res.ok:
                return f"Dragged ({ix1},{iy1}) → ({ix2},{iy2})"
            return outcome.failed("computer_control", res.error or "drag failed", point=(ix2, iy2))
    except Exception as exc:
        return outcome.failed("computer_control", f"drag error: {exc}")
    finally:
        _skydive_guard_end((ix2, iy2))
    _require_pyautogui()
    pyautogui.moveTo(ix1, iy1, duration=0.2)
    pyautogui.dragTo(ix2, iy2, duration=duration, button="left")
    return f"Dragged ({ix1},{iy1}) → ({ix2},{iy2})"


def _clipboard_get() -> str:
    if _require_pyperclip():
        return pyperclip.paste()
    _hotkey("ctrl", "c")
    time.sleep(0.2)
    return "(copied — pyperclip unavailable for read)"


def _clipboard_paste(text: str) -> str:
    if _require_pyperclip():
        pyperclip.copy(text)
        time.sleep(0.08)
        res = _hotkey("ctrl", "v")
        if "status=failed" in str(res):
            return res
        return f"Pasted: {text[:60]}{'…' if len(text) > 60 else ''}"
    return "pyperclip not available"


def _screenshot(save_path: str | None = None) -> str:
    _require_pyautogui()
    path = _safe_screenshot_path(save_path)
    img  = pyautogui.screenshot()
    img.save(str(path))
    return f"Screenshot saved: {path}"


def _clear_field() -> str:
    try:
        from core import screenact

        editable = screenact._focused_is_editable(None) if hasattr(screenact, "_focused_is_editable") else None
        if editable is False:
            return outcome.failed(
                "computer_control",
                "Focused element is not an editable input field; skipped select-all to avoid highlighting the page.",
            )
    except Exception:
        pass
    r1 = _hotkey("ctrl", "a")
    if "status=failed" in str(r1):
        return r1
    time.sleep(0.06)
    r2 = _press("delete")
    if "status=failed" in str(r2):
        return r2
    return "Field cleared"

def _focus_window(title: str) -> str:
    os_name = _get_os()

    if os_name == "windows":
        try:
            want = str(title or "").strip().lower()
            if not want:
                return "focus_window (Windows) failed: empty title"
            from core import appidentity, screenact, screenview
            ms = appidentity.running(want)
            if ms and appidentity.focus(ms[0]):
                return f"Focused window: {title}"
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=False)
            best_hwnd = 0
            best_score = -1
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _visit(hwnd, _lp):
                nonlocal best_hwnd, best_score
                if not user32.IsWindowVisible(hwnd):
                    return True
                ln = user32.GetWindowTextLengthW(hwnd)
                if ln <= 0:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value and screenview.is_own_pid(int(pid.value)):
                    return True
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                tl = (buf.value or "").strip().lower()
                if want == tl:
                    best_hwnd, best_score = int(hwnd), 3
                    return False
                if want in tl and 2 > best_score:
                    best_hwnd, best_score = int(hwnd), 2
                return True

            user32.EnumWindows(WNDENUMPROC(_visit), 0)
            if best_hwnd and screenact.restore_non_self_hwnd(best_hwnd):
                return f"Focused window: {title}"
            return outcome.failed("computer_control", f"no matching window for '{title}'")
        except Exception as e:
            return f"focus_window (Windows) failed: {e}"

    if os_name == "mac":
        script = (
            f'tell application "System Events" to '
            f'set frontmost of (first process whose name contains "{title}") to true'
        )
        try:
            subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except Exception as e:
            return f"focus_window (macOS) failed: {e}"

    if os_name == "linux":
        try:
            result = subprocess.run(
                ["wmctrl", "-a", title],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                time.sleep(0.3)
                return f"Focused window: {title}"
        except FileNotFoundError:
            pass
        try:
            result = subprocess.run(
                ["xdotool", "search", "--name", title, "windowactivate"],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except FileNotFoundError:
            return "focus_window (Linux) requires wmctrl or xdotool"
        except Exception as e:
            return f"focus_window (Linux) failed: {e}"

    return f"focus_window: unknown OS '{os_name}'"

def _close_app(app_name: str, confirmed_index: int | None = None) -> str:
    """Close the application the user named — that one, and never this one.

    THE BUG THIS REPLACES
        `computer_settings.close_app` was two lines:

            if _OS == "Darwin": pyautogui.hotkey("command", "q")
            else:               pyautogui.hotkey("alt", "f4")

        No target. It sent Alt+F4 to whatever window had focus, and while
        somebody is talking to the assistant the window with focus is very
        often the assistant — which is why people reported that asking it to
        close an app closed JARVIS itself. It also returned nothing at all, so
        the model announced a success it had no information about.

        The keystroke is not fixable by aiming it better. "The focused window"
        is the wrong idea: the user named an application, so the application is
        what should be found and asked to close.

    HOW THIS ONE BEHAVES
        * The name is matched against what is actually RUNNING — no list of
          applications, so anything on any machine in any country works.
        * The assistant's own process tree is never a candidate. When the only
          thing matching is the assistant, that is said out loud rather than
          obeyed.
        * Two equally good matches is a question, not a coin toss. Closing the
          wrong window loses somebody's unsaved work.
        * It asks politely — WM_CLOSE on Windows, SIGTERM elsewhere — so an
          application with unsaved changes gets to say so, and it NEVER
          escalates to a kill.
        * It then checks whether the process is gone, and answers `done` only
          if it is.
    """
    app_name = (app_name or "").strip()
    if not app_name:
        return outcome.failed("close_app", "no application name was given")
    if re.search(r"\btabs?\b", app_name, re.I):
        from actions import browser_control
        cleaned = re.sub(r"\b(?:chrome|browser|tabs?|close)\b", " ", app_name, flags=re.I).strip()
        return browser_control.browser_control({"action": "close_tab", "target": cleaned or "current", "browser": "chrome"})

    if not appidentity._PSUTIL:
        return outcome.failed(
            "close_app",
            "psutil is not installed, so running applications cannot be found "
            "- run: pip install psutil",
            app=app_name,
        )

    matches = appidentity.running(app_name)

    if not matches:
        # Nothing, or nothing that is not us. Telling those two apart matters:
        # "it is not running" and "the only thing by that name is me" need
        # completely different sentences.
        including_self = appidentity.running(app_name, include_self=True)
        if any(m.is_self for m in including_self):
            return outcome.failed(
                "close_app",
                "the only thing matching that name is the assistant itself, "
                "and it will not close itself - if the user really wants the "
                "assistant closed they should close its window themselves",
                app=app_name,
            )
        return outcome.failed(
            "close_app",
            "no running application matches that name - it may already be "
            "closed, or be running under a different name",
            app=app_name,
        )

    # Group by process NAME, because twenty `opera.exe` are one application
    # with nineteen helpers, not twenty applications — and closing "Opera"
    # means all of them. `matches` is already best-first, so insertion order
    # here ranks the groups.
    by_name: dict[str, list] = {}
    for match in matches:
        by_name.setdefault(match.label, []).append(match)

    ranked = list(by_name.items())          # [(name, [matches...]), ...]
    target_name, group = ranked[0]

    # Two DIFFERENT applications that answer equally well is a question, not a
    # coin toss. Only when they tie: "discord" beating "discordcanary" on an
    # exact match is a clear winner and interrupting the user to confirm it
    # would be the assistant refusing to do an unambiguous thing.
    if len(ranked) > 1 and not confirmed_index:
        best_score = group[0].score
        tied = [name for name, ms in ranked if ms[0].score == best_score]
        if len(tied) > 1:
            return outcome.ask(
                "close_app",
                f"more than one application matches '{app_name}' equally well: "
                f"{', '.join(tied[:4])} - which one should be closed?",
                app=app_name, candidates=len(tied),
            )
        print(f"[ComputerControl] close_app: '{app_name}' -> {target_name} "
              f"(also matched: {', '.join(n for n, _ in ranked[1:5])})")

    # Prefer closing windowed processes first so multi-process apps (Chrome/Edge/VS Code)
    # shut down all child renderers/workers cleanly via WM_CLOSE instead of sequentially
    # waiting 6s per background GPU/crashpad helper process.
    windowed = [m for m in group if getattr(m, "titles", None)]
    targets = windowed if windowed else group

    closed, still_open, reason = 0, 0, ""
    for match in targets:
        gone, detail = appidentity.request_close(match, spoken=app_name)
        if gone:
            closed += 1
        else:
            still_open += 1
            reason = reason or detail

    if windowed and closed and not still_open:
        return outcome.done(
            "close_app", app=app_name, closed=target_name,
            processes=closed, verified=True,
        )

    if closed and not still_open:
        return outcome.done(
            "close_app", app=app_name, closed=target_name,
            processes=closed, verified=True,
        )

    if closed and still_open:
        # Partly gone. Common and benign for multi-process applications: the
        # window is shut and a background helper is taking its time. Said as
        # `unverified` because that is exactly what it is.
        return outcome.unverified(
            "close_app",
            f"{closed} of {closed + still_open} processes closed; the rest are "
            f"still running - {reason}",
            app=app_name, closed=target_name,
        )

    return outcome.failed(
        "close_app", reason or "the application did not close",
        app=app_name, matched=target_name,
    )


def _screen_find(description: str) -> tuple[int, int] | None:
    api_key = _get_api_key()
    if not api_key:
        print("[ComputerControl] ⚠️ No API key for screen_find")
        return None

    try:
        from google import genai
        from google.genai import types as gtypes

        _require_pyautogui()
        w, h  = pyautogui.size()
        img   = pyautogui.screenshot()
        buf   = io.BytesIO()
        img.save(buf, format="PNG")
        image_bytes = buf.getvalue()

        prompt = (
            f"This is a screenshot of a {w}×{h} pixel screen. "
            f"Locate the UI element described as: '{description}'. "
            f"Reply with ONLY the center coordinates as: x,y "
            f"If the element is not visible, reply: NOT_FOUND"
        )

        from core import gemini
        response = gemini.call(
            [gtypes.Part.from_bytes(data=image_bytes, mime_type="image/png"), prompt],
            tier=gemini.FAST, timeout_ms=20_000,
        )
        if response is None:
            return None

        text = (response.text or "").strip()
        if "NOT_FOUND" in text.upper():
            return None

        match = re.search(r"(\d+)\s*,\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))

    except Exception as e:
        print(f"[ComputerControl] ⚠️ screen_find failed: {e}")

    return None

def computer_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """
    Dispatch table for all computer control actions.

    parameters keys (all optional unless noted):
      action        : (required) one of the actions listed below
      text          : text to type or paste
      x, y          : screen coordinates
      button        : 'left' | 'right' (default: left)
      keys          : hotkey string, e.g. 'ctrl+c'
      key           : single key name, e.g. 'enter'
      direction     : 'up' | 'down' | 'left' | 'right'
      amount        : scroll amount (default: 3)
      seconds       : wait duration
      title         : window title fragment for focus_window
      description   : natural-language element description for screen_find/click
      type          : data type for random_data
      field         : memory field name for user_data
      clear_first   : bool, clear field before typing (default: true)
      path          : save path for screenshot (must be inside home dir)

    Actions:
      type          — type text at cursor
      smart_type    — clear field + type (clipboard-backed)
      click         — left click
      double_click  — double left click
      right_click   — right click
      move          — move mouse
      drag          — click-drag between two points
      hotkey        — key combination
      press         — single key
      scroll        — scroll the wheel
      copy          — read clipboard
      paste         — write + paste clipboard
      screenshot    — capture screen (safe path only)
      wait          — sleep N seconds
      clear_field   — select-all + delete
      focus_window  — bring window to foreground
      screen_find   — AI element finder (returns x,y)
      screen_click  — AI element finder + click
      random_data   — generate fake form data
      user_data     — pull real data from memory
    """
    params = parameters or {}
    action = params.get("action", "").lower().strip()

    if not action:
        return "No action specified for computer_control."

    if player:
        # Terminal, not the HUD: the activity log is for the conversation and
        # for problems, not a receipt for every keystroke. See
        # core/outcome.is_problem().
        print(f"[ComputerControl] {action}")

    print(f"[ComputerControl] ▶ {action}  {params}")

    try:
        from core import confirm
        from core.skydive_safety import assess_action

        if action == "type":
            tgt, err = _ensure_keyboard_target(params)
            if err:
                return outcome.failed("computer_control", err)
            lbl = str(params.get("target_text") or params.get("description") or "").strip()
            verdict = assess_action("type", params, element=(tgt if hasattr(tgt, "protected") else None), target_text=lbl, label=lbl)
            if verdict.decision == "deny":
                return outcome.failed("computer_control", verdict.reason, safety_decision="deny", protected=verdict.category == "protected_field")
            if verdict.decision == "confirm":
                return confirm.request("cc_type", "CONFIRM TYPE", verdict.reason, lambda: _type(params.get("text", ""), target=tgt, clear_first=bool(params.get("clear_first", False))))
            return _type(params.get("text", ""), target=tgt, clear_first=bool(params.get("clear_first", False)))

        if action == "smart_type":
            tgt, err = _ensure_keyboard_target(params)
            if err:
                return outcome.failed("computer_control", err)
            lbl = str(params.get("target_text") or params.get("description") or "").strip()
            verdict = assess_action("type", params, element=(tgt if hasattr(tgt, "protected") else None), target_text=lbl, label=lbl)
            if verdict.decision == "deny":
                return outcome.failed("computer_control", verdict.reason, safety_decision="deny", protected=verdict.category == "protected_field")
            if verdict.decision == "confirm":
                return confirm.request("cc_smart_type", "CONFIRM TYPE", verdict.reason, lambda: _smart_type(params.get("text", ""), clear_first=params.get("clear_first", True), target=tgt))
            return _smart_type(
                params.get("text", ""),
                clear_first=params.get("clear_first", True),
                target=tgt,
            )

        if action in ("click", "left_click", "double_click", "right_click"):
            pt, target_el = _resolve_target(params)
            btn = "right" if action == "right_click" else str(params.get("button") or "left")
            clks = 2 if action == "double_click" else 1
            lbl = str(params.get("target_text") or params.get("description") or params.get("label") or (target_el.name if target_el is not None else "") or "").strip()
            if (params.get("target_text") or params.get("description")) and pt is None:
                return outcome.failed("computer_control", f"Element not found on screen: '{lbl}'")
            verdict = assess_action(action, params, element=target_el, target_text=lbl, label=lbl)
            if verdict.decision == "deny":
                return outcome.failed("computer_control", verdict.reason, safety_decision="deny")
            if verdict.decision == "confirm" or params.get("confirm_required"):
                return confirm.request(
                    f"cc_{action}",
                    f"CONFIRM {action.upper()}",
                    verdict.reason or f"Allow {action} on '{lbl or pt}'?",
                    lambda: _click(pt[0] if pt is not None else None, pt[1] if pt is not None else None, btn, clks, target_label=lbl, target_el=target_el),
                )
            return _click(
                pt[0] if pt is not None else None,
                pt[1] if pt is not None else None,
                btn,
                clks,
                target_label=lbl,
                target_el=target_el,
            )

        if action == "move":
            pt, _el = _resolve_target(params)
            if pt is None:
                return outcome.failed("computer_control", "move requires x/y or target_text/description")
            return _move(pt[0], pt[1])

        if action == "drag":
            sp, ep = _resolve_drag_endpoints(params)
            if sp is None or ep is None:
                return outcome.failed("computer_control", "drag requires start (x1/y1 or x/y or target_text) and end (x2/y2 or end_x/end_y or end_text)")
            return _drag(sp[0], sp[1], ep[0], ep[1], duration=float(params.get("duration") or 0.5))

        if action == "hotkey":
            _ensure_keyboard_target({"app_name": params.get("app_name"), "title": params.get("title")})
            raw = params.get("keys", "")
            if isinstance(raw, str):
                raw_s = raw.strip()
                if raw_s == "+":
                    keys = ["plus"]
                else:
                    keys = [k.strip() for k in raw_s.split("+") if k.strip()]
                    if raw_s.endswith("+") and keys:
                        keys.append("plus")
            else:
                keys = [str(k).strip() for k in (raw or []) if str(k).strip()]
            chord = "+".join(k for k in keys if k)
            verdict = assess_action("press", {"keys": chord, **params}, label=chord)
            if verdict.decision == "deny":
                return outcome.failed("computer_control", verdict.reason, safety_decision="deny")
            if verdict.decision == "confirm":
                return confirm.request("cc_hotkey", f"CONFIRM HOTKEY {chord.upper()}", verdict.reason, lambda: _hotkey(*keys))
            return _hotkey(*keys)

        if action == "press":
            _ensure_keyboard_target({"app_name": params.get("app_name"), "title": params.get("title")})
            k = str(params.get("key") or params.get("keys") or "enter").strip()
            verdict = assess_action("press", {"keys": k, **params}, label=k)
            if verdict.decision == "deny":
                return outcome.failed("computer_control", verdict.reason, safety_decision="deny")
            if verdict.decision == "confirm":
                return confirm.request("cc_press", f"CONFIRM KEY {k.upper()}", verdict.reason, lambda: _press(k))
            return _press(k)

        if action == "scroll":
            return _scroll(
                direction=params.get("direction", "down"),
                amount=int(params.get("amount", 3)),
            )

        if action == "read_selection":
            from core import screenact
            from core.skydive_safety import wrap_untrusted_screen_text
            if screenact._self_has_keyboard():
                _focus_previous_non_self_window()
            prev_clip = None
            has_clip = False
            if _require_pyperclip():
                try:
                    prev_clip = pyperclip.paste()
                    has_clip = True
                    pyperclip.copy("")
                except Exception:
                    prev_clip = None
            _press("ctrl+c")
            time.sleep(0.10)
            copied = ""
            if _require_pyperclip():
                try:
                    copied = str(pyperclip.paste() or "")
                except Exception:
                    copied = ""
                if has_clip and prev_clip is not None:
                    try:
                        pyperclip.copy(prev_clip)
                    except Exception:
                        pass
            if not copied.strip():
                return outcome.failed("computer_control", "No highlighted text was captured from selection.")
            return outcome.done(
                "computer_control",
                action="read_selection",
                chars=len(copied),
                data=wrap_untrusted_screen_text(copied[:4000], "selection"),
            )

        if action == "copy":
            _ensure_keyboard_target({"app_name": params.get("app_name"), "title": params.get("title")})
            return _clipboard_get()

        if action == "paste":
            _ensure_keyboard_target({"app_name": params.get("app_name"), "title": params.get("title")})
            return _clipboard_paste(params.get("text", ""))

        if action == "screenshot":
            return _screenshot(params.get("path"))

        if action == "screen_find":
            coords = _screen_find(params.get("description", ""))
            return f"{coords[0]},{coords[1]}" if coords else "NOT_FOUND"

        if action == "screen_click":
            desc   = params.get("description", "")
            verdict = assess_action("click", params, target_text=desc, label=desc)
            if verdict.decision == "confirm":
                def _conf_sc():
                    c = _screen_find(desc)
                    if not c:
                        return outcome.failed("computer_control", f"Element not found on screen: '{desc}'")
                    return _click(x=c[0], y=c[1], target_label=desc)
                return confirm.request("cc_screen_click", "CONFIRM CLICK", verdict.reason, _conf_sc)
            coords = _screen_find(desc)
            if coords:
                time.sleep(0.2)
                clk_res = _click(x=coords[0], y=coords[1], target_label=desc)
                if "status=failed" in str(clk_res):
                    return clk_res
                return f"Clicked '{desc}' at {coords}"
            return outcome.failed("computer_control", f"Element not found on screen: '{desc}'")

        if action == "wait":
            secs = float(params.get("seconds", 1.0))
            secs = min(secs, 30.0)
            time.sleep(secs)
            return f"Waited {secs}s"

        if action == "clear_field":
            return _clear_field()

        if action == "focus_window":
            return _focus_window(params.get("title", ""))

        if action in ("search_app", "app_search", "find_in_app"):
            query = str(params.get("text") or params.get("query") or params.get("target_text") or "").strip()
            app_name = str(params.get("app_name") or "").strip()
            submit = bool(params.get("submit", True))
            if not query:
                return outcome.failed("computer_control", "search_app requires text/query")
            from core import app_adapters
            res = app_adapters.search_in_app(
                query=query,
                app_name=app_name,
                submit=submit,
                clear_first=bool(params.get("clear_first", True)),
            )
            if res.get("ok"):
                return outcome.done(
                    "computer_control",
                    action="search_app",
                    app=res.get("app", app_name or "active"),
                    query=query,
                    method=res.get("method", "uia"),
                    verified=True,
                )
            return outcome.failed("computer_control", res.get("error") or f"search_app failed in {app_name or 'active app'}")

        if action in ("cancel", "dismiss", "close_popup"):
            hint = str(params.get("target_text") or params.get("description") or "").strip()
            el = None
            try:
                from core import screenview
                view = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
                el = _find_dismiss_target(view, extra_labels=(hint,) if hint else ())
            except Exception:
                el = None
            if el is not None:
                lbl = str(getattr(el, "name", "") or hint or "Close").strip()
                res = _click(el.center[0], el.center[1], "left", 1, target_label=lbl, target_el=el)
                if not str(res).startswith("status=failed "):
                    return outcome.done("computer_control", action=action, method="click", target=lbl, detail=res)
            esc_res = _press("esc")
            if not str(esc_res).startswith("status=failed "):
                return outcome.done("computer_control", action=action, method="esc", detail=esc_res)
            return esc_res

        if action in ("close_app", "close_application", "quit_app"):
            return _close_app(
                params.get("app_name") or params.get("text") or "",
                confirmed_index=params.get("confirmed"),
            )

        if action == "random_data":
            dt     = params.get("type", "name")
            result = _random_data(dt)
            print(f"[ComputerControl] 🎲 random {dt} → {result}")
            return result

        if action == "user_data":
            field   = params.get("field", "name")
            profile = _user_profile()
            value   = profile.get(field, "")
            if not value:
                value = _random_data(field)
                print(f"[ComputerControl] ⚠️ No '{field}' in memory, using random: {value}")
            return value

        return f"Unknown action: '{action}'"

    except Exception as e:
        print(f"[ComputerControl] ❌ {action}: {e}")
        return f"computer_control '{action}' failed: {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "computer_control",
    "description": (
        "Direct always-available computer control: click, double_click, right_click, "
        "move, drag, scroll, type, smart_type, press, hotkey, search_app (search inside "
        "WhatsApp, Spotify, Explorer, VS Code, Settings, or any desktop app), dismiss/cancel popups, "
        "screenshots, UI element lookup, and CLOSE an application. Always works even when Skydive HUD is OFF, "
        "and visibly displays JARVIS's cursor. Typing sends exact Unicode text "
        "(including newlines and symbols) and auto-focuses the target field/app when "
        "passed `target_text`, `x`/`y`, `app_name`, or `title`. "
        "Use action='close_app' with 'app_name' whenever the user asks to "
        "close, quit or exit a program - 'close Spotify', 'quit Chrome'. "
        "Always name the application in 'app_name'; there is no action that "
        "closes 'whatever is in front', because that is usually the assistant. "
        "To OPEN an application use the open_app tool instead. "
        "Read the status the tool returns: 'done' means it was confirmed, "
        "'unverified' means it was requested and could NOT be confirmed - say "
        "so rather than claiming success - and 'ask' means nothing was done "
        "and the question must go to the user first."
    ),
    # Used in place of `description` only when a small model is on a tool
    # budget - Gemini still gets the full text. See providers/schema.py.
    "brief": (
        "Controls the computer: type, click, hotkeys, scroll, screenshots, and close_app to close a named application (put its name in 'app_name'). Use open_app to open one."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "type | smart_type | click | double_click | right_click | drag | hotkey | press | scroll | move | search_app | dismiss | cancel | close_popup | read_selection | copy | paste | screenshot | wait | clear_field | focus_window | close_app | screen_find | screen_click | random_data | user_data"
            },
            "app_name": {
                "type": "STRING",
                "description": (
                    "For close_app: the application to close, named as the "
                    "user said it. Any application running on the machine "
                    "works - there is no fixed list. Never leave this empty."
                )
            },
            "confirmed": {
                "type": "BOOLEAN",
                "description": (
                    "For close_app: set true only after the tool asked which "
                    "application was meant AND the user answered. Pass their "
                    "answer in 'app_name'."
                )
            },
            "text": {
                "type": "STRING",
                "description": "Text to type or paste"
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate"
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate"
            },
            "x1": {
                "type": "NUMBER",
                "description": "Start X coordinate for drag"
            },
            "y1": {
                "type": "NUMBER",
                "description": "Start Y coordinate for drag"
            },
            "x2": {
                "type": "NUMBER",
                "description": "End X coordinate for drag"
            },
            "y2": {
                "type": "NUMBER",
                "description": "End Y coordinate for drag"
            },
            "end_x": {
                "type": "NUMBER",
                "description": "Optional destination X alias for drag"
            },
            "end_y": {
                "type": "NUMBER",
                "description": "Optional destination Y alias for drag"
            },
            "end_text": {
                "type": "STRING",
                "description": "Optional destination UI element text for drag"
            },
            "button": {
                "type": "STRING",
                "description": "Mouse button for click: 'left' | 'right' | 'middle'"
            },
            "keys": {
                "type": "STRING",
                "description": "Key combination e.g. 'ctrl+c'"
            },
            "key": {
                "type": "STRING",
                "description": "Single key e.g. 'enter'"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down | left | right"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount (default: 3)"
            },
            "seconds": {
                "type": "NUMBER",
                "description": "Seconds to wait"
            },
            "title": {
                "type": "STRING",
                "description": "Window title for focus_window"
            },
            "target_text": {
                "type": "STRING",
                "description": "Visible UI button/link/field text for click or move (resolved via UIA/OCR)."
            },
            "coord_space": {
                "type": "STRING",
                "description": "Optional: 'logical' (default pixels) or 'normalized' (0..1000)."
            },
            "description": {
                "type": "STRING",
                "description": "Element description for screen_find/screen_click/click"
            },
            "type": {
                "type": "STRING",
                "description": "Data type for random_data"
            },
            "field": {
                "type": "STRING",
                "description": "Field for user_data: name|email|city"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (defaults: false for type, true for smart_type)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": computer_control,
}
