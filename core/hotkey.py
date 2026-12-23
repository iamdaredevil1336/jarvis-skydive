"""
Push-to-talk — hold a key, speak, release.

Why this exists
---------------
Wake-word is hands-free but it is not always what you want: in a meeting, in a
noisy room, or when you simply do not feel like saying a name out loud, a key
you hold is faster and never mishears. It is also the natural way to use the
assistant while another window has focus.

How it works, and what it costs
-------------------------------
Zero new dependencies, best available mechanism per platform:

* **Windows** — `GetAsyncKeyState` polled from one small thread. This is
  deliberately *not* `RegisterHotKey`, which only reports a press: push-to-talk
  needs the release too, and it needs to work while another application has
  focus. Polling two virtual-key codes 30 times a second is a rounding error of
  CPU and needs no message loop.
* **macOS / Linux** — no portable way to read global key state without pulling
  in a new package or asking for accessibility permissions, so the chord is
  bound as an application shortcut instead: it works whenever the assistant's
  window has focus. `scope` reports which of the two you got, so the UI can say
  so honestly rather than pretending.

The class never raises. If the platform hook cannot be installed it simply
reports `scope == "window"` and the Qt shortcut carries it.
"""

from __future__ import annotations

import platform
import threading
import time
from typing import Callable

_OS = platform.system()

# The default chord. Ctrl+Space is free in most desktop environments and is the
# same finger shape on every keyboard layout, which matters for a worldwide app.
DEFAULT_CHORD = ("ctrl", "space")

# Windows virtual-key codes for the names we accept.
_VK = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "esc": 0x1B,
    "space": 0x20, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "capslock": 0x14, "insert": 0x2D,
}

# Qt key sequence text for the same chord, used by the windowed fallback.
_QT_NAME = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "esc": "Esc",
            "space": "Space", "f8": "F8", "f9": "F9", "f10": "F10",
            "capslock": "CapsLock", "insert": "Ins"}

_DOUBLE_ESC_WINDOW_S = 1.0

_POLL_HZ = 30.0
# A key has to be down this long before we call it speech. It stops a stray
# brush of the chord from opening the microphone.
_DEBOUNCE_S = 0.06


def chord_label(chord=DEFAULT_CHORD) -> str:
    """Human-readable name of the chord, for the UI and the logs."""
    return "+".join(_QT_NAME.get(k, k.title()) for k in chord)


def qt_sequence(chord=DEFAULT_CHORD) -> str:
    """The same chord as a QKeySequence string."""
    return "+".join(_QT_NAME.get(k, k.title()) for k in chord)


_EXCLUDED_MODIFIER_NAMES = ("shift", "alt", "ctrl")


def chord_matches(is_down: Callable[[int], bool], chord=DEFAULT_CHORD) -> bool:
    """Return True iff every key in `chord` is down and extra modifiers aren't.

    Prevents `Ctrl+Shift+Space` (Skydive toggle) from triggering PushToTalk
    when `PushToTalk` is bound to `Ctrl+Space`.
    """
    if not all(is_down(_VK[k]) for k in chord):
        return False
    for mod in _EXCLUDED_MODIFIER_NAMES:
        if mod not in chord and is_down(_VK[mod]):
            return False
    return True


class PushToTalk:
    """Calls `on_change(held: bool)` whenever the chord is pressed or released.

    Start it once; it is safe to start and stop repeatedly, and safe to stop a
    detector that never started.
    """

    def __init__(self, on_change: Callable[[bool], None], chord=DEFAULT_CHORD):
        self._on_change = on_change
        self._chord = tuple(chord)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._held = False
        self._scope = "window"

    # ── state ───────────────────────────────────────────────────────────────

    @property
    def held(self) -> bool:
        return self._held

    @property
    def scope(self) -> str:
        """'global' once a system-wide hook is running, else 'window'."""
        return self._scope

    @property
    def label(self) -> str:
        return chord_label(self._chord)

    # ── lifecycle ───────────────────────────────────────────────────────────

    def start(self) -> str:
        """Begin watching. Returns the scope actually achieved."""
        self.stop()
        self._stop.clear()
        if _OS == "Windows" and self._can_poll():
            self._scope = "global"
            self._thread = threading.Thread(
                target=self._poll_loop, name="push-to-talk", daemon=True)
            self._thread.start()
        else:
            self._scope = "window"
        return self._scope

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._set_held(False)

    # ── the windowed fallback drives this directly ──────────────────────────

    def set_held(self, held: bool) -> None:
        """Feed a press/release from a Qt shortcut (non-Windows, or no hook)."""
        self._set_held(bool(held))

    # ── internals ───────────────────────────────────────────────────────────

    def _can_poll(self) -> bool:
        try:
            import ctypes
            ctypes.windll.user32.GetAsyncKeyState  # noqa: B018 — presence check
            return all(k in _VK for k in self._chord)
        except Exception:
            return False

    def _set_held(self, held: bool) -> None:
        if held == self._held:
            return
        self._held = held
        try:
            self._on_change(held)
        except Exception:
            pass          # a listener fault must never kill the watcher

    def _poll_loop(self) -> None:
        import ctypes
        user32 = ctypes.windll.user32
        codes = [_VK[k] for k in self._chord]
        period = 1.0 / _POLL_HZ
        down_since = 0.0

        while not self._stop.is_set():
            try:
                # The high bit of the return value is "currently down".
                down = chord_matches(
                    lambda c: bool(user32.GetAsyncKeyState(c) & 0x8000),
                    self._chord,
                )
            except Exception:
                break     # driver or session teardown — fall back to windowed
            now = time.monotonic()
            if down:
                if down_since == 0.0:
                    down_since = now
                elif now - down_since >= _DEBOUNCE_S:
                    self._set_held(True)
            else:
                down_since = 0.0
                self._set_held(False)
            self._stop.wait(period)

        self._set_held(False)
        self._scope = "window"


