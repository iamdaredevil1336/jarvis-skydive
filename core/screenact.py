"""
core/screenact.py — the hands. The twin of core/screenview.py, which is the eyes.

THE ONE RULE THIS FILE EXISTS TO ENFORCE
    A click lands on an ELEMENT, not on a coordinate a model made up.

    That sentence is the difference between a screen agent that works and one
    that occasionally buys something. A language model asked "where is the send
    button" answers with two numbers, and those two numbers are a guess made
    from a downscaled picture. When the guess is off by forty pixels it does not
    fail — it clicks whatever is forty pixels away, reports success, and there
    is no undo for a click.

    So the model's job is reduced to naming what it wants. Finding it is
    screenview's job, and it does that from the accessibility tree, which knows
    the exact rectangle. This module then acts on that rectangle. A raw
    coordinate can still be used — the vision fallback has to put one somewhere
    — but it arrives as a Point that must declare where it came from, and every
    result says which it was. Nothing here accepts an anonymous pair of numbers.

WHY PERCEPTION AND ACTUATION ARE SEPARATE FILES BUT THE SAME PAIR
    They share one contract and it is easy to break: every rectangle, every
    click, every drag in this project is in LOGICAL coordinates, the space the
    mouse is driven in, never the physical pixels a screenshot is made of.
    screenview converts on the way out. This file assumes that and converts
    nothing, which is why there is no scale factor anywhere below.

    Keeping them apart is what makes perception free of side effects: look() can
    be called in a loop, in a test, on a timer, and nothing moves.

WHAT IT REFUSES TO DO, AND WHY REFUSING IS THE FEATURE
    * A disabled control. Clicking one does nothing and the agent then believes
      it did something.
    * A control that is off screen. It needs scrolling into view first, and
      clicking where it "would be" hits whatever is actually there.
    * A control with no real area.
    * Typing into a field the operating system marks as secret. Not because a
      label said "password" — labels are in every language and can lie — but
      because the platform itself flagged it. This one is unconditional: there
      is no parameter that turns it off.
    * Anything at all, on a system that does not permit it. Wayland and an
      ungranted macOS both accept synthetic input and silently discard it, so
      here it is an honest failure instead of a click that never happened.

EVERY RESULT IS AN OBSERVATION, NOT AN INTENTION
    An Act says what was attempted, whether it went, and what could be checked.
    `ok` means the input was delivered. It does NOT mean the application did
    what you hoped — nothing at this layer can know that, and pretending
    otherwise is exactly the false success core/outcome.py was built to end.
    Whether the goal advanced is the executor's question, answered by looking
    again.

NO LANGUAGE, ANYWHERE
    Key names are ASCII identifiers from the pyautogui vocabulary plus aliases
    for what people actually say. Modifier names are mapped per platform, so
    "ctrl+s" is Command+S on a Mac without any caller knowing. Text is sent as
    CHARACTERS through each platform's Unicode input, never as key presses,
    because a key-press typist produces what a US keyboard produces and most of
    the world does not use one.
"""
from __future__ import annotations

import math
import os
import platform as _platform
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from core.lazyimport import LazyModule, installed
from core.screenview import Element

_HAS_PYAUTOGUI = installed("pyautogui")
_HAS_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module: Any) -> None:
    # Slamming the mouse into the top-left corner aborts whatever is running.
    # It is the only stop control that needs no software to be listening, which
    # makes it the only one that still works when everything else is wedged.
    module.FAILSAFE = True
    # Settling is this module's job and it does it deliberately, per action.
    # A blanket pause would be paid by every keystroke of a long paste.
    module.PAUSE = 0.0


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")


# ---------------------------------------------------------------------------
# Timing.
#
# These are small on purpose. The executor waits for the SCREEN to settle after
# an action, which is a measurement; these are only the millisecond-scale
# waits that the input stack itself needs, and making them generous here would
# be paying twice.
# ---------------------------------------------------------------------------
MOVE_S = 0.06          # crisp fast pointer travel (green overlay animates smoothly in parallel)
HOVER_S = 0.015        # brief hover dwell so WinUI3/WebView2 register pointer entry
AFTER_CLICK_S = 0.025
AFTER_KEY_S = 0.02
CLIPBOARD_S = 0.07     # the clipboard is asynchronous on every platform
ASCII_INTERVAL = 0.012
SKYDIVE_INPUT_TAG = 0x4D4C5638  # 'MLV8' — marks synthetic AI inputs so low-level hooks ignore them
# When True, click/scroll/type restore the user's personal hardware pointer immediately
# after AI actuation while Skydive's glowing green AI cursor stays at the target.
PRESERVE_PERSONAL_CURSOR = True


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Point:
    """A bare coordinate, and a statement of where it came from.

    `origin` is not decoration. When something clicks the wrong thing, the
    first question is whether the coordinate was read from the accessibility
    tree or guessed by a model, and a log that cannot answer that is a log that
    cannot be debugged. It also lets a caller apply a stricter policy to
    guessed points than to known ones without inspecting types.

    Accepted origins:
        "element"   the centre of a real control (built by from_element)
        "vision"    a model looked at a marked-up screenshot and chose a box
        "user"      a person pointed at it
        "relative"  computed from another element, e.g. a drag destination
    """

    x: int
    y: int
    origin: str = "vision"
    label: str = ""
    protected: bool = False
    enabled: bool = True
    role: str = ""

    @staticmethod
    def from_element(el: Element) -> "Point":
        cx, cy = el.center
        return Point(
            cx,
            cy,
            origin="element",
            label=el.label,
            protected=bool(getattr(el, "protected", False)),
            enabled=bool(getattr(el, "enabled", True)),
            role=str(getattr(el, "role", "") or ""),
        )


Target = Union[Element, Point]


@dataclass
class Act:
    """What happened when we tried.

    Deliberately shaped like core/outcome.py's vocabulary without importing it:
    this layer reports facts, and the tool that called it turns those into the
    done / unverified / failed line the model reads. Two translations of the
    same event would be one too many.
    """

    ok: bool
    action: str
    detail: str = ""
    error: str = ""
    target: str = ""          # what we aimed at, in the screen's own language
    origin: str = ""          # where the coordinate came from
    point: tuple[int, int] = (0, 0)
    warnings: list[str] = field(default_factory=list)
    actual_point: tuple[int, int] | None = None
    verified: Optional[bool] = None
    attempts: int = 1
    verify_detail: str = ""
    screenshot_path: str = ""

    def __bool__(self) -> bool:
        return self.ok

    def __str__(self) -> str:
        head = self.action if self.ok else f"{self.action} FAILED"
        bits = [head]
        if self.target:
            bits.append(repr(self.target[:48]))
        if self.detail:
            bits.append(self.detail)
        if self.error:
            bits.append(f"({self.error})")
        if self.warnings:
            bits.append("warn: " + "; ".join(self.warnings))
        return " ".join(bits)


def _fail(action: str, error: str, **kw) -> Act:
    return Act(ok=False, action=action, error=error, **kw)


# ---------------------------------------------------------------------------
# Can this machine be driven at all?
#
# Asked once and cached. platform_support.detect() reads the environment and
# the OS, neither of which changes inside a session, and asking it before every
# keystroke would put a filesystem probe in the input path.
# ---------------------------------------------------------------------------
_support: Any = None
_support_lock = threading.Lock()


def _permitted() -> tuple[bool, str]:
    """(may we drive input, why not). Never raises."""
    global _support
    with _support_lock:
        if _support is None:
            try:
                from core import platform_support
                _support = platform_support.detect()
            except Exception:
                _support = False        # sentinel: could not tell, assume yes
    if _support is False or _support is None:
        return True, ""
    if getattr(_support, "can_control_input", True):
        return True, ""
    notes = "; ".join(getattr(_support, "notes", []) or [])
    return False, (notes or "this session does not permit programs to drive "
                            "the keyboard and mouse")


def available() -> tuple[bool, str]:
    """Is actuation possible here at all? ((True, "") when it is.)"""
    if _OS == "windows":
        try:
            from core.platform_support import ensure_dpi_awareness
            ensure_dpi_awareness()
        except Exception:
            pass
    if not _HAS_PYAUTOGUI:
        return False, "pyautogui is not installed. Run: pip install pyautogui"
    return _permitted()


# ---------------------------------------------------------------------------
# Aiming
# ---------------------------------------------------------------------------
def _screen_size() -> tuple[int, int]:
    try:
        w, h = pyautogui.size()
        return int(w), int(h)
    except Exception:
        return 0, 0


