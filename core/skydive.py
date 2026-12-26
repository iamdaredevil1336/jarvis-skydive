"""
core/skydive.py — Windows-native Skydive / FreeFall runtime, safety guard & capture.

Implements the non-UI half of real-time desktop assistance:
  - SkydiveController: thread-safe mode state (off / guide / act / dry_run),
    panic release of held modifier keys, and human-mouse-override detection.
  - ScreenStreamer: change-gated mss capture scaled to <=1280x720 JPEG frames
    plus normalized [0..1000] <-> Windows logical coordinate helpers.
  - LineParser: incremental streaming line parser for action directives used
    by prompt-only / BYOM fallback pipelines.

MUST NOT import PyQt6.QtWidgets or QtGui (actions/ and core/ run on worker
threads; all overlay rendering goes through signal-backed JarvisUI methods).
"""

from __future__ import annotations

import ctypes
import io
import math
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
from PIL import Image

from memory.config_manager import (
    SKYDIVE_MODES,
    SKYDIVE_SPEEDS,
    SKYDIVE_SPEED_PROFILES,
    get_skydive_mode,
    get_skydive_speed,
    save_skydive_mode,
    save_skydive_speed,
)

# Windows virtual-key codes released during emergency stop so an interrupted
# shortcut never leaves Ctrl/Shift/Alt/Win stuck down.
_MODIFIER_VKS = (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C)
_KEYEVENTF_KEYUP = 0x0002


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_cursor_pos() -> tuple[int, int] | None:
    """Return current Windows cursor coordinates (logical pixels), or None."""
    if sys.platform != "win32":
        return None
    try:
        from core.platform_support import ensure_dpi_awareness
        ensure_dpi_awareness()
    except Exception:
        pass
    try:
        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


def release_held_modifiers() -> None:
    """Release any stuck Shift/Ctrl/Alt/Win keys and cursor confinement on Windows."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        try:
            user32.ClipCursor(None)
        except Exception:
            pass
        for vk in _MODIFIER_VKS:
            # Only emit KEYUP if the key currently reports down.
            if user32.GetAsyncKeyState(vk) & 0x8000:
                user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
    except Exception:
        pass


def _scale_rect(r: dict, scale: float) -> tuple[int, int, int, int]:
    s = float(scale) if scale and scale > 0 else 1.0
    return (
        int(round(float(r.get("left", 0)) * s)),
        int(round(float(r.get("top", 0)) * s)),
        max(0, int(round(float(r.get("width", 0)) * s))),
        max(0, int(round(float(r.get("height", 0)) * s))),
    )


def _win32_primary_physical_rect() -> dict | None:
    """Query Win32 EnumDisplayMonitors for the true MONITORINFOF_PRIMARY rect."""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes
        from core.platform_support import ensure_dpi_awareness

        ensure_dpi_awareness()
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class _MINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        proc_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )
        found: list[dict] = []

        def _cb(hmon, _hdc, _rect, _lparam):
            info = _MINFO()
            info.cbSize = ctypes.sizeof(_MINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)) and (info.dwFlags & 1):
                rc = info.rcMonitor
                found.append(
                    {
                        "left": int(rc.left),
                        "top": int(rc.top),
                        "width": int(rc.right - rc.left),
                        "height": int(rc.bottom - rc.top),
                    }
                )
                return False
            return True

        user32.EnumDisplayMonitors(None, None, proc_type(_cb), 0)
        return found[0] if found else None
    except Exception:
        return None


def monitors_logical() -> list[tuple[int, int, int, int]]:
    """Return per-display (left, top, width, height) in logical mouse coordinates."""
    try:
        from core.screenview import monitors, scale_factor

        scale = scale_factor()
        mons = monitors()
        screens = mons[1:] if len(mons) > 1 else mons
        rects = [_scale_rect(m, scale) for m in screens if m.get("width", 0) > 0 and m.get("height", 0)]
        if rects:
            return rects
    except Exception:
        pass
    return [primary_logical_rect()]


def virtual_logical_rect() -> tuple[int, int, int, int]:
    """Return the combined multi-monitor bounding rect in logical coordinates."""
    try:
        from core.screenview import scale_factor, virtual_rect

        vr = virtual_rect()
        if vr.get("width", 0) > 0 and vr.get("height", 0):
            return _scale_rect(vr, scale_factor())
    except Exception:
        pass
    return primary_logical_rect()


def primary_logical_rect() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of the primary monitor in logical pixels."""
    try:
        from core.screenview import monitor_rect, monitors, scale_factor

        scale = scale_factor()
        win_pri = _win32_primary_physical_rect()
        if win_pri is not None and win_pri.get("width", 0) > 0:
            return _scale_rect(win_pri, scale)

        mons = monitors()
        screens = mons[1:] if len(mons) > 1 else mons
        # Prefer the screen anchored at (0, 0), else first individual screen, else monitor_rect().
        for m in screens:
            if m.get("left", 0) == 0 and m.get("top", 0) == 0 and m.get("width", 0) > 0:
                return _scale_rect(m, scale)
        if screens and screens[0].get("width", 0) > 0:
            return _scale_rect(screens[0], scale)
        r = monitor_rect()
        if r.get("width", 0) > 0:
            return _scale_rect(r, scale)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            return 0, 0, int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
        except Exception:
            pass
    return 0, 0, 1920, 1080


