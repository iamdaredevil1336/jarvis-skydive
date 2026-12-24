"""
core/platform_support.py — what this particular machine can actually let the
assistant do, and what it cannot.

WHY THIS EXISTS
    "It doesn't work properly on Linux" and "it's bad on macOS" were reported
    for a long time without anybody being able to say WHICH part failed. The
    answer turns out to be the same in both cases, and it is not a bug in any
    one file: on some systems the operating system refuses to let any program
    drive the keyboard, the mouse or the screen, and everything built on top of
    that then fails silently.

    LINUX / WAYLAND
        Wayland is the default session on Ubuntu 22.04 and later, on Fedora,
        and on current GNOME and KDE. It has no equivalent of X11's "any client
        may synthesise input anywhere" — that was the security hole it was
        designed to close. So `pyautogui` cannot type or click, `mss` cannot
        capture the screen, and `xdotool` and `wmctrl` do nothing. None of them
        raises: they return success and have no effect, which is the worst
        possible failure and precisely why this reads as "the assistant is
        broken" rather than "the platform does not permit this".

    macOS / PERMISSIONS
        Driving the keyboard needs Accessibility, and capturing the screen
        needs Screen Recording. Both are off until the user grants them in
        System Settings, and until then the same APIs return success and do
        nothing.

WHAT THIS MODULE DOES ABOUT IT
    It does not fix any of that — none of it is fixable from inside the app.
    It makes it VISIBLE: the limits are reported to the user in the activity
    log, and, more importantly, to the MODEL through `_describe_limits`, so the
    assistant says "I can't drive the screen in this session, because Wayland
    does not allow it" instead of cheerfully reporting a click that never
    happened.

    That is the same rule the rest of this release follows: never claim an
    outcome that was not observed. A platform that forbids the action is just
    another thing that was not observed.
"""
from __future__ import annotations

import os
import platform
import shutil
import threading
from dataclasses import dataclass, field


_DPI_LOCK = threading.Lock()
_DPI_MODE: str = ""


def ensure_dpi_awareness() -> str:
    """Lock Windows process DPI awareness to Per-Monitor V2 when available.

    Idempotent and cross-platform safe (returns ``'native'`` off Windows).
    Prevents ``GetSystemMetrics`` / ``GetCursorPos`` / ``GetWindowRect`` /
    ``UIA`` from reporting DPI-virtualized (e.g. 125%-scaled 1536x960) values
    while ``mss`` reports physical coordinates (1920x1200).
    """
    global _DPI_MODE
    if platform.system() != "Windows":
        return "native"
    with _DPI_LOCK:
        if _DPI_MODE:
            return _DPI_MODE
        mode = ""
        try:
            import ctypes

            user32 = ctypes.WinDLL("user32", use_last_error=False)
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (DPI_AWARENESS_CONTEXT)-4
            try:
                user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
                user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
                if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                    mode = "per_monitor_v2"
            except Exception:
                pass

            if not mode:
                try:
                    shcore = ctypes.WinDLL("shcore", use_last_error=False)
                    # PROCESS_PER_MONITOR_DPI_AWARE == 2; S_OK == 0, E_ACCESSDENIED == -2147024891
                    hr = int(shcore.SetProcessDpiAwareness(2))
                    if hr == 0:
                        mode = "per_monitor_v1"
                except Exception:
                    pass

            if not mode:
                try:
                    if hasattr(user32, "GetThreadDpiAwarenessContext") and hasattr(user32, "GetAwarenessFromDpiAwarenessContext"):
                        ctx = user32.GetThreadDpiAwarenessContext()
                        aw = int(user32.GetAwarenessFromDpiAwarenessContext(ctx))
                        mode = {2: "per_monitor", 1: "system", 0: "unaware"}.get(aw, "")
                except Exception:
                    pass

            if not mode or mode == "unaware":
                try:
                    if user32.SetProcessDPIAware():
                        mode = "system"
                except Exception:
                    pass
        except Exception:
            mode = "unknown"
        _DPI_MODE = mode or "unknown"
        return _DPI_MODE


def monitor_dpi_scale(x: int = 0, y: int = 0) -> float:
    """Return Windows monitor scale factor (e.g. 1.25 at 125% scaling) for ``(x, y)``."""
    if platform.system() != "Windows":
        return 1.0
    ensure_dpi_awareness()
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        shcore = ctypes.WinDLL("shcore", use_last_error=False)
        MONITOR_DEFAULTTONEAREST = 2
        hmon = user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), MONITOR_DEFAULTTONEAREST)
        if hmon:
            dx = ctypes.c_uint(96)
            dy = ctypes.c_uint(96)
            if int(shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy))) == 0 and dx.value > 0:
                return float(dx.value) / 96.0
    except Exception:
        pass
    return 1.0