def _on_screen(x: int, y: int) -> bool:
    """Is this point on ANY monitor?

    The primary monitor alone was the old test, so every control on a second
    screen was refused as "outside the visible screen" — a whole display the
    agent could see in a window list and never touch.
    """
    try:
        from core import screenview
        rect = screenview.virtual_rect()
        left, top = int(rect["left"]), int(rect["top"])
        width, height = int(rect["width"]), int(rect["height"])
    except Exception:
        left, top = 0, 0
        width, height = _screen_size()
    if not (width and height):
        return True               # nobody could say; the OS clamps anyway
    return left <= x < left + width and top <= y < top + height


# ---------------------------------------------------------------------------
# The assistant's own windows are never a target
#
# The agent's HUD sits on the same desktop it works on, shows the goal and a log
# of every step, and is very often the window in front when a task starts. A
# click that lands on it, or keystrokes delivered while it has the keyboard, do
# something to the assistant instead of to the task — and a vision model shown
# the HUD is shown exactly the words it is looking for. So these two checks run
# before input is delivered, on every platform, and refuse rather than warn.
# ---------------------------------------------------------------------------
SELF_POINT = ("that spot is on the assistant's own window; bring the program "
              "the task is in to the front first")
SELF_FOCUS = ("the assistant's own window has the keyboard, so keys would go to "
              "the assistant; bring the program the task is in to the front "
              "first")


def _lands_on_self(x: int, y: int) -> bool:
    try:
        from core import screenview
        pid = screenview.window_pid_at(int(x), int(y))
        return bool(pid) and screenview.is_own_pid(pid)
    except Exception:
        return False


def _self_has_keyboard() -> bool:
    try:
        from core import screenview
        pid = screenview.foreground_pid()
        return bool(pid) and screenview.is_own_pid(pid)
    except Exception:
        return False


def _resolve(target: Target, action: str, *, for_typing: bool = False
             ) -> tuple[Optional[Point], Optional[Act]]:
    """A target to a point, or a refusal that says exactly what was wrong.

    Every guard here answers a failure that has actually been seen in screen
    agents, and each one is cheap: none of them costs a model call, a
    screenshot or a round trip.
    """
    if isinstance(target, Point):
        if not getattr(target, "enabled", True):
            return None, _fail(
                action,
                "that control is disabled, so clicking it would do nothing",
                target=target.label, origin=target.origin,
            )
        if for_typing and getattr(target, "protected", False):
            return None, _fail(
                action,
                "that is a password or other secret field; the user has to type "
                "in it themselves",
                target=target.label, origin=target.origin,
            )
        # A bare point has already skipped every check an element allows, which
        # is precisely why its origin is recorded and surfaced.
        if not _on_screen(target.x, target.y):
            return None, _fail(action, "that point is off the screen",
                               origin=target.origin, point=(target.x, target.y))
        return target, None

    el = target
    if el.width < 2 or el.height < 2:
        return None, _fail(action, "that control has no clickable area",
                           target=el.label, origin="element")

    if not el.enabled:
        return None, _fail(
            action,
            "that control is disabled, so clicking it would do nothing",
            target=el.label, origin="element")

    if for_typing and el.protected:
        # The one refusal with no override. See the module docstring.
        return None, _fail(
            action,
            "that is a password or other secret field; the user has to type "
            "in it themselves",
            target=el.label, origin="element")

    cx, cy = el.center
    if not _on_screen(cx, cy):
        return None, _fail(
            action,
            "that control is outside the visible screen; scroll it into view "
            "first",
            target=el.label, origin="element", point=(cx, cy))

    return Point.from_element(el), None


# A control this large is a container wearing a control's role: a page body, a
# canvas, an editor surface. Its centre is the middle of the screen and clicking
# there hits whatever happens to be under it. The aim is reported as imprecise
# rather than refused, because a maximised text editor really is one big field
# and clicking it to focus is a legitimate thing to want.
OVERSIZED_FRACTION = 0.6


def _aim_warnings(target: Target) -> list[str]:
    if not isinstance(target, Element):
        return []
    width, height = _screen_size()
    if not (width and height):
        return []
    if target.area >= OVERSIZED_FRACTION * width * height:
        return ["that control covers most of the screen, so its centre is not "
                "a precise place to click"]
    return []


def _occluding_process(point: Point) -> str:
    """The process owning whatever is actually at this point, when the platform
    will say cheaply. Empty string when it will not.

    A BEST EFFORT ON PURPOSE
        A control can be perfectly real, enabled and on screen and still be
        underneath something — a notification, a dropdown, a dialog that opened
        between the look and the click. Windows will name the window at a point
        for the cost of one call, which is worth taking.

        It is reported, never enforced. The check has false positives of its
        own (layered windows, a click-through overlay), and refusing to act on
        one would trade a rare misclick for a common refusal. The executor sees
        the warning next to the outcome and decides.
    """
    try:
        from core import screenview
        pid = screenview.window_pid_at(int(point.x), int(point.y))
        if not pid:
            return ""
        import psutil
        return str(psutil.Process(int(pid)).name() or "")
    except Exception:
        return ""


def _move_to(point: Point, duration: Optional[float] = None) -> None:
    dur = MOVE_S if duration is None else max(0.0, float(duration))
    if _OS == "windows" and _move_windows(point.x, point.y, duration=dur):
        if HOVER_S:
            time.sleep(HOVER_S)
        return
    pyautogui.moveTo(point.x, point.y, duration=dur)
    if HOVER_S:
        time.sleep(HOVER_S)


# ---------------------------------------------------------------------------
# Pointer
# ---------------------------------------------------------------------------
def _win_root_hwnd_at(x: int, y: int) -> int:
    """Return top-level root HWND under desktop point ``(x, y)`` (0 on failure)."""
    if _OS != "windows":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not hwnd:
            return 0
        root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
        return int(root or hwnd or 0)
    except Exception:
        return 0


def _win_fg_state() -> tuple[int, str]:
    if _OS != "windows":
        return 0, ""
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        fg = int(user32.GetForegroundWindow() or 0)
        if not fg:
            return 0, ""
        ln = int(user32.GetWindowTextLengthW(fg) or 0)
        if ln <= 0:
            return fg, ""
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(fg, buf, ln + 1)
        return fg, buf.value or ""
    except Exception:
        return 0, ""


def _win_focus_hwnd(hwnd: int) -> bool:
    if _OS != "windows" or not hwnd:
        return False
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if user32.SetForegroundWindow(hwnd):
            time.sleep(0.06)
            return True
        fg = int(user32.GetForegroundWindow() or 0)
        if fg:
            cur_tid = ctypes.WinDLL("kernel32").GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg, None)
            tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
            attached = []
            try:
                for t in {fg_tid, tgt_tid}:
                    if t and t != cur_tid and user32.AttachThreadInput(cur_tid, t, True):
                        attached.append(t)
                user32.BringWindowToTop(hwnd)
                ok = bool(user32.SetForegroundWindow(hwnd))
            finally:
                for t in attached:
                    user32.AttachThreadInput(cur_tid, t, False)
            if ok:
                time.sleep(0.06)
                return True
    except Exception:
        pass
    return False


def _capture_patch_luma(x: int, y: int, radius: int = 24):
    """Grab a lightweight grayscale patch centered near ``(x, y)`` for click verification."""
    try:
        import mss
        import numpy as np
        from core.screenview import virtual_rect

        vr = virtual_rect()
        vl, vt, vw, vh = int(vr["left"]), int(vr["top"]), int(vr["width"]), int(vr["height"])
        if vw <= 0 or vh <= 0:
            return None
        left = max(vl, int(x) - radius)
        top = max(vt, int(y) - radius)
        right = min(vl + vw, int(x) + radius)
        bottom = min(vt + vh, int(y) + radius)
        pw, ph = right - left, bottom - top
        if pw < 8 or ph < 8:
            return None
        factory = getattr(mss, "MSS", None) or mss.mss
        with factory() as sct:
            shot = sct.grab({"left": left, "top": top, "width": pw, "height": ph})
        arr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.size[1], shot.size[0], 4)
        return ((arr[:, :, 2].astype(np.int16) * 77 + arr[:, :, 1].astype(np.int16) * 150 + arr[:, :, 0].astype(np.int16) * 29) >> 8)
    except Exception:
        return None


def _patch_diff_metrics(a, b) -> tuple[float, float]:
    """Return ``(mean_abs_diff, changed_pixel_ratio)`` between two luma patches."""
    if a is None or b is None:
        return 0.0, 0.0
    try:
        import numpy as np
        if getattr(a, "shape", None) != getattr(b, "shape", None):
            return 0.0, 0.0
        diff = np.abs(a - b)
        mad = float(np.mean(diff))
        ratio = float(np.mean(diff >= 8))
        return mad, ratio
    except Exception:
        return 0.0, 0.0