class SkydiveWatcher:
    """Global Windows safety & toggle watcher for Skydive mode.

    Watches three signals at 30 Hz on Windows (zero extra dependencies):
      1. Ctrl+Shift+Space toggle chord (rising-edge triggered) -> `on_toggle()`
      2. Double-Esc within 0.85 s -> `on_panic("double_esc")`
      3. Optional cursor-position callback -> `on_mouse_poll(x, y)` for
         physical mouse-move override detection while AI is acting.
    """

    def __init__(
        self,
        *,
        on_toggle: Callable[[], None] | None = None,
        on_panic: Callable[[str], None] | None = None,
        on_mouse_poll: Callable[[int, int], None] | None = None,
        on_takeover: Callable[[str], None] | None = None,
        should_poll_mouse: Callable[[], bool] | None = None,
        toggle_chord: tuple[str, ...] = ("ctrl", "shift", "space"),
        enable_ll_hooks: bool = True,
    ):
        self._on_toggle = on_toggle
        self._on_panic = on_panic
        self._on_mouse_poll = on_mouse_poll
        self._on_takeover = on_takeover
        self._should_poll_mouse = should_poll_mouse
        self._chord = tuple(toggle_chord)
        self._enable_ll_hooks = bool(enable_ll_hooks)
        self._ll_hook = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._scope = "window"

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def toggle_label(self) -> str:
        return chord_label(self._chord)

    def start(self) -> str:
        self.stop()
        self._stop.clear()
        if _OS == "Windows" and self._can_poll():
            if self._enable_ll_hooks:
                try:
                    from core.skydive_hooks import TakeoverMonitor, Win32LowLevelHook

                    mon = TakeoverMonitor(
                        on_panic=self._on_panic,
                        on_takeover=self._on_takeover,
                        should_watch_takeover=self._should_poll_mouse,
                    )
                    hook = Win32LowLevelHook(mon)
                    if hook.start():
                        self._ll_hook = hook
                except Exception:
                    self._ll_hook = None
            self._scope = "global"
            self._thread = threading.Thread(
                target=self._poll_loop, name="skydive-watcher", daemon=True
            )
            self._thread.start()
        else:
            self._scope = "window"
        return self._scope

    def stop(self) -> None:
        self._stop.set()
        h, self._ll_hook = self._ll_hook, None
        if h is not None:
            try:
                h.stop()
            except Exception:
                pass
        t, self._thread = self._thread, None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._scope = "window"

    def set_mouse_watch(self, enabled: bool) -> None:
        h = self._ll_hook
        if h is not None:
            try:
                h.set_mouse_watch(bool(enabled))
            except Exception:
                pass

    def _can_poll(self) -> bool:
        try:
            import ctypes
            ctypes.windll.user32.GetAsyncKeyState  # noqa: B018
            return all(k in _VK for k in self._chord)
        except Exception:
            return False

    def _poll_loop(self) -> None:
        import ctypes

        class _PT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        user32 = ctypes.windll.user32
        toggle_codes = [_VK[k] for k in self._chord]
        esc_vk = _VK["esc"]
        period = 1.0 / _POLL_HZ

        toggle_down_since = 0.0
        toggle_fired = False
        esc_was_down = False
        last_esc_press = 0.0

        while not self._stop.is_set():
            try:
                toggle_down = all(user32.GetAsyncKeyState(c) & 0x8000 for c in toggle_codes)
                esc_down = bool(user32.GetAsyncKeyState(esc_vk) & 0x8000)
            except Exception:
                break

            now = time.monotonic()

            # 1) Ctrl+Shift+Space rising edge with short debounce
            if toggle_down:
                if toggle_down_since == 0.0:
                    toggle_down_since = now
                elif not toggle_fired and (now - toggle_down_since) >= _DEBOUNCE_S:
                    toggle_fired = True
                    if self._on_toggle is not None:
                        try:
                            self._on_toggle()
                        except Exception:
                            pass
            else:
                toggle_down_since = 0.0
                toggle_fired = False

            # 2) Fallback double-Esc emergency stop (when LL hook is inactive)
            if self._ll_hook is None or not self._ll_hook.active:
                if esc_down and not esc_was_down:
                    if last_esc_press > 0.0 and (now - last_esc_press) <= _DOUBLE_ESC_WINDOW_S:
                        last_esc_press = 0.0
                        if self._on_panic is not None:
                            try:
                                self._on_panic("double_esc")
                            except Exception:
                                pass
                    else:
                        last_esc_press = now
                esc_was_down = esc_down

            # 3) Fallback mouse movement polling (when LL hook is inactive)
            if (self._ll_hook is None or not self._ll_hook.active) and self._on_mouse_poll is not None:
                want_mouse = True
                if self._should_poll_mouse is not None:
                    try:
                        want_mouse = bool(self._should_poll_mouse())
                    except Exception:
                        want_mouse = False
                if want_mouse:
                    try:
                        pt = _PT()
                        if user32.GetCursorPos(ctypes.byref(pt)):
                            self._on_mouse_poll(int(pt.x), int(pt.y))
                    except Exception:
                        pass

            self._stop.wait(period)

        self._scope = "window"