def active_monitor_logical_rect(x: int | None = None, y: int | None = None) -> tuple[int, int, int, int]:
    """Return the logical rect of the monitor containing ``(x, y)`` or foreground window."""
    mons = monitors_logical()
    if x is not None and y is not None:
        ix, iy = int(x), int(y)
        for ml, mt, mw, mh in mons:
            if ml <= ix < ml + mw and mt <= iy < mt + mh:
                return (ml, mt, mw, mh)
    try:
        from core.screenview import _foreground, _foreground_rect, scale_factor

        _app, _title, pid, handle = _foreground()
        fl, ft, fw, fh = _foreground_rect(handle, pid, scale_factor())
        if fw > 0 and fh > 0:
            cx, cy = fl + fw // 2, ft + fh // 2
            for ml, mt, mw, mh in mons:
                if ml <= cx < ml + mw and mt <= cy < mt + mh:
                    return (ml, mt, mw, mh)
    except Exception:
        pass
    return primary_logical_rect()


def normalized_to_logical(
    x: float,
    y: float,
    w: float = 0.0,
    h: float = 0.0,
    *,
    rect: tuple[int, int, int, int] | None = None,
    monitor: tuple[int, int, int, int] | dict[str, int] | None = None,
    coord_space: str = "normalized",
    monitor_index: int | None = None,
    frame_size: tuple[int, int] | None = None,
) -> tuple[int, int, int, int]:
    """Convert `[0..1000]` normalized, resized-screenshot `image`, or `logical` coords to desktop logical px."""
    target_rect = rect
    if target_rect is None and monitor is not None:
        if isinstance(monitor, dict) and monitor.get("width") and monitor.get("height"):
            target_rect = (
                int(monitor.get("left", 0) or 0),
                int(monitor.get("top", 0) or 0),
                int(monitor["width"]),
                int(monitor["height"]),
            )
        elif isinstance(monitor, (tuple, list)) and len(monitor) == 4 and monitor[2] and monitor[3]:
            target_rect = (int(monitor[0]), int(monitor[1]), int(monitor[2]), int(monitor[3]))
    if target_rect is None:
        if monitor_index == 0:
            target_rect = virtual_logical_rect()
        elif monitor_index is not None and monitor_index >= 1:
            mons = monitors_logical()
            idx = int(monitor_index) - 1
            target_rect = mons[idx] if 0 <= idx < len(mons) else primary_logical_rect()
        else:
            target_rect = primary_logical_rect()
    left, top, width, height = target_rect
    cs = str(coord_space or "normalized").strip().lower()
    if cs == "logical":
        return int(round(x)), int(round(y)), max(0, int(round(w))), max(0, int(round(h)))
    if cs == "image" or (frame_size is not None and cs != "normalized"):
        fw = float((frame_size or (width, height))[0] or width or 1)
        fh = float((frame_size or (width, height))[1] or height or 1)
        sx = float(width) / max(1.0, fw)
        sy = float(height) / max(1.0, fh)
        return (
            int(round(left + float(x) * sx)),
            int(round(top + float(y) * sy)),
            max(0, int(round(float(w) * sx))),
            max(0, int(round(float(h) * sy))),
        )
    nx = max(0.0, min(1000.0, float(x))) / 1000.0
    ny = max(0.0, min(1000.0, float(y))) / 1000.0
    nw = max(0.0, min(1000.0, float(w))) / 1000.0
    nh = max(0.0, min(1000.0, float(h))) / 1000.0
    return (
        int(round(left + nx * width)),
        int(round(top + ny * height)),
        max(0, int(round(nw * width))),
        max(0, int(round(nh * height))),
    )