def _win_gui_focus_hwnd(fg_hwnd: int) -> int:
    if _OS != "windows" or not fg_hwnd:
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND),
                ("hwndCapture", wintypes.HWND),
                ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND),
                ("hwndCaret", wintypes.HWND),
                ("rcCaret", wintypes.RECT),
            ]

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None) or 0)
        if not tid:
            return 0
        gti = GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(GUITHREADINFO)
        if user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
            return int(gti.hwndFocus or gti.hwndMenuOwner or 0)
    except Exception:
        pass
    return 0


def compute_restored_cursor(
    home: tuple[int, int],
    target: tuple[int, int],
    current: tuple[int, int],
    *,
    max_hand_delta: float = 200.0,
) -> tuple[int, int]:
    """Compute personal cursor restore position, preserving gentle hand nudges during loan."""
    hx = int(current[0]) - int(target[0])
    hy = int(current[1]) - int(target[1])
    dist = math.hypot(hx, hy)
    # Ignore subpixel jitter, impossible >200px teleports, or stale cursor reads still at home.
    if dist <= 3.0 or dist > max_hand_delta or (int(current[0]) == int(home[0]) and int(current[1]) == int(home[1])):
        hx, hy = 0, 0
    rx = int(round(int(home[0]) + hx))
    ry = int(round(int(home[1]) + hy))
    if _OS == "windows":
        try:
            import ctypes
            u32 = ctypes.WinDLL("user32", use_last_error=False)
            vx = int(u32.GetSystemMetrics(76))
            vy = int(u32.GetSystemMetrics(77))
            vw = int(u32.GetSystemMetrics(78))
            vh = int(u32.GetSystemMetrics(79))
            if vw > 0 and vh > 0:
                rx = max(vx, min(vx + vw - 1, rx))
                ry = max(vy, min(vy + vh - 1, ry))
        except Exception:
            pass
    return rx, ry


def _win_pin_cursor(x: int, y: int) -> bool:
    """Temporarily pin the hardware cursor to a 1x1 pixel rect during click loan."""
    if _OS != "windows":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        rc = wintypes.RECT(int(x), int(y), int(x) + 1, int(y) + 1)
        return bool(ctypes.WinDLL("user32", use_last_error=False).ClipCursor(ctypes.byref(rc)))
    except Exception:
        return False


def unpin_cursor() -> None:
    """Release any active ClipCursor confinement immediately."""
    if _OS != "windows":
        return
    try:
        import ctypes
        ctypes.WinDLL("user32", use_last_error=False).ClipCursor(None)
    except Exception:
        pass


_LOAN_TLS = threading.local()


def _restore_cursor_pos(orig: tuple[int, int] | None) -> None:
    """Restore personal hardware cursor cleanly after an AI click/scroll without tripping hooks."""
    if _OS != "windows" or orig is None:
        return
    try:
        cur = _win_cursor_pos()
        tgt = getattr(_LOAN_TLS, "target", None)
        dest = compute_restored_cursor(orig, tgt, cur) if tgt is not None else orig
        if math.hypot(cur[0] - dest[0], cur[1] - dest[1]) > 3.0:
            _move_windows(int(dest[0]), int(dest[1]), duration=0.0)
    except Exception:
        pass


def _focused_is_editable(target: Optional[Target] = None) -> bool | None:
    """Return True if focus is inside an editable input, False if definitely not (e.g. webpage body), None if unknown."""
    if _OS != "windows":
        return None
    try:
        import ctypes
        import psutil
        from ctypes import wintypes

        fg_hwnd, _ = _win_fg_state()
        fg_pid = 0
        proc_name = ""
        if fg_hwnd:
            u32 = ctypes.WinDLL("user32", use_last_error=False)
            pid_v = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(pid_v))
            fg_pid = int(pid_v.value or 0)
            if fg_pid:
                try:
                    proc_name = str(psutil.Process(fg_pid).name() or "").lower()
                except Exception:
                    proc_name = ""
            gui_hwnd = _win_gui_focus_hwnd(fg_hwnd)
            if gui_hwnd:
                cls_buf = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(gui_hwnd, cls_buf, 64)
                cls_low = (cls_buf.value or "").lower()
                if any(k in cls_low for k in ("edit", "richedit", "scintilla")):
                    return True

        try:
            import comtypes
            from comtypes.gen import UIAutomationClient as _UIA

            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=_UIA.IUIAutomation,
            )
            focused = uia.GetFocusedElement()
            if focused is not None:
                ct = int(getattr(focused, "CurrentControlType", 0) or 0)
                # 50004=Edit, 50003=ComboBox
                if ct in (50004, 50003):
                    return True
                is_browser = any(b in proc_name for b in ("chrome", "msedge", "brave", "opera", "firefox"))
                # 50030=Document: editable in Notepad/Word, NOT editable in browsers unless writable ValuePattern
                if ct == 50030 and not is_browser:
                    return True
                try:
                    vp_raw = focused.GetCurrentPattern(10002)  # UIA_ValuePatternId
                    if vp_raw:
                        vp = vp_raw.QueryInterface(_UIA.IUIAutomationValuePattern)
                        if not bool(getattr(vp, "CurrentIsReadOnly", 0)):
                            return True
                except Exception:
                    pass
                # Non-editable UIA control focused (e.g., Chrome RootWebArea Document, Button, Link, Text)
                if ct in (50000, 50001, 50005, 50006, 50007, 50008, 50010, 50014, 50017, 50020, 50021, 50025, 50026, 50030, 50032, 50033):
                    return False
        except Exception:
            pass
    except Exception:
        pass
    if target is not None:
        role = str(getattr(target, "role", "") or "").lower()
        origin_s = str(getattr(target, "origin", "") or "").lower()
        if role in ("edit", "textbox", "combobox", "searchbox") or any(r in origin_s for r in ("edit", "textbox", "combobox", "searchbox")):
            return True
        if role in ("button", "link", "menuitem", "tab", "checkbox", "radio", "slider", "text"):
            return False
    return None


def capture_non_self_foreground_hwnd() -> int:
    """Return the active non-self foreground HWND on Windows (or 0)."""
    if _OS != "windows":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        fg, _ = _win_fg_state()
        if fg:
            u32 = ctypes.WinDLL("user32", use_last_error=False)
            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
            from core import screenview
            if pid.value and not screenview.is_own_pid(int(pid.value)):
                return int(fg)
        u32 = ctypes.WinDLL("user32", use_last_error=False)
        skip_classes = {"progman", "workerw", "shell_traywnd", "shell_secondarytraywnd", "windows.ui.core.corewindow"}
        found = 0
        from core import screenview
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd, _lp):
            nonlocal found
            if not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
                return True
            if u32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            cb = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(hwnd, cb, 64)
            if cb.value.strip().lower() in skip_classes:
                return True
            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and not screenview.is_own_pid(int(pid.value)):
                found = int(hwnd)
                return False
            return True

        u32.EnumWindows(WNDENUMPROC(_visit), 0)
        return found
    except Exception:
        return 0


def restore_non_self_hwnd(hwnd: int = 0) -> bool:
    """Raise `hwnd` (or top non-self window) without un-maximizing maximized windows."""
    if _OS != "windows":
        return False
    try:
        import ctypes
        u32 = ctypes.WinDLL("user32", use_last_error=False)
        k32 = ctypes.WinDLL("kernel32", use_last_error=False)
        target_hwnd = int(hwnd or 0)
        if not target_hwnd or not u32.IsWindow(target_hwnd) or not u32.IsWindowVisible(target_hwnd):
            target_hwnd = capture_non_self_foreground_hwnd()
        if not target_hwnd:
            return False
        if u32.IsIconic(target_hwnd):
            u32.ShowWindow(target_hwnd, 9)  # SW_RESTORE only if minimized
        if u32.SetForegroundWindow(target_hwnd):
            time.sleep(0.05)
            return True
        fore = u32.GetForegroundWindow()
        their = u32.GetWindowThreadProcessId(fore, None) if fore else 0
        ours = k32.GetCurrentThreadId()
        if their and their != ours and u32.AttachThreadInput(ours, their, True):
            try:
                u32.BringWindowToTop(target_hwnd)
                ok = bool(u32.SetForegroundWindow(target_hwnd))
                if ok:
                    time.sleep(0.05)
                return ok
            finally:
                u32.AttachThreadInput(ours, their, False)
    except Exception:
        pass
    return False


