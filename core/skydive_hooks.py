"""
core/skydive_hooks.py — Tagged Win32 low-level keyboard/mouse takeover & panic hooks.

Pattern adapted from FreeFall (MIT License, Copyright (c) walidboulanouar/freefall,
`src/freefall/act/interrupt_win.py`):
  - Listen-only `WH_KEYBOARD_LL` (13) and `WH_MOUSE_LL` (14) hooks always pass
    events through `CallNextHookEx` without blocking.
  - AI-injected `SendInput` events carry `SKYDIVE_INPUT_TAG` in `dwExtraInfo`
    so AI's own mouse/keyboard activity never triggers user takeover or double-Esc.
  - Any untagged physical user keyboard or mouse input while Drive (`act`) is
    active pauses Skydive immediately, even mid-action.
  - Physical double-Esc within 1.0 s triggers `on_panic("double_esc")`.
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from typing import Callable

# Sentinel tag written to KEYBDINPUT.dwExtraInfo / MOUSEINPUT.dwExtraInfo by AI input.
SKYDIVE_INPUT_TAG = 0x4D4C5638  # 'MLV8'

_VK_ESCAPE = 0x1B
_DOUBLE_ESC_WINDOW_S = 1.0

_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14
_WM_QUIT = 0x0012
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104
_WM_MOUSE_TOGGLE = 0x8001
_MOUSEMOVE_THROTTLE_S = 0.025

_MOUSE_MSG_KINDS = {
    0x0200: "mouse_move",
    0x0201: "mouse_down",
    0x0204: "mouse_down",
    0x0207: "mouse_down",
    0x020A: "scroll",
    0x020B: "mouse_down",
    0x020E: "scroll",
}

# Pure modifier keys ignored by themselves for toggle chords (Ctrl+Shift+Space).
_TOGGLE_MODIFIER_VKS = {0x10, 0x11, 0xA0, 0xA1, 0xA2, 0xA3}


class TakeoverMonitor:
    """Platform-independent state machine evaluating tagged vs physical input events."""

    def __init__(
        self,
        *,
        on_panic: Callable[[str], None] | None = None,
        on_takeover: Callable[[str], None] | None = None,
        should_watch_takeover: Callable[[], bool] | None = None,
        double_esc_window_s: float = _DOUBLE_ESC_WINDOW_S,
        mouse_move_threshold_px: float = 12.0,
    ):
        self._on_panic = on_panic
        self._on_takeover = on_takeover
        self._should_watch = should_watch_takeover or (lambda: False)
        self._double_esc_window_s = float(double_esc_window_s)
        self._mouse_threshold_px = float(mouse_move_threshold_px)
        self._lock = threading.Lock()
        self._last_esc_ts: float = 0.0
        self._last_phys_mouse: tuple[int, int] | None = None

    def reset_mouse_anchor(self) -> None:
        with self._lock:
            self._last_phys_mouse = None

    def handle_key_down(self, vk: int, *, tagged: bool, now: float | None = None) -> str | None:
        """Process a key-down event. Returns 'panic', 'takeover', or None."""
        if tagged:
            return None

        t = time.monotonic() if now is None else float(now)
        if int(vk) == _VK_ESCAPE:
            fire_panic = False
            with self._lock:
                if self._last_esc_ts > 0.0 and (t - self._last_esc_ts) <= self._double_esc_window_s:
                    self._last_esc_ts = 0.0
                    fire_panic = True
                else:
                    self._last_esc_ts = t
            if fire_panic:
                if self._on_panic is not None:
                    self._on_panic("double_esc")
                return "panic"
            return None

        if int(vk) in _TOGGLE_MODIFIER_VKS:
            return None

        if self._safe_should_watch():
            if self._on_takeover is not None:
                self._on_takeover("keyboard_override")
            return "takeover"
        return None

    def handle_mouse_event(
        self,
        kind: str,
        *,
        tagged: bool,
        x: int = 0,
        y: int = 0,
    ) -> str | None:
        """Process a mouse event. Returns 'takeover' or None."""
        if tagged:
            with self._lock:
                self._last_phys_mouse = None
            return None

        if not self._safe_should_watch():
            with self._lock:
                self._last_phys_mouse = None
            return None

        if kind in ("mouse_down", "scroll"):
            if self._on_takeover is not None:
                self._on_takeover("mouse_override")
            return "takeover"

        if kind == "mouse_move":
            moved = False
            with self._lock:
                if self._last_phys_mouse is None:
                    self._last_phys_mouse = (int(x), int(y))
                else:
                    dist = math.hypot(int(x) - self._last_phys_mouse[0], int(y) - self._last_phys_mouse[1])
                    if dist >= self._mouse_threshold_px:
                        self._last_phys_mouse = None
                        moved = True
            if moved:
                if self._on_takeover is not None:
                    self._on_takeover("mouse_override")
                return "takeover"
        return None

    def _safe_should_watch(self) -> bool:
        try:
            return bool(self._should_watch())
        except Exception:
            return False


def _post_thread_message(tid: int, msg: int, wparam: int = 0, lparam: int = 0) -> bool:
    """Typed PostThreadMessageW wrapper avoiding 64-bit WPARAM/LPARAM truncation."""
    if sys.platform != "win32" or not tid:
        return False
    try:
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.PostThreadMessageW.argtypes = [
            wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]
        u32.PostThreadMessageW.restype = wintypes.BOOL
        return bool(u32.PostThreadMessageW(int(tid), int(msg), int(wparam), int(lparam)))
    except Exception:
        return False


class Win32LowLevelHook:
    """Runs listen-only WH_KEYBOARD_LL + WH_MOUSE_LL on a dedicated Win32 message thread."""

    def __init__(self, monitor: TakeoverMonitor, *, initial_mouse_watch: bool = False):
        self._monitor = monitor
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self._active = False
        self._mouse_hook_active = False
        self._want_mouse_watch = bool(initial_mouse_watch)
        self._stop = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def mouse_hook_active(self) -> bool:
        return self._mouse_hook_active

    def set_mouse_watch(self, enabled: bool) -> None:
        """Dynamically attach/detach WH_MOUSE_LL so idle desktop mouse has zero Python hook lag."""
        want = bool(enabled)
        self._want_mouse_watch = want
        tid = self._thread_id
        if sys.platform == "win32" and tid and self._active:
            _post_thread_message(tid, _WM_MOUSE_TOGGLE, 1 if want else 0, 0)

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        self.stop()
        self._stop = False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="skydive-ll-hook", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.5)
        return self._active

    def stop(self) -> None:
        self._stop = True
        tid = self._thread_id
        if sys.platform == "win32" and tid:
            _post_thread_message(tid, _WM_QUIT, 0, 0)
        t, self._thread = self._thread, None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._active = False
        self._thread_id = 0

    def _run(self) -> None:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        lresult_t = ctypes.c_ssize_t
        ulong_ptr_t = ctypes.c_size_t

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ulong_ptr_t),
            ]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", wintypes.POINT),
                ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ulong_ptr_t),
            ]

        hook_proc_t = ctypes.WINFUNCTYPE(lresult_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, hook_proc_t, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = lresult_t
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        self._thread_id = int(kernel32.GetCurrentThreadId())
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        def kbd_cb(n_code, wparam, lparam):
            if n_code >= 0 and int(wparam) in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                try:
                    info = KBDLLHOOKSTRUCT.from_address(int(lparam))
                    self._monitor.handle_key_down(
                        int(info.vkCode),
                        tagged=(int(info.dwExtraInfo) == SKYDIVE_INPUT_TAG),
                    )
                except Exception:
                    pass
            return user32.CallNextHookEx(None, n_code, wparam, lparam)

        last_move_ts = 0.0

        def mouse_cb(n_code, wparam, lparam):
            nonlocal last_move_ts
            if n_code >= 0:
                wp = int(wparam)
                if wp == 0x0200:
                    now_m = time.monotonic()
                    if (now_m - last_move_ts) < _MOUSEMOVE_THROTTLE_S:
                        return user32.CallNextHookEx(None, n_code, wparam, lparam)
                    last_move_ts = now_m
                kind = _MOUSE_MSG_KINDS.get(wp)
                if kind is not None:
                    try:
                        info = MSLLHOOKSTRUCT.from_address(int(lparam))
                        self._monitor.handle_mouse_event(
                            kind,
                            tagged=(int(info.dwExtraInfo) == SKYDIVE_INPUT_TAG),
                            x=int(info.pt.x),
                            y=int(info.pt.y),
                        )
                    except Exception:
                        pass
            return user32.CallNextHookEx(None, n_code, wparam, lparam)

        kbd_ref = hook_proc_t(kbd_cb)
        mouse_ref = hook_proc_t(mouse_cb)
        hk_kbd = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, kbd_ref, None, 0)
        hk_mouse = user32.SetWindowsHookExW(_WH_MOUSE_LL, mouse_ref, None, 0) if self._want_mouse_watch else None
        self._mouse_hook_active = bool(hk_mouse)
        self._active = bool(hk_kbd)
        self._ready.set()

        if self._active and not self._stop:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if int(msg.message) == _WM_MOUSE_TOGGLE:
                    want = bool(msg.wParam)
                    if want and not hk_mouse:
                        hk_mouse = user32.SetWindowsHookExW(_WH_MOUSE_LL, mouse_ref, None, 0)
                        self._mouse_hook_active = bool(hk_mouse)
                    elif not want and hk_mouse:
                        user32.UnhookWindowsHookEx(hk_mouse)
                        hk_mouse = None
                        self._mouse_hook_active = False
                        self._monitor.reset_mouse_anchor()

        if hk_kbd:
            user32.UnhookWindowsHookEx(hk_kbd)
        if hk_mouse:
            user32.UnhookWindowsHookEx(hk_mouse)
        self._mouse_hook_active = False
        self._active = False