def logical_to_normalized(
    x: float,
    y: float,
    w: float = 0.0,
    h: float = 0.0,
    *,
    rect: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """Convert logical desktop coordinates to [0..1000] normalized integers."""
    left, top, width, height = rect or primary_logical_rect()
    width = max(1, width)
    height = max(1, height)
    return (
        int(round(((float(x) - left) / width) * 1000.0)),
        int(round(((float(y) - top) / height) * 1000.0)),
        max(0, int(round((float(w) / width) * 1000.0))),
        max(0, int(round((float(h) / height) * 1000.0))),
    )


_MODE_ALIASES = {
    "auto": "auto",
    "smart": "auto",
    "automode": "auto",
    "on": "auto",
    "start": "auto",
    "enable": "auto",
    "enabled": "auto",
    "guidance": "guide",
    "background": "background",
    "bg": "background",
    "uia": "background",
    "live": "act",
    "control": "act",
    "drive": "act",
    "dry": "dry_run",
    "dry-run": "dry_run",
    "dryrun": "dry_run",
    "preview": "dry_run",
    "simulate": "dry_run",
    "stop": "off",
    "disable": "off",
    "disabled": "off",
}


def normalize_skydive_mode(mode: str | None) -> str:
    raw = str(mode or "off").strip().lower()
    raw = re.sub(r"^mode\s*[:=]\s*", "", raw).replace(" ", "_")
    raw = _MODE_ALIASES.get(raw, raw)
    return raw if raw in SKYDIVE_MODES else "off"


_GUIDE_QUESTION_RE = re.compile(
    r"^\s*(?:how\s+(?:do|can|to|should)\b|where\s+(?:is|do|can)\b|"
    r"show\s+me\s+how\b|teach\s+me\b|walk\s+me\s+through\b|point\s+out\b|"
    r"which\s+(?:button|menu|tab|option)\b|what\s+(?:does|is)\b|explain\b)",
    re.I,
)
_POLITE_ACTION_Q_RE = re.compile(
    r"^\s*(?:jarvis,?\s+)?(?:can|could|would|will|please)\s+you\s+"
    r"(?!tell\b|explain\b|show\b|teach\b|describe\b)",
    re.I,
)
_PREVIEW_RE = re.compile(r"\b(?:dry[\s-]*run|preview|simulate|what\s+would\s+you\s+do)\b", re.I)


def classify_auto_route(
    utterance: str,
    *,
    uia_available: bool = False,
    prefer_background: bool = True,
    risk: str = "normal",
) -> tuple[str, str]:
    """Route a user utterance in `auto` mode into ``(intent, panel_reason)``.

    - Explanatory / ``how do I`` questions -> ``guide`` (marks & notes only).
    - Simulation / preview requests or unconfirmed destructive risk -> ``dry_run``.
    - Action requests (including polite "Can you open X?") -> ``background`` when Windows UIA is available, else ``act`` (Drive).
    """
    clean = " ".join(str(utterance or "").split()).strip()
    is_polite_action = bool(_POLITE_ACTION_Q_RE.search(clean))
    if not clean or _GUIDE_QUESTION_RE.search(clean) or (clean.endswith("?") and not is_polite_action):
        return "guide", "Auto → Guide (explanatory question)"
    if _PREVIEW_RE.search(clean):
        return "dry_run", "Auto → Dry-run (preview requested)"
    if str(risk or "normal").strip().lower() == "destructive":
        return "dry_run", "Auto → Dry-run (high-risk preview)"
    if uia_available and prefer_background and sys.platform == "win32":
        return "background", "Auto → Background (UIA without moving pointer)"
    return "act", "Auto → Drive (hands-free control)"


@dataclass
class SkydiveState:
    mode: str = "off"
    effective_mode: str = "off"  # in auto mode tracks active sub-mode: guide | act | dry_run
    paused: bool = False
    stopped_locked: bool = False  # set by emergency_stop/Stop; cleared ONLY by direct user action
    screen_sharing: bool = False
    stream_target: str = ""
    pause_reason: str = ""
    caption: str = ""
    current_step: str = ""
    transcript: str = ""
    muted: bool = False
    input_channel: str = "voice"  # "voice" | "text"
    voice_mode: str = "command"  # "command" | "dictation"
    speed: str = "balanced"  # "deliberate" | "balanced" | "fast"
    guide_color: str = "cyan"
    dry_run_steps: list[str] = field(default_factory=list)
    timing_summary: str = ""
    active_task: str = ""
    active_app: str = ""
    perception_source: str = ""
    model_name: str = ""
    mouse_activity: str = "idle"
    task_status: str = "idle"


class SkydiveController:
    """Thread-safe state machine and human-override safety guard for Skydive."""

    def __init__(
        self,
        *,
        initial_mode: str | None = None,
        persist_fn: Callable[[str], None] | None = save_skydive_mode,
    ):
        # Default to clean always-on Drive (`act`) mode unless caller specifies otherwise.
        if initial_mode is None:
            try:
                saved_m = normalize_skydive_mode(get_skydive_mode()) if persist_fn is not None else "act"
            except Exception:
                saved_m = "act"
            mode = saved_m if saved_m in SKYDIVE_MODES else "act"
        else:
            mode = str(initial_mode).strip().lower()
            if mode not in SKYDIVE_MODES:
                mode = "act"
        self._lock = threading.RLock()
        eff = "guide" if mode == "auto" else mode
        init_speed = get_skydive_speed() if persist_fn is not None else "balanced"
        self._state = SkydiveState(mode=mode, effective_mode=eff, speed=init_speed)
        self._persist_fn = persist_fn
        self._last_nonzero_mode = mode if mode != "off" else "act"

        # AI cursor tracking for physical-mouse override detection.
        self._ai_cursor: tuple[int, int] | None = None
        self._ai_acting: bool = False
        self._task_active: bool = False
        self._ai_guard_until: float = 0.0
        self._human_watch_until: float = 0.0
        self._active_monitor_rect: tuple[int, int, int, int] | None = None

        # UI / session callbacks (set by JarvisLive).
        self.on_state_change: Callable[[dict], None] | None = None
        self.on_annotate: Callable[[dict], None] | None = None
        self.on_clear_annotations: Callable[[], None] | None = None
        self.on_cursor_move: Callable[[dict], None] | None = None
        self.on_panic: Callable[[str], None] | None = None

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "mode": self._state.mode,
                "effective_mode": self._state.effective_mode,
                "paused": self._state.paused,
                "stopped_locked": self._state.stopped_locked,
                "screen_sharing": self._state.screen_sharing,
                "stream_target": self._state.stream_target,
                "pause_reason": self._state.pause_reason,
                "caption": self._state.caption,
                "current_step": self._state.current_step,
                "transcript": self._state.transcript,
                "muted": self._state.muted,
                "input_channel": self._state.input_channel,
                "voice_mode": self._state.voice_mode,
                "speed": self._state.speed,
                "guide_color": self._state.guide_color,
                "dry_run_steps": list(self._state.dry_run_steps),
                "timing_summary": self._state.timing_summary,
                "active_task": self._state.active_task,
                "active_app": self._state.active_app,
                "perception_source": self._state.perception_source,
                "model_name": self._state.model_name,
                "mouse_activity": self._state.mouse_activity,
                "task_status": self._state.task_status,
                "active": self._state.mode != "off",
            }

    @property
    def stopped_locked(self) -> bool:
        with self._lock:
            return self._state.stopped_locked

    @property
    def mode(self) -> str:
        with self._lock:
            return self._state.mode

    @property
    def effective_mode(self) -> str:
        with self._lock:
            return self._state.effective_mode

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._state.paused

    def is_active(self) -> bool:
        with self._lock:
            return self._state.mode != "off"

    def resolve_execution_mode(
        self,
        *,
        intent: str = "",
        risk: str = "normal",
        confirm_required: bool = False,
    ) -> tuple[str, bool]:
        """Resolve (effective_mode, needs_confirm) for the current action.

        In `auto` mode:
          - Safest default is `guide` (Cyan highlights only).
          - Explicit `intent='act'` executes via `act` (Green) unless high-risk.
          - High-risk / destructive tasks (`risk in ('sensitive','destructive')` or
            `confirm_required=True`) trigger a `dry_run` preview when `intent=='dry_run'`
            or enforce confirmation gate in `act`.
        """
        with self._lock:
            mode = self._state.mode
        clean_intent = str(intent or "").strip().lower()
        clean_risk = str(risk or "normal").strip().lower()

        if mode in ("guide", "dry_run", "off"):
            eff = mode
            need_conf = False
        elif mode in ("act", "background"):
            eff = mode
            need_conf = bool(confirm_required or clean_risk in ("sensitive", "destructive"))
        else:  # mode == "auto"
            if clean_intent in ("dry", "dry_run", "preview", "simulate"):
                eff = "dry_run"
                need_conf = False
            elif clean_intent in ("background", "bg", "uia"):
                if clean_risk == "destructive" and not confirm_required:
                    eff = "dry_run"
                    need_conf = True
                else:
                    eff = "background"
                    need_conf = bool(confirm_required or clean_risk in ("sensitive", "destructive"))
            elif clean_intent in ("act", "execute", "do", "click", "type", "automate", "drive"):
                if clean_risk == "destructive" and not confirm_required:
                    eff = "dry_run"
                    need_conf = True
                else:
                    eff = "act"
                    need_conf = bool(confirm_required or clean_risk in ("sensitive", "destructive"))
            else:
                # Safest default in auto mode: GUIDE (Cyan highlights, no cursor control).
                eff = "guide"
                need_conf = False

        with self._lock:
            if self._state.mode == "auto" and self._state.effective_mode != eff:
                self._state.effective_mode = eff
                snap = self.snapshot()
            else:
                snap = None
        if snap is not None:
            self._emit_state(snap)
        return eff, need_conf

    def can_act(self, *, intent: str = "") -> tuple[bool, str]:
        with self._lock:
            if self._state.stopped_locked:
                return False, "Skydive is emergency-stopped. Only direct user action can resume."
            if self._state.mode == "off":
                return False, "Skydive mode is off."
            if self._state.mode == "guide":
                return False, "Skydive is in GUIDE mode (visual annotations only)."
            if self._state.mode == "dry_run":
                return False, "Skydive is in DRY-RUN mode (actions simulated only)."
            if self._state.mode == "auto" and str(intent or "").lower() not in (
                "act", "execute", "do", "click", "type", "automate", "drive", "background", "bg", "uia"
            ):
                return False, "Skydive AUTO defaulted to GUIDE (pass intent='act' or 'background' for actuation)."
            if self._state.paused:
                reason = self._state.pause_reason or "paused by user"
                return False, f"Skydive actuation is paused ({reason})."
            return True, ""

    def set_mode(self, mode: str, *, persist: bool = True, by_user: bool = False) -> str:
        m = normalize_skydive_mode(mode)
        with self._lock:
            if self._state.stopped_locked and not by_user:
                # Emergency stop lock: tool calls (including set_mode) cannot clear it.
                return self._state.mode
            if by_user:
                self._state.stopped_locked = False
            if m != "off":
                self._last_nonzero_mode = m
            self._state.mode = m
            self._state.effective_mode = "guide" if m == "auto" else m
            self._state.paused = False
            self._state.pause_reason = ""
            if m == "off":
                self._ai_cursor = None
                self._human_watch_until = 0.0
                self._state.caption = ""
                self._state.current_step = ""
                self._state.dry_run_steps = []
                self._state.screen_sharing = False
                self._state.stream_target = ""
            elif m != "dry_run" and self._state.effective_mode != "dry_run":
                self._state.dry_run_steps = []
            snap = self.snapshot()
        if persist and self._persist_fn is not None:
            try:
                self._persist_fn(m)
            except Exception:
                pass
        if m == "off" and self.on_clear_annotations is not None:
            try:
                self.on_clear_annotations()
            except Exception:
                pass
        self._emit_state(snap)
        return m

    def toggle_active(self, preferred_mode: str | None = None, *, by_user: bool = False) -> str:
        with self._lock:
            if self._state.stopped_locked and not by_user:
                return self._state.mode
            current = self._state.mode
            target = (
                "off"
                if current != "off"
                else (preferred_mode if preferred_mode in ("auto", "guide", "background", "act", "dry_run") else self._last_nonzero_mode)
            )
        return self.set_mode(target, by_user=by_user)

    def set_active_monitor_rect(self, rect: tuple[int, int, int, int] | None) -> None:
        with self._lock:
            self._active_monitor_rect = tuple(int(v) for v in rect) if (rect and len(rect) == 4) else None

    def get_active_monitor_rect(self) -> tuple[int, int, int, int] | None:
        with self._lock:
            return self._active_monitor_rect

    def set_stream_status(self, sharing: bool, target: str = "") -> None:
        clean_target = str(target or "").strip()[:48] if sharing else ""
        with self._lock:
            changed = (
                self._state.screen_sharing != bool(sharing)
                or self._state.stream_target != clean_target
            )
            if not changed:
                return
            self._state.screen_sharing = bool(sharing)
            self._state.stream_target = clean_target
            snap = self.snapshot()
        self._emit_state(snap)

    def set_caption(self, text: str, *, task: str | None = None) -> None:
        with self._lock:
            self._state.caption = str(text or "")[:160]
            if task is not None:
                self._state.active_task = str(task or "")[:80]
            snap = self.snapshot()
        self._emit_state(snap)

    def set_step(self, step_text: str) -> None:
        clean = str(step_text or "").strip()[:140]
        with self._lock:
            if self._state.current_step == clean:
                return
            self._state.current_step = clean
            snap = self.snapshot()
        self._emit_state(snap)

    def set_transcript(self, text: str) -> None:
        clean = " ".join(str(text or "").split())[-140:]
        with self._lock:
            if self._state.transcript == clean:
                return
            self._state.transcript = clean
            snap = self.snapshot()
        self._emit_state(snap)

    def set_muted_state(self, muted: bool) -> None:
        val = bool(muted)
        with self._lock:
            if self._state.muted == val:
                return
            self._state.muted = val
            snap = self.snapshot()
        self._emit_state(snap)

    def set_voice_mode(self, voice_mode: str) -> str:
        clean = "dictation" if str(voice_mode or "").strip().lower() == "dictation" else "command"
        with self._lock:
            if self._state.voice_mode == clean:
                return clean
            self._state.voice_mode = clean
            snap = self.snapshot()
        self._emit_state(snap)
        return clean

    def set_telemetry(
        self,
        *,
        active_app: str | None = None,
        perception_source: str | None = None,
        model_name: str | None = None,
        mouse_activity: str | None = None,
        task_status: str | None = None,
    ) -> None:
        with self._lock:
            changed = False
            for attr, val, lim in (
                ("active_app", active_app, 48),
                ("perception_source", perception_source, 32),
                ("model_name", model_name, 48),
                ("mouse_activity", mouse_activity, 32),
                ("task_status", task_status, 32),
            ):
                if val is not None:
                    c = str(val).strip()[:lim]
                    if getattr(self._state, attr) != c:
                        setattr(self._state, attr, c)
                        changed = True
            if not changed:
                return
            snap = self.snapshot()
        self._emit_state(snap)

    @property
    def input_channel(self) -> str:
        with self._lock:
            return self._state.input_channel

    def set_input_channel(self, channel: str) -> str:
        ch = "text" if str(channel or "").strip().lower() == "text" else "voice"
        with self._lock:
            if self._state.input_channel == ch:
                return ch
            self._state.input_channel = ch
            snap = self.snapshot()
        self._emit_state(snap)
        return ch

    def toggle_input_channel(self) -> str:
        with self._lock:
            nxt = "text" if self._state.input_channel == "voice" else "voice"
        return self.set_input_channel(nxt)

    @property
    def speed(self) -> str:
        with self._lock:
            return self._state.speed

    def speed_profile(self) -> dict[str, float | int]:
        with self._lock:
            s = self._state.speed
        return dict(SKYDIVE_SPEED_PROFILES.get(s, SKYDIVE_SPEED_PROFILES["balanced"]))

    def set_speed(self, speed: str, *, persist: bool = True) -> str:
        s = str(speed or "balanced").strip().lower()
        if s not in SKYDIVE_SPEEDS:
            s = "balanced"
        with self._lock:
            if self._state.speed == s:
                return s
            self._state.speed = s
            snap = self.snapshot()
        if persist and self._persist_fn is not None:
            try:
                save_skydive_speed(s)
            except Exception:
                pass
        self._emit_state(snap)
        return s

    def cycle_speed(self) -> str:
        with self._lock:
            cur = self._state.speed
        idx = SKYDIVE_SPEEDS.index(cur) if cur in SKYDIVE_SPEEDS else 1
        return self.set_speed(SKYDIVE_SPEEDS[(idx + 1) % len(SKYDIVE_SPEEDS)])

    GUIDE_COLORS = ("cyan", "amber", "green", "orange", "purple", "blue")

    @property
    def guide_color(self) -> str:
        with self._lock:
            return self._state.guide_color

    def set_guide_color(self, color: str) -> str:
        c = str(color or "cyan").strip().lower()
        if not c or (c not in self.GUIDE_COLORS and not (c.startswith("#") and len(c) in (4, 7))):
            c = "cyan"
        with self._lock:
            if self._state.guide_color == c:
                return c
            self._state.guide_color = c
            snap = self.snapshot()
        self._emit_state(snap)
        return c

    def cycle_guide_color(self) -> str:
        with self._lock:
            cur = self._state.guide_color
        idx = self.GUIDE_COLORS.index(cur) if cur in self.GUIDE_COLORS else 0
        return self.set_guide_color(self.GUIDE_COLORS[(idx + 1) % len(self.GUIDE_COLORS)])

    def append_dry_run_step(self, step_text: str) -> int:
        clean = str(step_text or "").strip()[:100]
        with self._lock:
            self._state.dry_run_steps = (self._state.dry_run_steps + [clean])[-12:]
            idx = len(self._state.dry_run_steps)
            snap = self.snapshot()
        self._emit_state(snap)
        return idx

    def clear_dry_run_plan(self) -> None:
        with self._lock:
            if not self._state.dry_run_steps:
                return
            self._state.dry_run_steps = []
            snap = self.snapshot()
        self._emit_state(snap)

    def set_timing(
        self,
        *,
        capture_ms: float = 0.0,
        model_ms: float = 0.0,
        action_ms: float = 0.0,
        app_response_ms: float = 0.0,
    ) -> None:
        summary = f"cap {capture_ms:.0f}ms · llm {model_ms:.0f}ms · act {action_ms:.0f}ms · app {app_response_ms:.0f}ms"
        with self._lock:
            self._state.timing_summary = summary
            snap = self.snapshot()
        self._emit_state(snap)

    def emit_ai_cursor(
        self,
        x: int,
        y: int,
        *,
        label: str = "",
        color: str = "green",
        duration_ms: int | None = None,
        persistent: bool | None = None,
    ) -> None:
        """Notify the overlay to fly the separate AI cursor to logical desktop `(x, y)`."""
        prof = self.speed_profile()
        dur = int(prof["cursor_fly_ms"] if duration_ms is None else duration_ms)
        with self._lock:
            is_persistent = (
                bool(persistent)
                if persistent is not None
                else (self._state.mode in ("act", "auto", "background") and not self._state.stopped_locked)
            )
        cb = self.on_cursor_move
        if cb is not None:
            try:
                cb({
                    "x": int(x),
                    "y": int(y),
                    "label": str(label or "AI")[:40],
                    "color": "green" if is_persistent else str(color or "green"),
                    "duration_ms": max(40, dur),
                    "ttl_s": 0.0 if is_persistent else 4.0,
                    "persistent": is_persistent,
                })
            except Exception:
                pass

    def pause(self, reason: str = "human_override") -> dict:
        with self._lock:
            was_paused = self._state.paused
            self._state.paused = True
            self._state.pause_reason = str(reason or "paused")
            self._state.caption = f"Paused: {self._state.pause_reason.replace('_', ' ')}"
            self._human_watch_until = 0.0
            snap = self.snapshot()
        if not was_paused:
            self._emit_state(snap)
        return snap

    def resume(self, *, by_user: bool = False) -> dict:
        with self._lock:
            if self._state.stopped_locked and not by_user:
                return self.snapshot()
            self._state.stopped_locked = False
            self._state.paused = False
            self._state.pause_reason = ""
            self._state.caption = f"Resumed {self._state.mode.upper()} mode"
            snap = self.snapshot()
        self._emit_state(snap)
        return snap

    def user_resume(self) -> dict:
        """Explicit user-triggered resume (clears emergency stop lockout)."""
        return self.resume(by_user=True)

    def emergency_stop(self, reason: str = "double_esc") -> dict:
        """Immediately halt AI input, release held modifiers, lock against tool resume, and clear annotations."""
        release_held_modifiers()
        with self._lock:
            self._state.stopped_locked = True
            self._state.paused = True
            self._state.screen_sharing = False
            self._state.stream_target = ""
            self._state.pause_reason = reason
            self._state.caption = "Emergency stop — user resume required"
            self._ai_acting = False
            self._ai_cursor = None
            self._human_watch_until = 0.0
            snap = self.snapshot()
        if self.on_clear_annotations is not None:
            try:
                self.on_clear_annotations()
            except Exception:
                pass
        if self.on_panic is not None:
            try:
                self.on_panic(reason)
            except Exception:
                pass
        self._emit_state(snap)
        return snap

    @property
    def is_ai_acting(self) -> bool:
        """True while AI input is running or within its post-action settle guard."""
        now = time.monotonic()
        with self._lock:
            return self._ai_acting or now < self._ai_guard_until

    @property
    def watching_human_takeover(self) -> bool:
        """True when ACT takeover monitoring is eligible."""
        now = time.monotonic()
        with self._lock:
            return (
                self._state.mode != "off"
                and self._state.effective_mode == "act"
                and not self._state.paused
                and not self._state.stopped_locked
                and not self._ai_acting
                and now >= self._ai_guard_until
            )

    @property
    def watching_active_task_takeover(self) -> bool:
        """True ONLY while an AI task or recent AI cursor action is active (never pauses idle user mouse)."""
        now = time.monotonic()
        with self._lock:
            return (
                self._state.mode != "off"
                and self._state.effective_mode == "act"
                and not self._state.paused
                and not self._state.stopped_locked
                and not self._ai_acting
                and now >= self._ai_guard_until
                and (self._task_active or now <= self._human_watch_until)
            )

    def set_task_active(self, active: bool) -> None:
        with self._lock:
            self._task_active = bool(active)
            if not active:
                self._human_watch_until = min(self._human_watch_until, time.monotonic() + 1.0)
            snap = self.snapshot()
        self._emit_state(snap)

    def begin_ai_action(self, settle_s: float = 0.5) -> None:
        """Mark the start of an automated pointer/keyboard action."""
        with self._lock:
            self._ai_acting = True
            self._ai_guard_until = time.monotonic() + max(0.1, float(settle_s))

    def end_ai_action(self, cursor_pos: tuple[int, int] | None = None, watch_s: float = 6.0) -> None:
        """Record final cursor position after AI moves the pointer and arm override watch."""
        pos = cursor_pos if cursor_pos is not None else get_cursor_pos()
        now = time.monotonic()
        with self._lock:
            self._ai_acting = False
            self._ai_cursor = pos
            self._ai_guard_until = now + 0.18
            self._human_watch_until = now + max(1.0, float(watch_s))

    def check_human_mouse_move(self, cur_x: int, cur_y: int, *, threshold_px: float = 28.0) -> bool:
        """Return True and pause ACT mode if human physically moved the cursor away."""
        now = time.monotonic()
        should_pause = False
        with self._lock:
            if (
                self._state.mode in ("act", "auto")
                and self._state.effective_mode == "act"
                and not self._state.paused
                and not self._ai_acting
                and self._ai_cursor is not None
                and now >= self._ai_guard_until
                and now <= self._human_watch_until
            ):
                dist = math.hypot(cur_x - self._ai_cursor[0], cur_y - self._ai_cursor[1])
                if dist >= float(threshold_px):
                    should_pause = True
        if should_pause:
            self.pause("mouse_override")
            return True
        return False

    def emit_annotation(self, payload: dict) -> None:
        if self.on_annotate is not None:
            try:
                self.on_annotate(payload)
            except Exception:
                pass

    def _emit_state(self, snap: dict) -> None:
        if self.on_state_change is not None:
            try:
                self.on_state_change(snap)
            except Exception:
                pass