def click(target: Target, *, button: str = "left", clicks: int = 1,
          expect_process: str = "", move_duration: Optional[float] = None,
          verify: bool = True, max_retries: int = 1,
          focus_on_retry: bool = True,
          restore_cursor: Optional[bool] = None) -> Act:
    """Click a control accurately and verify the click landed/registered.

    `expect_process` is the executable the caller believes owns this control.
    When given, and when the platform can answer, the process actually at that
    point is compared and a mismatch is attached as a warning.

    On Windows, captures pre-click foreground state + local pixel patch around
    `(x, y)` and verifies after the click whether focus/title, window under
    cursor (e.g. popup menu), cursor arrival, or target UI pixels changed. If
    an inactive background window swallowed the first click without reacting,
    focuses the target root HWND cleanly and retries (up to `max_retries`).
    """
    action = {1: "click", 2: "double_click", 3: "triple_click"}.get(clicks, "click")
    if button == "right":
        action = "right_click"

    ok, why = available()
    if not ok:
        return _fail(action, why)

    point, refusal = _resolve(target, action)
    if refusal is not None:
        return refusal
    assert point is not None

    warnings: list[str] = _aim_warnings(target)
    should_restore = PRESERVE_PERSONAL_CURSOR if restore_cursor is None else bool(restore_cursor)
    orig_cursor: tuple[int, int] | None = (
        _win_cursor_pos() if (_OS == "windows" and should_restore) else None
    )
    total_tries = max(1, 1 + int(max_retries if (verify and _OS == "windows") else 0))
    actual_pt: tuple[int, int] | None = None
    verified: Optional[bool] = None
    verify_detail = ""
    attempts = 0

    try:
      for attempt_idx in range(total_tries):
        attempts = attempt_idx + 1
        try:
            _move_to(point, duration=move_duration if attempt_idx == 0 else 0.04)

            if _lands_on_self(point.x, point.y):
                return _fail(action, SELF_POINT, target=point.label,
                             origin=point.origin, point=(point.x, point.y))

            if expect_process:
                actual = _occluding_process(point)
                if actual and _differs(actual, expect_process):
                    warnings.append(
                        f"the window at that point belongs to {actual}, not "
                        f"{expect_process}; something may be covering it")

            pre_fg, pre_title = _win_fg_state() if (verify and _OS == "windows") else (0, "")
            pre_gui_focus = _win_gui_focus_hwnd(pre_fg) if (verify and _OS == "windows") else 0
            pre_pt_hwnd = _win_root_hwnd_at(point.x, point.y) if (verify and _OS == "windows") else 0
            pre_raw_hwnd = 0
            if verify and _OS == "windows":
                try:
                    import ctypes
                    from ctypes import wintypes
                    u32 = ctypes.WinDLL("user32", use_last_error=False)
                    u32.WindowFromPoint.argtypes = [wintypes.POINT]
                    u32.WindowFromPoint.restype = wintypes.HWND
                    pre_raw_hwnd = int(u32.WindowFromPoint(wintypes.POINT(int(point.x), int(point.y))) or 0)
                except Exception:
                    pre_raw_hwnd = 0
            pre_patch = _capture_patch_luma(point.x, point.y) if (verify and _OS == "windows") else None

            used_win32 = False
            if _OS == "windows":
                pinned = False
                try:
                    arrived_pt = _win_cursor_pos()
                    if math.hypot(arrived_pt[0] - point.x, arrived_pt[1] - point.y) <= 8.0:
                        pinned = _win_pin_cursor(point.x, point.y)
                        if pinned and math.hypot(arrived_pt[0] - point.x, arrived_pt[1] - point.y) > 1.5:
                            _move_windows(point.x, point.y, duration=0.0)
                    if _click_windows(button=button, clicks=max(1, clicks), x=point.x, y=point.y):
                        used_win32 = True
                finally:
                    if pinned:
                        unpin_cursor()
                if used_win32:
                    time.sleep(AFTER_CLICK_S)
                else:
                    return _fail(action, "Win32 SendInput click was rejected by the OS",
                                 target=point.label, origin=point.origin,
                                 point=(point.x, point.y), attempts=attempts)
            else:
                pyautogui.click(button=button, clicks=max(1, clicks),
                                interval=0.06 if clicks > 1 else 0.0)
                time.sleep(AFTER_CLICK_S)

            if _OS == "windows":
                actual_pt = _win_cursor_pos()
                if verify:
                    # Wait briefly for app UI / context menu / focus transition.
                    settle = 0.11 if (button == "right" or clicks >= 2) else 0.06
                    time.sleep(settle)
                    post_fg, post_title = _win_fg_state()
                    post_gui_focus = _win_gui_focus_hwnd(post_fg)
                    post_patch = _capture_patch_luma(point.x, point.y)
                    mad, changed_ratio = _patch_diff_metrics(pre_patch, post_patch)
                    post_raw_hwnd = 0
                    try:
                        import ctypes
                        from ctypes import wintypes
                        u32 = ctypes.WinDLL("user32", use_last_error=False)
                        u32.WindowFromPoint.argtypes = [wintypes.POINT]
                        u32.WindowFromPoint.restype = wintypes.HWND
                        post_raw_hwnd = int(u32.WindowFromPoint(wintypes.POINT(int(point.x), int(point.y))) or 0)
                    except Exception:
                        post_raw_hwnd = 0
                    cursor_err = ((actual_pt[0] - point.x) ** 2 + (actual_pt[1] - point.y) ** 2) ** 0.5
                    signals: list[str] = []
                    if post_fg != pre_fg and post_fg != 0:
                        signals.append("focus_changed")
                    if post_gui_focus != pre_gui_focus and post_gui_focus != 0:
                        signals.append("control_focus_changed")
                    if post_title != pre_title:
                        signals.append("title_changed")
                    if post_raw_hwnd != pre_raw_hwnd and post_raw_hwnd != 0:
                        signals.append("popup_or_hwnd_changed")
                    if mad >= 0.25 or changed_ratio >= 0.015:
                        signals.append(f"pixels_changed({mad:.2f},{changed_ratio * 100:.1f}%)")
                    if signals:
                        verified = True
                        verify_detail = ", ".join(signals)
                        break
                    # Check whether click landed accurately on target window & nothing moved it away.
                    on_target_pos = cursor_err <= 4.0
                    if attempt_idx + 1 < total_tries and focus_on_retry:
                        # Retry if cursor drifted off target or an inactive root window swallowed focus.
                        if not on_target_pos or (pre_pt_hwnd and pre_fg != pre_pt_hwnd):
                            if pre_pt_hwnd and pre_fg != pre_pt_hwnd:
                                _win_focus_hwnd(pre_pt_hwnd)
                            verify_detail = f"retry_after_no_signal(cursor_err={cursor_err:.1f},fg={pre_fg},pt={pre_pt_hwnd})"
                            continue
                    verified = False if pre_patch is not None else None
                    verify_detail = f"cursor_at={actual_pt}(err={cursor_err:.1f}px),no_ui_delta"
                    break
            break
        except Exception as e:
            if type(e).__name__ == "FailSafeException":
                return _fail(action, "aborted by the mouse-corner failsafe",
                             target=point.label, origin=point.origin,
                             point=(point.x, point.y), attempts=attempts)
            return _fail(action, f"the click could not be delivered: {e}",
                         target=point.label, origin=point.origin,
                         point=(point.x, point.y), attempts=attempts)
    finally:
        unpin_cursor()
        if orig_cursor is not None:
            _LOAN_TLS.target = (point.x, point.y)
            try:
                _restore_cursor_pos(orig_cursor)
            finally:
                _LOAN_TLS.target = None

    return Act(ok=True, action=action, target=point.label, origin=point.origin,
               point=(point.x, point.y), actual_point=actual_pt or (point.x, point.y),
               verified=verified, attempts=attempts, verify_detail=verify_detail,
               warnings=warnings, detail=f"at {point.x},{point.y}")


def double_click(target: Target, **kw) -> Act:
    return click(target, clicks=2, **kw)


def right_click(target: Target, **kw) -> Act:
    return click(target, button="right", **kw)


def hover(target: Target, *, duration: Optional[float] = None) -> Act:
    """Move the cursor onto something without pressing anything.

    Menus that open on hover, tooltips that hold the only readable label, a
    control that only appears once the row under the cursor lights up: all of
    them need this, and none of them needs a click that might commit to
    something.
    """
    ok, why = available()
    if not ok:
        return _fail("hover", why)
    point, refusal = _resolve(target, "hover")
    if refusal is not None:
        return refusal
    assert point is not None
    try:
        _move_to(point, duration=duration)
    except Exception as e:
        return _fail("hover", f"the cursor could not be moved: {e}",
                     target=point.label, origin=point.origin)
    actual_pt = _win_cursor_pos() if _OS == "windows" else (point.x, point.y)
    dist = (((actual_pt[0] - point.x) ** 2 + (actual_pt[1] - point.y) ** 2) ** 0.5) if actual_pt else 0.0
    return Act(ok=True, action="hover", target=point.label, origin=point.origin,
               point=(point.x, point.y), actual_point=actual_pt,
               verified=(dist <= 4.0) if actual_pt else None,
               detail=f"at {point.x},{point.y}")