@dataclass
class Support:
    """What is possible here. Every field is a fact about THIS machine."""

    os_name: str
    can_control_input: bool = True      # type, click, hotkeys
    can_capture_screen: bool = True     # screenshots, vision
    can_focus_windows: bool = True      # raise another app's window
    notes: list[str] = field(default_factory=list)

    @property
    def fully_capable(self) -> bool:
        return (self.can_control_input and self.can_capture_screen
                and self.can_focus_windows)


def _linux_session() -> str:
    """'wayland', 'x11', or '' when there is no graphical session at all."""
    session = (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower()
    if session in ("wayland", "x11"):
        return session
    # XDG_SESSION_TYPE is not always set — a compositor's own variable is the
    # reliable second opinion, and DISPLAY is the last one.
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return ""


def detect() -> Support:
    """Work out what this machine permits. Never raises, never blocks.

    Deliberately cheap — environment variables and `shutil.which` — because it
    runs at startup and because the expensive way to find out is to try the
    action and watch it silently do nothing, which is the problem.
    """
    system = platform.system()

    if system == "Windows":
        return Support(os_name="Windows")

    if system == "Darwin":
        support = Support(os_name="macOS")
        # There is no reliable way to READ the Accessibility permission without
        # a native extension, so this cannot be a hard answer — it is a warning
        # attached to the thing people actually get wrong.
        support.notes.append(
            "macOS asks for two permissions before an assistant can drive the "
            "computer: Accessibility (to type and click) and Screen Recording "
            "(to see the screen), both under System Settings > Privacy & "
            "Security. Until they are granted, those actions appear to succeed "
            "and do nothing."
        )
        return support

    # ── Linux ────────────────────────────────────────────────────────────────
    session = _linux_session()
    support = Support(os_name="Linux")

    if not session:
        support.can_control_input = False
        support.can_capture_screen = False
        support.can_focus_windows = False
        support.notes.append(
            "No graphical session was found, so nothing on this machine can be "
            "typed, clicked, captured or focused. Voice, memory, files and the "
            "web still work."
        )
        return support

    if session == "wayland":
        # The whole point of Wayland is that one client cannot drive another.
        # XWayland covers apps that ask for X11, but synthetic input into
        # native Wayland windows is not available to us at all.
        support.can_control_input = False
        support.can_capture_screen = False
        support.can_focus_windows = False
        support.notes.append(
            "This is a Wayland session, which does not let one program type, "
            "click, capture the screen or raise another program's window — by "
            "design, not by fault. Opening applications, files, the web, "
            "memory and the whole voice pipeline are unaffected. Logging out "
            "and choosing an Xorg session at the login screen restores the "
            "rest."
        )
        return support

    # X11: everything is possible, but two small tools carry window focus.
    if not (shutil.which("xdotool") or shutil.which("wmctrl")):
        support.can_focus_windows = False
        support.notes.append(
            "Neither xdotool nor wmctrl is installed, so an application that "
            "is already running cannot be brought to the front — it will be "
            "launched again instead. Install either one to fix that."
        )
    return support


def describe_for_model(support: Support) -> list[str]:
    """The limits, phrased for `_describe_limits` in main.py.

    Written as facts about the machine rather than as refusals, because a model
    told "you cannot do X here, and this is why" explains it to the user; a
    model told "do not do X" invents a reason.
    """
    lines: list[str] = []
    if not support.can_control_input:
        lines.append(
            "- You CANNOT type, click, press keys or move the mouse in this "
            "session: this operating system does not permit one program to "
            "drive another. Do not attempt it and do not report having done "
            "it — say plainly that this machine does not allow it.")
    if not support.can_capture_screen:
        lines.append(
            "- You CANNOT see the screen in this session, for the same reason. "
            "Say so rather than describing anything.")
    if not support.can_focus_windows and support.can_control_input:
        lines.append(
            "- You cannot bring an already-running application to the front "
            "here; opening it starts another window instead.")
    return lines


def describe_for_user(support: Support) -> list[str]:
    """One line per note, for the activity log at startup."""
    return [f"SYS: {note}" for note in support.notes]