class ScreenStreamer:
    """Change-gated desktop screen capture producing <=1280x720 JPEG bytes."""

    def __init__(
        self,
        *,
        max_width: int = 1280,
        max_height: int = 720,
        jpeg_quality: int = 68,
        diff_threshold: float = 2.4,
        heartbeat_s: float = 12.0,
        monitor_index: int = 1,
        follow_active_monitor: bool = False,
    ):
        self.max_width = int(max_width)
        self.max_height = int(max_height)
        self.jpeg_quality = int(jpeg_quality)
        self.diff_threshold = float(diff_threshold)
        self.heartbeat_s = float(heartbeat_s)
        self.monitor_index = int(monitor_index)
        self.follow_active_monitor = bool(follow_active_monitor)
        self._prev_thumb: np.ndarray | None = None
        self._last_sent_ts: float = 0.0
        self._tls = threading.local()

    def reset(self) -> None:
        self._prev_thumb = None
        self._last_sent_ts = 0.0

    def _get_sct(self):
        import mss

        sct = getattr(self._tls, "sct", None)
        if sct is None:
            sct = mss.mss()
            self._tls.sct = sct
        return sct

    def _reset_sct(self) -> None:
        sct = getattr(self._tls, "sct", None)
        if sct is not None:
            self._tls.sct = None
            try:
                sct.close()
            except Exception:
                pass

    def close(self) -> None:
        self._reset_sct()

    def _encode_rgb_image(self, img: Image.Image) -> bytes:
        scaled = img if img.mode == "RGB" else img.convert("RGB")
        if scaled.width > self.max_width or scaled.height > self.max_height:
            scaled = scaled.copy()
            scaled.thumbnail((self.max_width, self.max_height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        scaled.save(buf, format="JPEG", quality=self.jpeg_quality)
        return buf.getvalue()

    def evaluate_image(
        self,
        img: Image.Image,
        *,
        now: float | None = None,
    ) -> tuple[bytes | None, float, bool]:
        """Return (jpeg_bytes_or_none, mad_score, changed) for a PIL RGB image.

        Exposed separately from mss so unit tests can verify diff gating and
        encoding deterministically without touching the display server.
        """
        t = time.monotonic() if now is None else float(now)
        thumb = np.asarray(img.convert("L").resize((160, 90), Image.Resampling.BILINEAR), dtype=np.int16)
        if self._prev_thumb is None:
            mad = 255.0
            changed = True
        else:
            mad = float(np.mean(np.abs(thumb - self._prev_thumb)))
            changed = mad >= self.diff_threshold

        heartbeat_due = (t - self._last_sent_ts) >= self.heartbeat_s
        if not changed and not heartbeat_due:
            return None, mad, False

        self._prev_thumb = thumb
        self._last_sent_ts = t
        return self._encode_rgb_image(img), mad, changed

    def _pick_capture_monitor(self, sct) -> tuple[dict, tuple[int, int, int, int]]:
        idx = self.monitor_index if 0 <= self.monitor_index < len(sct.monitors) else 1
        mon = sct.monitors[idx]
        rect = primary_logical_rect()
        if self.follow_active_monitor and len(sct.monitors) > 2:
            try:
                from core import screenview
                act_rect = active_monitor_logical_rect()
                cx = act_rect[0] + act_rect[2] // 2
                cy = act_rect[1] + act_rect[3] // 2
                scale = screenview.scale_factor() or 1.0
                for cand in sct.monitors[1:]:
                    cl = int(round(cand["left"] * scale))
                    ct = int(round(cand["top"] * scale))
                    cw = int(round(cand["width"] * scale))
                    ch = int(round(cand["height"] * scale))
                    if cl <= cx < cl + cw and ct <= cy < ct + ch:
                        mon = cand
                        rect = (cl, ct, cw, ch)
                        break
            except Exception:
                pass
        return mon, rect

    def capture_if_changed(self) -> tuple[bytes | None, tuple[int, int, int, int], float, bool]:
        """Capture the Windows screen via reusable mss and fast NumPy diff gating."""
        try:
            sct = self._get_sct()
            mon, rect = self._pick_capture_monitor(sct)
            shot = sct.grab(mon)
        except Exception:
            # Display lock / resolution change / stale GDI handle -> recreate mss once.
            self._reset_sct()
            sct = self._get_sct()
            mon, rect = self._pick_capture_monitor(sct)
            shot = sct.grab(mon)

        w, h = shot.size
        step_x = max(1, w // 160)
        step_y = max(1, h // 90)
        arr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(h, w, 4)
        sub = arr[::step_y, ::step_x, :3]
        # Integer luma approximation avoids allocating a full-frame PIL.Image on static frames.
        thumb = ((sub[:, :, 2].astype(np.int16) * 77 + sub[:, :, 1].astype(np.int16) * 150 + sub[:, :, 0].astype(np.int16) * 29) >> 8)
        if thumb.shape[0] > 90 or thumb.shape[1] > 160:
            thumb = thumb[:90, :160]

        now = time.monotonic()
        if self._prev_thumb is None or self._prev_thumb.shape != thumb.shape:
            mad = 255.0
            changed = True
        else:
            mad = float(np.mean(np.abs(thumb - self._prev_thumb)))
            changed = mad >= self.diff_threshold

        heartbeat_due = (now - self._last_sent_ts) >= self.heartbeat_s
        if not changed and not heartbeat_due:
            return None, rect, mad, False

        self._prev_thumb = thumb
        self._last_sent_ts = now
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return self._encode_rgb_image(img), rect, mad, changed


from core.skydive_parser import LineParser, ParseError  # noqa: E402,F401