def drag(start: Target, end: Target, *, duration: float = 0.45,
         move_duration: Optional[float] = None) -> Act:
    ok, why = available()
    if not ok:
        return _fail("drag", why)

    a, refusal = _resolve(start, "drag")
    if refusal is not None:
        return refusal
    b, refusal = _resolve(end, "drag")
    if refusal is not None:
        return refusal
    assert a is not None and b is not None

    try:
        # The destination is checked before anything is pressed: a drag that
        # has started cannot be taken back halfway.
        if _lands_on_self(b.x, b.y):
            return _fail("drag", SELF_POINT, target=b.label, origin=b.origin)
        if _lands_on_self(a.x, a.y):
            return _fail("drag", SELF_POINT, target=a.label, origin=a.origin)
        if _OS == "windows" and _drag_windows(
            a.x, a.y, b.x, b.y,
            move_duration=MOVE_S if move_duration is None else max(0.0, float(move_duration)),
            drag_duration=max(0.08, float(duration)),
        ):
            time.sleep(AFTER_CLICK_S)
        else:
            pyautogui.moveTo(a.x, a.y, duration=MOVE_S if move_duration is None else max(0.0, float(move_duration)))
            time.sleep(HOVER_S)
            pyautogui.dragTo(b.x, b.y, duration=max(0.1, duration), button="left")
    except Exception as e:
        if type(e).__name__ == "FailSafeException":
            return _fail("drag", "aborted by the mouse-corner failsafe")
        return _fail("drag", f"the drag could not be delivered: {e}",
                     target=a.label, origin=a.origin)
    return Act(ok=True, action="drag", target=a.label, origin=a.origin,
               point=(b.x, b.y), detail=f"{a.x},{a.y} -> {b.x},{b.y}")


# What one notch of a mouse wheel is, in the unit each platform's scroll call
# counts in. pyautogui passes its number straight through, and the three
# platforms read it three different ways:
#
#     Windows   wheel delta; one notch is 120 (WHEEL_DELTA)
#     macOS     lines; a notch is about three
#     X11       button 4/5 clicks; one click is one notch
#
# The old code sent 120 everywhere, which was right on Windows and asked macOS
# for 360 lines and X11 for 360 separate wheel clicks per notch.
_NOTCH = {"windows": 120, "mac": 3, "linux": 1}


def _wheel(direction: str, notches: int) -> None:
    """Turn the wheel `notches` times, in any of the four directions."""
    d = direction.strip().lower()
    horizontal = d.startswith(("l", "r"))
    # Up and right are positive on every platform's scroll API.
    sign = 1 if d.startswith(("u", "r")) else -1
    amount = sign * notches * _NOTCH.get(_OS, 1)
    if _OS == "windows" and _wheel_windows(amount=amount, horizontal=horizontal):
        return
    if not horizontal:
        pyautogui.scroll(amount)
        return
    if _OS == "windows":
        import ctypes
        ctypes.WinDLL("user32").mouse_event(0x01000, 0, 0, int(amount), 0)
        return
    pyautogui.hscroll(amount)


def scroll(direction: str = "down", amount: int = 3, *,
           target: Optional[Target] = None,
           move_duration: Optional[float] = None,
           restore_cursor: Optional[bool] = None) -> Act:
    """Scroll, optionally with the cursor parked over a particular container.

    Where the cursor is matters: a page with a scrollable sidebar scrolls
    whichever of the two the pointer is over, and an agent that scrolls the
    wrong panel then reports that the item it wanted is still not visible.
    """
    ok, why = available()
    if not ok:
        return _fail("scroll", why)

    should_restore = PRESERVE_PERSONAL_CURSOR if restore_cursor is None else bool(restore_cursor)
    orig_cursor: tuple[int, int] | None = (
        _win_cursor_pos() if (_OS == "windows" and should_restore and target is not None) else None
    )
    label, origin = "", ""
    point = None
    try:
        if target is not None:
            point, refusal = _resolve(target, "scroll")
            if refusal is not None:
                return refusal
            assert point is not None
            label, origin = point.label, point.origin
            try:
                _move_to(point, duration=move_duration)
            except Exception as e:
                return _fail("scroll", f"the cursor could not be moved: {e}")
            if _lands_on_self(point.x, point.y):
                return _fail("scroll", SELF_POINT, target=label, origin=origin)
            if _OS == "windows":
                # Chromium/WinUI may double-count wheel ticks arriving <45 ms after pointer entry.
                time.sleep(0.055)

        clicks = max(1, min(50, int(amount or 3)))
        try:
            _wheel(str(direction or "down"), clicks)
            time.sleep(AFTER_KEY_S)
        except Exception as e:
            return _fail("scroll", f"the scroll could not be delivered: {e}")

        return Act(ok=True, action="scroll", target=label, origin=origin,
                   detail=f"{direction} x{clicks}")
    finally:
        unpin_cursor()
        if orig_cursor is not None:
            _LOAN_TLS.target = (point.x, point.y) if point is not None else None
            try:
                _restore_cursor_pos(orig_cursor)
            finally:
                _LOAN_TLS.target = None


# ---------------------------------------------------------------------------
# Keyboard
#
# The alias table maps what people and models actually write onto what
# pyautogui accepts. Everything in it is an ASCII identifier, not a word in
# anybody's language: "enter" is the name of a key in the library's vocabulary,
# the same way "Button" is the name of a role in UIA's.
# ---------------------------------------------------------------------------
_OS = {"Windows": "windows", "Darwin": "mac"}.get(_platform.system(), "linux")

_KEY_ALIASES = {
    "return": "enter", "cr": "enter", "newline": "enter",
    "escape": "esc",
    "del": "delete", "ins": "insert",
    "pgup": "pageup", "pgdn": "pagedown", "pagedn": "pagedown",
    "control": "ctrl", "ctl": "ctrl",
    "option": "alt", "opt": "alt",
    "cmd": "command", "meta": "command", "apple": "command",
    "super": "winleft", "win": "winleft", "windows": "winleft", "start": "winleft",
    "spacebar": "space", "spc": "space",
    "caps": "capslock",
    "back": "backspace", "bksp": "backspace",
    "arrowup": "up", "arrowdown": "down",
    "arrowleft": "left", "arrowright": "right",
}


def normalise_key(name: str) -> str:
    """One key name, in pyautogui's vocabulary, correct for this platform.

    The platform swap is the point. A caller writes "ctrl+s" once and it is
    Command+S on macOS and Control+S everywhere else, so no plugin, prompt or
    plan ever has to branch on the operating system to save a file.

    That promise was only half kept: "cmd" became Control off the Mac, but
    "ctrl" stayed Control ON the Mac, so every "ctrl+s", "ctrl+a" and "ctrl+v" a
    planner wrote did nothing there. "ctrl" and "cmd" are now both the
    platform's shortcut modifier. The rare shortcut that needs the physical
    Control key on a Mac is written "macctrl".
    """
    key = str(name or "").strip().lower()
    if key == "macctrl":
        return "ctrl"
    key = _KEY_ALIASES.get(key, key)
    if key in ("ctrl", "command"):
        return "command" if _OS == "mac" else "ctrl"
    if key == "winleft" and _OS == "mac":
        key = "command"
    return key


_GLOBAL_MEDIA_KEYS = frozenset({
    "playpause", "mediaplaypause", "nexttrack", "prevtrack", "mediastop",
    "volumemute", "volumedown", "volumeup",
})


def press(keys: str, *, presses: int = 1) -> Act:
    """A key or a chord: "enter", "esc", "ctrl+s", "alt+tab", "ctrl+shift+n"."""
    ok, why = available()
    if not ok:
        return _fail("press", why)

    raw_k = str(keys or "").strip()
    if raw_k == "+":
        parts = ["plus"]
    else:
        parts = [normalise_key(k) for k in re.split(r"[+\s]+", raw_k) if k.strip()]
        if raw_k.endswith("+") and parts:
            parts.append("plus")
    if not parts:
        return _fail("press", "no key was given")
    is_global_media = len(parts) == 1 and parts[0] in _GLOBAL_MEDIA_KEYS
    if not is_global_media and _self_has_keyboard():
        return _fail("press", SELF_FOCUS, target="+".join(parts))

    presses = max(1, min(50, int(presses or 1)))
    try:
        if _OS == "windows" and _press_windows(parts, presses=presses):
            pass
        else:
            for _ in range(presses):
                if len(parts) == 1:
                    pyautogui.press(parts[0])
                else:
                    pyautogui.hotkey(*parts)
                time.sleep(AFTER_KEY_S)
    except Exception as e:
        if type(e).__name__ == "FailSafeException":
            return _fail("press", "aborted by the mouse-corner failsafe")
        return _fail("press", f"the keystroke could not be delivered: {e}")

    shown = "+".join(parts)
    return Act(ok=True, action="press", target=shown,
               detail=shown if presses == 1 else f"{shown} x{presses}")


# ---------------------------------------------------------------------------
# Typing
# ---------------------------------------------------------------------------
def _is_ascii(text: str) -> bool:
    try:
        text.encode("ascii")
        return True
    except Exception:
        return False


def type_text(text: str, *, target: Optional[Target] = None,
              clear_first: bool = False,
              restore_cursor: Optional[bool] = None,
              auto_focus: Optional[bool] = None) -> Act:
    """Type into the focused field, or into `target` after clicking it.

    TEXT IS SENT AS CHARACTERS, NOT AS KEYS
        pyautogui types by pressing the keys a US keyboard would need, and asks
        the active layout which key that is — then adds Shift whenever the
        character needs Shift on a US keyboard. Measured on a Turkish Q layout:
        "@" went out as Ctrl+Alt+Shift+Q and '"' as Shift+the key left of 1,
        both wrong characters, silently. A web address with an @ in it could not
        be typed at all. The same happens on German, French, Nordic and most
        other layouts, and on every non-Latin one.

        So text never goes through key presses. Each platform has a way to
        deliver a character itself, independent of the layout:

            Windows   SendInput with KEYEVENTF_UNICODE
            macOS     a keyboard event carrying a Unicode string
            X11       xdotool type, when it is installed

        When that route is unavailable the clipboard carries it instead, and
        the clipboard the user had is put back afterwards.

    CLEARING A FIELD NEEDS A FIELD
        `clear_first` selects everything and deletes it. With a named field it
        empties that field. Without one it would select all of whatever has the
        keyboard — every file in a folder window, a whole document — and delete
        it. So without a target nothing is cleared, and the result says so.

    A field the platform marks as secret is refused before any of this, and
    that refusal has no override.
    """
    ok, why = available()
    if not ok:
        return _fail("type", why)

    text = str(text if text is not None else "")
    label, origin = "", ""
    warnings: list[str] = []

    if target is not None:
        point, refusal = _resolve(target, "type", for_typing=True)
        if refusal is not None:
            return refusal
        assert point is not None
        label, origin = point.label, point.origin
        if auto_focus is not False:
            clicked = click(target, restore_cursor=restore_cursor)
            if not clicked.ok:
                return _fail("type", f"the field could not be focused: {clicked.error}",
                             target=label, origin=origin)
            time.sleep(HOVER_S)
    elif _self_has_keyboard():
        return _fail("type", SELF_FOCUS)

    if clear_first:
        if target is None:
            warnings.append("nothing was cleared first, because no field was "
                            "named and select-all would have hit whatever has "
                            "the keyboard")
        else:
            editable = _focused_is_editable(target)
            if editable is False:
                warnings.append("skipped select-all because the focused element is not an editable input field")
            else:
                cleared = press("ctrl+a")
                if cleared.ok:
                    press("delete")

    try:
        how, error = _deliver_text(text)
    except Exception as e:
        if type(e).__name__ == "FailSafeException":
            return _fail("type", "aborted by the mouse-corner failsafe")
        how, error = "", str(e)
    if error:
        return _fail("type", f"the text could not be typed: {error}",
                     target=label, origin=origin)

    shown = text if len(text) <= 40 else text[:40] + "..."
    return Act(ok=True, action="type", target=label, origin=origin,
               warnings=warnings,
               detail=f"typed {shown!r} ({len(text)} chars, {how})")


def _deliver_text(text: str) -> tuple[str, str]:
    """(how it was delivered, "") or ("", why it could not be)."""
    if not text:
        return "nothing to type", ""
    reasons: list[str] = []
    native = {"windows": _type_windows, "mac": _type_mac,
              "linux": _type_linux}.get(_OS)
    if native is not None:
        try:
            problem = native(text)
        except Exception as e:
            problem = str(e)
        if problem is None:
            return "unicode input", ""
        reasons.append(problem)

    problem = _paste(text)
    if problem is None:
        return "clipboard", ""
    reasons.append(problem)

    # The last resort, and only for plain ASCII: key presses, which are right
    # on a US layout and may alter symbols on others. Said in the result.
    if _is_ascii(text):
        pyautogui.write(text, interval=ASCII_INTERVAL)
        return "key presses (symbols may differ on non-US keyboard layouts)", ""
    return "", "; ".join(reasons)


def _win_input_types():
    """Return cached Win32 INPUT/KEYBDINPUT/MOUSEINPUT ctypes definitions."""
    cached = getattr(_win_input_types, "_cached", None)
    if cached is not None:
        return cached
    import ctypes
    from ctypes import wintypes

    ulong_ptr = ctypes.c_size_t

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ulong_ptr)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

    class _UNION(ctypes.Union):
        # MOUSEINPUT is the largest member, and the union has to be that size
        # or SendInput rejects every record with ERROR_INVALID_PARAMETER.
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _UNION)]

    cached = (ctypes, wintypes, KEYBDINPUT, MOUSEINPUT, INPUT)
    _win_input_types._cached = cached
    return cached


def _win_send_inputs(records: list[Any], *, batch: int = 64, pause_s: float = 0.01) -> Optional[str]:
    """Dispatch Win32 INPUT records through user32.SendInput. Returns None on success."""
    if not records:
        return None
    ctypes, wintypes, _KI, _MI, INPUT = _win_input_types()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT

    for start in range(0, len(records), max(1, batch)):
        chunk = records[start:start + max(1, batch)]
        array = (INPUT * len(chunk))(*chunk)
        sent = user32.SendInput(len(chunk), array, ctypes.sizeof(INPUT))
        if sent != len(chunk):
            return (f"Windows accepted {sent} of {len(chunk)} input records "
                    f"(error {ctypes.get_last_error()})")
        if pause_s > 0 and (start + batch) < len(records):
            time.sleep(pause_s)
    return None


def win_virtual_coords_for_bounds(
    x: int,
    y: int,
    vx: int,
    vy: int,
    vw: int,
    vh: int,
    *,
    strict: bool = False,
) -> tuple[int, int] | None:
    """Convert `(x, y)` to 0..65535 virtual-desktop coordinates using ceiling scaling.

    Windows maps 0..65535 back to virtual-desktop pixels with floor(encoded * size / 65536).
    Using ceil(rel * 65536 / size) lands on the exact target pixel when Windows rounds down.
    """
    if vw <= 1 or vh <= 1:
        return None
    rx = int(x) - int(vx)
    ry = int(y) - int(vy)
    if strict:
        if not (0 <= rx < vw and 0 <= ry < vh):
            return None
        ax = int(math.ceil((rx * 65536) / vw))
        ay = int(math.ceil((ry * 65536) / vh))
        if (
            ax < 0
            or ax >= 65536
            or ay < 0
            or ay >= 65536
            or math.floor((ax * vw) / 65536) != rx
            or math.floor((ay * vh) / 65536) != ry
        ):
            return None
        return ax, ay
    cx = max(0, min(vw - 1, rx))
    cy = max(0, min(vh - 1, ry))
    ax = max(0, min(65535, int(math.ceil((cx * 65536) / vw))))
    ay = max(0, min(65535, int(math.ceil((cy * 65536) / vh))))
    return ax, ay


def _win_virtual_coords(x: int, y: int, *, strict: bool = False) -> tuple[int, int] | None:
    """Convert logical screen `(x, y)` to 0..65535 virtual-desktop SendInput coordinates."""
    try:
        from core.platform_support import ensure_dpi_awareness
        ensure_dpi_awareness()
    except Exception:
        pass
    import ctypes
    user32 = ctypes.WinDLL("user32", use_last_error=False)
    vx = int(user32.GetSystemMetrics(76))   # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))   # SM_YVIRTUALSCREEN
    vw = int(user32.GetSystemMetrics(78))   # SM_CXVIRTUALSCREEN
    vh = int(user32.GetSystemMetrics(79))   # SM_CYVIRTUALSCREEN
    return win_virtual_coords_for_bounds(x, y, vx, vy, vw, vh, strict=strict)


def _win_make_mouse_input(dx: int = 0, dy: int = 0, mouse_data: int = 0, flags: int = 0) -> Any:
    ctypes, _wt, _KI, MOUSEINPUT, INPUT = _win_input_types()
    record = INPUT(type=0)  # INPUT_MOUSE
    record.mi = MOUSEINPUT(
        dx=int(dx),
        dy=int(dy),
        mouseData=ctypes.c_uint32(int(mouse_data) & 0xFFFFFFFF).value,
        dwFlags=int(flags),
        time=0,
        dwExtraInfo=SKYDIVE_INPUT_TAG,
    )
    return record


def _win_cursor_pos() -> tuple[int, int]:
    try:
        from core.platform_support import ensure_dpi_awareness
        ensure_dpi_awareness()
    except Exception:
        pass
    import ctypes
    from ctypes import wintypes

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    pt = POINT()
    ctypes.WinDLL("user32", use_last_error=False).GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _move_windows(x: int, y: int, *, duration: float = 0.0) -> bool:
    """Move mouse smoothly via tagged Win32 SendInput with arrival correction."""
    try:
        dest = _win_virtual_coords(x, y)
        if dest is None:
            return False
        FLAGS_ABS_MOVE = 0x0001 | 0x8000 | 0x4000  # MOVE | ABSOLUTE | VIRTUALDESK
        sx, sy = _win_cursor_pos()
        dx_px = int(x) - sx
        dy_px = int(y) - sy
        dist = (dx_px * dx_px + dy_px * dy_px) ** 0.5
        dur = max(0.0, float(duration))
        if dur <= 0.015 or dist < 4.0:
            ok_send = _win_send_inputs([_win_make_mouse_input(dest[0], dest[1], 0, FLAGS_ABS_MOVE)], pause_s=0.0) is None
            if not ok_send:
                return False
        else:
            steps = max(3, min(8, int(round(dur / 0.010)))) if dist >= 8.0 else 1
            step_sleep = (dur / steps) if steps > 1 else 0.0
            for idx in range(1, steps + 1):
                if idx == steps:
                    px, py = int(x), int(y)
                else:
                    t = idx / steps
                    # Ease-out quadratic for natural fast finish on the target
                    ease = 1.0 - (1.0 - t) * (1.0 - t)
                    px = int(round(sx + dx_px * ease))
                    py = int(round(sy + dy_px * ease))
                vc = _win_virtual_coords(px, py)
                if vc is None:
                    return False
                if _win_send_inputs([_win_make_mouse_input(vc[0], vc[1], 0, FLAGS_ABS_MOVE)], pause_s=0.0) is not None:
                    return False
                if idx < steps and step_sleep > 0.002:
                    time.sleep(step_sleep)
        # Verify final arrival coordinate using tagged SendInput only (never untagged SetCursorPos,
        # which would falsely trip WH_MOUSE_LL physical user takeover detection).
        cur_x, cur_y = _win_cursor_pos()
        if ((cur_x - int(x)) ** 2 + (cur_y - int(y)) ** 2) ** 0.5 > 3.0:
            _win_send_inputs([_win_make_mouse_input(dest[0], dest[1], 0, FLAGS_ABS_MOVE)], pause_s=0.0)
            time.sleep(0.004)
        return True
    except Exception:
        return False


def _click_windows(*, button: str = "left", clicks: int = 1,
                   x: int | None = None, y: int | None = None,
                   hold_s: float = 0.025) -> bool:
    """Send tagged mouse click(s) via Win32 SendInput with explicit press-hold-release."""
    try:
        btn_map = {
            "left": (0x0002, 0x0004),
            "right": (0x0008, 0x0010),
            "middle": (0x0020, 0x0040),
        }
        down_f, up_f = btn_map.get(str(button or "left").lower(), (0x0002, 0x0004))
        vc = _win_virtual_coords(int(x), int(y), strict=True) if (x is not None and y is not None) else None
        if x is not None and y is not None and vc is None:
            return False
        move_flags = (0x0001 | 0x8000 | 0x4000) if vc is not None else 0
        dx, dy = vc if vc is not None else (0, 0)

        for i in range(max(1, int(clicks))):
            # Separate DOWN and UP SendInput calls so Chrome/UWP/modern apps always
            # register a genuine press-hold-release cycle instead of dropping 0ms clicks.
            if _win_send_inputs([_win_make_mouse_input(dx=dx, dy=dy, flags=down_f | move_flags)], pause_s=0.0) is not None:
                return False
            if hold_s > 0:
                time.sleep(hold_s)
            if _win_send_inputs([_win_make_mouse_input(dx=dx, dy=dy, flags=up_f | move_flags)], pause_s=0.0) is not None:
                return False
            if i + 1 < clicks:
                time.sleep(0.045)
        return True
    except Exception:
        return False


def _drag_windows(ax: int, ay: int, bx: int, by: int, *, move_duration: float = 0.08, drag_duration: float = 0.35) -> bool:
    """Smoothly drag via tagged Win32 SendInput."""
    try:
        if not _move_windows(ax, ay, duration=move_duration):
            return False
        if HOVER_S:
            time.sleep(min(0.03, HOVER_S))
        if _win_send_inputs([_win_make_mouse_input(flags=0x0002)], pause_s=0.0) is not None:
            return False
        if not _move_windows(bx, by, duration=drag_duration):
            _win_send_inputs([_win_make_mouse_input(flags=0x0004)], pause_s=0.0)
            return False
        return _win_send_inputs([_win_make_mouse_input(flags=0x0004)], pause_s=0.0) is None
    except Exception:
        return False


def _wheel_windows(*, amount: int, horizontal: bool = False) -> bool:
    """Send tagged vertical or horizontal scroll wheel via Win32 SendInput."""
    try:
        flag = 0x1000 if horizontal else 0x0800  # MOUSEEVENTF_HWHEEL | MOUSEEVENTF_WHEEL
        return _win_send_inputs([_win_make_mouse_input(mouse_data=int(amount), flags=flag)], pause_s=0.0) is None
    except Exception:
        return False


_WIN_VK: dict[str, tuple[int, bool]] = {
    "backspace": (0x08, False), "tab": (0x09, False), "enter": (0x0D, False),
    "shift": (0x10, False), "ctrl": (0x11, False), "alt": (0x12, False),
    "pause": (0x13, False), "capslock": (0x14, False), "esc": (0x1B, False),
    "space": (0x20, False), "pageup": (0x21, True), "pagedown": (0x22, True),
    "end": (0x23, True), "home": (0x24, True), "left": (0x25, True),
    "up": (0x26, True), "right": (0x27, True), "down": (0x28, True),
    "printscreen": (0x2C, True), "insert": (0x2D, True), "delete": (0x2E, True),
    "winleft": (0x5B, True), "winright": (0x5C, True), "apps": (0x5D, True),
    "equal": (0xBB, False), "plus": (0xBB, False), "minus": (0xBD, False),
    "comma": (0xBC, False), "period": (0xBE, False), "slash": (0xBF, False),
    "semicolon": (0xBA, False), ";": (0xBA, False),
    "apostrophe": (0xDE, False), "'": (0xDE, False),
    "grave": (0xC0, False), "`": (0xC0, False),
    "bracketleft": (0xDB, False), "[": (0xDB, False),
    "backslash": (0xDC, False), "\\": (0xDC, False),
    "bracketright": (0xDD, False), "]": (0xDD, False),
    "numlock": (0x90, True),
    "volumemute": (0xAD, True), "volumedown": (0xAE, True), "volumeup": (0xAF, True),
    "nexttrack": (0xB0, True), "prevtrack": (0xB1, True), "mediastop": (0xB2, True),
    "playpause": (0xB3, True), "mediaplaypause": (0xB3, True),
    **{f"f{i}": (0x6F + i, False) for i in range(1, 13)},
    **{str(i): (0x30 + i, False) for i in range(10)},
    **{f"num{i}": (0x60 + i, False) for i in range(10)},
    **{chr(c): (c - 32, False) for c in range(ord("a"), ord("z") + 1)},
}


def _press_windows(parts: list[str], *, presses: int = 1) -> bool:
    """Press key or chord via tagged Win32 SendInput. Returns False if any key needs fallback."""
    try:
        resolved: list[tuple[int, bool]] = []
        for p in parts:
            entry = _WIN_VK.get(str(p).lower())
            if entry is None:
                return False
            resolved.append(entry)

        _ct, _wt, KEYBDINPUT, _MI, INPUT = _win_input_types()
        KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x0001, 0x0002

        def _kb(vk: int, ext: bool, up: bool) -> Any:
            fl = (KEYEVENTF_EXTENDEDKEY if ext else 0) | (KEYEVENTF_KEYUP if up else 0)
            rec = INPUT(type=1)
            rec.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=fl, time=0, dwExtraInfo=SKYDIVE_INPUT_TAG)
            return rec

        for _ in range(max(1, int(presses))):
            recs: list[Any] = []
            for vk, ext in resolved:
                recs.append(_kb(vk, ext, False))
            for vk, ext in reversed(resolved):
                recs.append(_kb(vk, ext, True))
            if _win_send_inputs(recs, pause_s=0.0) is not None:
                return False
            time.sleep(AFTER_KEY_S)
        return True
    except Exception:
        return False


def _type_windows(text: str) -> Optional[str]:
    """SendInput with KEYEVENTF_UNICODE. None on success, else why not.

    Every character goes as its UTF-16 code units, so a character outside the
    Basic Multilingual Plane (most emoji) travels as its surrogate pair, which
    is exactly what the receiving window expects. Line breaks and tabs are sent
    as the real Enter and Tab keys: a Unicode "\\n" is not a keystroke to most
    applications.
    """
    _ct, _wt, KEYBDINPUT, _MI, INPUT = _win_input_types()
    INPUT_KEYBOARD, KEYUP, UNICODE = 1, 0x0002, 0x0004
    VK_RETURN, VK_TAB = 0x0D, 0x09

    records: list[Any] = []

    def key(vk: int = 0, scan: int = 0, flags: int = 0) -> None:
        record = INPUT(type=INPUT_KEYBOARD)
        record.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0,
                               dwExtraInfo=SKYDIVE_INPUT_TAG)
        records.append(record)

    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n" or ch == "\t":
            vk = VK_RETURN if ch == "\n" else VK_TAB
            key(vk=vk)
            key(vk=vk, flags=KEYUP)
            continue
        data = ch.encode("utf-16-le")
        for i in range(0, len(data), 2):
            unit = int.from_bytes(data[i:i + 2], "little")
            key(scan=unit, flags=UNICODE)
            key(scan=unit, flags=UNICODE | KEYUP)

    # In batches, with a breath between them: an application reading its
    # message queue slowly drops characters from one enormous burst.
    return _win_send_inputs(records, batch=64, pause_s=0.01)


def _type_mac(text: str) -> Optional[str]:
    """Quartz keyboard events carrying Unicode strings. None on success."""
    import Quartz

    RETURN, TAB = 36, 48          # virtual key codes; positions, not letters

    def post_string(chunk: str) -> None:
        units = len(chunk.encode("utf-16-le")) // 2
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(event, units, chunk)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        time.sleep(0.008)

    def post_key(code: int) -> None:
        for down in (True, False):
            Quartz.CGEventPost(Quartz.kCGHIDEventTap,
                               Quartz.CGEventCreateKeyboardEvent(None, code, down))
        time.sleep(0.008)

    # macOS reads at most 20 UTF-16 units from one event, so text goes in short
    # runs that never split a character.
    run = ""
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch in "\n\t":
            if run:
                post_string(run)
                run = ""
            post_key(RETURN if ch == "\n" else TAB)
            continue
        if len((run + ch).encode("utf-16-le")) // 2 > 16:
            post_string(run)
            run = ""
        run += ch
    if run:
        post_string(run)
    return None


def _type_linux(text: str) -> Optional[str]:
    """xdotool on X11. None on success, else why not."""
    import shutil
    import subprocess

    if os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        return "a Wayland session does not accept typed input from programs"
    tool = shutil.which("xdotool")
    if not tool:
        return "xdotool is not installed"
    result = subprocess.run(
        [tool, "type", "--clearmodifiers", "--delay", "8", "--", text],
        capture_output=True, timeout=max(10.0, len(text) * 0.05))
    if result.returncode != 0:
        return (result.stderr or b"").decode("utf-8", "replace").strip() \
            or f"xdotool exited with {result.returncode}"
    return None


def _paste(text: str) -> Optional[str]:
    """Put `text` in the field through the clipboard. None on success, else why not."""
    if not _HAS_PYPERCLIP:
        return "pyperclip is not installed. Run: pip install pyperclip"

    previous = None
    try:
        previous = pyperclip.paste()
    except Exception:
        previous = None

    try:
        pyperclip.copy(text)
    except Exception as e:
        return f"the clipboard could not be written: {e}"

    time.sleep(CLIPBOARD_S)
    try:
        res_v = press("ctrl+v")
        if not res_v.ok:
            pyautogui.hotkey(normalise_key("ctrl"), "v")
        time.sleep(CLIPBOARD_S * 2)
    finally:
        # Restored in a finally block on purpose: a failed paste is no reason
        # to also keep somebody else's text on the user's clipboard. An empty
        # reading is not restored, because text is all pyperclip can read: an
        # image on the clipboard reads as "" and writing "" back would erase it.
        if previous:
            try:
                pyperclip.copy(previous)
            except Exception:
                pass
    return None


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------
def _differs(a: str, b: str) -> bool:
    from core.appidentity import fold
    sa = fold(str(a).rsplit(".", 1)[0])
    sb = fold(str(b).rsplit(".", 1)[0])
    if not sa or not sb:
        return False
    return sa not in sb and sb not in sa


def focus_app(name: str) -> Act:
    """Bring an application's window to the front, by name, on any platform.

    Delegated to core/appidentity.py rather than reimplemented: that module
    already matches a spoken name against what is actually running, already
    knows the Windows foreground-lock dance, and already refuses to touch the
    assistant's own processes. Two implementations of "which app did they
    mean" would be one too many, and the second one would be the one without
    the guards.
    """
    ok, why = available()
    if not ok:
        return _fail("focus_app", why)
    try:
        from core import appidentity
        matches = appidentity.running(name)
        if not matches:
            return _fail("focus_app", f"nothing called {name!r} appears to be running",
                         target=name)
        if appidentity.focus(matches[0]):
            return Act(ok=True, action="focus_app", target=name,
                       detail="window raised")
        return _fail("focus_app",
                     "the window could not be raised; the system refused the "
                     "request", target=name)
    except Exception as e:
        return _fail("focus_app", f"the window could not be raised: {e}", target=name)


# ---------------------------------------------------------------------------
# Self test — `python -m core.screenact`
#
# It moves the mouse and it never presses anything. That is the only honest way
# to check aim: a probe that clicks to prove it can click has already done the
# thing you were trying to find out whether it should do.
# ---------------------------------------------------------------------------
def _self_test() -> None:
    from core import screenview

    ok, why = available()
    print(f"actuation available: {ok}" + (f" ({why})" if why else ""))
    print(f"platform key mapping: ctrl+s -> "
          f"{'+'.join(normalise_key(k) for k in ('ctrl', 's'))}")
    print(f"                      cmd+q  -> "
          f"{'+'.join(normalise_key(k) for k in ('cmd', 'q'))}")
    if not ok:
        return

    view = screenview.look()
    print(f"\n{view.summary()}")

    buttons = [el for el in view.elements if el.interactable]
    if not buttons:
        print("nothing interactable to aim at; open a window with buttons in it")
        return

    # A named control of ordinary size. Picking the LARGEST was the first
    # version and it picked a full-window content surface every time, which is
    # exactly the target this module warns about rather than a fair test of aim.
    named = [el for el in buttons if el.label and el.area < 120_000] or buttons
    biggest = max(named, key=lambda el: el.area)
    print(f"\naiming at [{biggest.eid}] {biggest.role} {biggest.label[:50]!r} "
          f"rect={biggest.rect}")
    result = hover(biggest)
    print(f"  {result}")

    print("\nguards (nothing is clicked):")
    disabled = Element(999, screenview.ROLE_BUTTON, "pretend", "", 10, 10, 40, 20,
                       enabled=False)
    print(f"  disabled control -> {click(disabled)}")
    secret = Element(998, screenview.ROLE_EDIT, "pretend", "", 10, 10, 40, 20,
                     protected=True)
    print(f"  secret field     -> {type_text('hunter2', target=secret)}")
    offscreen = Element(997, screenview.ROLE_BUTTON, "pretend", "",
                        -5000, -5000, 40, 20)
    print(f"  off screen       -> {click(offscreen)}")

    # Resolved but NOT clicked. A self test that proves it can click by
    # clicking has already done the thing you were checking whether it should
    # do, and at these coordinates that would be a click on the user's desktop.
    guessed = Point(120, 120, origin="vision", label="a box a model chose")
    resolved, refusal = _resolve(guessed, "click")
    verdict = refusal.error if refusal else f"allowed, origin={resolved.origin}"
    print(f"  guessed point    -> {verdict}   [resolved only, not clicked]")


if __name__ == "__main__":
    _self_test()
