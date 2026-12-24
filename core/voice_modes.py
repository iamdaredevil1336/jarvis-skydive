"""
core/voice_modes.py — Clear COMMAND MODE vs DICTATION MODE & Spoken Formatting.

Ensures JARVIS distinguishes spoken computer instructions cleanly from continuous
voice-to-text dictation into whichever input field currently has focus:
  - COMMAND MODE (default): executes instructions, navigation, clicking, searching.
  - DICTATION MODE: formats natural punctuation/newlines cleanly and types every
    spoken utterance directly into the active input box without misinterpreting
    ordinary prose as desktop commands or chatting back.
"""
from __future__ import annotations

import re
import threading
from typing import Any, Callable

VOICE_MODES = ("command", "dictation")

_ENTER_DICTATION_RE = re.compile(
    r"^\s*(?:jarvis,?\s+)?(?:start|enable|enter|switch\s+to|turn\s+on)\s+dictation(?:\s+mode)?[.!?\s]*$"
    r"|^\s*(?:jarvis,?\s+)?dictation\s+mode[.!?\s]*$",
    re.I,
)
_EXIT_DICTATION_RE = re.compile(
    r"^\s*(?:jarvis,?\s+)?(?:stop|exit|disable|leave|end|turn\s+off|switch\s+(?:back\s+)?to\s+command(?:\s+mode)?)\s*(?:dictation(?:\s+mode)?)?[.!?\s]*$"
    r"|^\s*(?:jarvis,?\s+)?command\s+mode[.!?\s]*$",
    re.I,
)
_PAUSE_DICTATION_RE = re.compile(r"^\s*(?:jarvis,?\s+)?pause\s+dictation[.!?\s]*$", re.I)
_RESUME_DICTATION_RE = re.compile(r"^\s*(?:jarvis,?\s+)?resume\s+dictation[.!?\s]*$", re.I)
_EMERGENCY_STOP_RE = re.compile(
    r"^\s*(?:stop\s+everything|emergency\s+stop|abort\s+everything|stop\s+skydive)[.!?\s]*$",
    re.I,
)
_BACKSPACE_RE = re.compile(r"^\s*(?:backspace|delete\s+last\s+character|undo\s+character)[.!?\s]*$", re.I)
_DELETE_WORD_RE = re.compile(r"^\s*(?:delete\s+last\s+word|scratch\s+that)[.!?\s]*$", re.I)
_INLINE_DICTATE_RE = re.compile(
    r"^\s*(?:jarvis,?\s+)?(?:dictate|type\s+this|write\s+this|type\s+exact(?:ly)?)\s*:?\s+(.+)$",
    re.I,
)

# Spoken formatting tokens -> literal characters (ordered longest first)
_PUNCT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bnew\s+paragraph\b", re.I), "\n\n"),
    (re.compile(r"\b(?:new|next)\s+line\b", re.I), "\n"),
    (re.compile(r"\bexclamation\s+(?:mark|point)\b", re.I), "!"),
    (re.compile(r"\bquestion\s+mark\b", re.I), "?"),
    (re.compile(r"\bfull\s+stop\b|\bperiod\b", re.I), "."),
    (re.compile(r"\bcomma\b", re.I), ","),
    (re.compile(r"\bsemi\s*colon\b|\bsemicolon\b", re.I), ";"),
    (re.compile(r"\bcolon\b", re.I), ":"),
    (re.compile(r"\bopen\s+(?:double\s+)?quote\b", re.I), ' "'),
    (re.compile(r"\bclose\s+(?:double\s+)?quote\b", re.I), '"'),
    (re.compile(r"\bopen\s+paren(?:thesis)?\b", re.I), " ("),
    (re.compile(r"\bclose\s+paren(?:thesis)?\b", re.I), ")"),
    (re.compile(r"\binsert\s+tab\b|\btab\s+key\b", re.I), "\t"),
)


def format_dictation_text(raw: str, *, prev_char: str = "") -> str:
    """Apply natural punctuation, newline rules, and inter-chunk spacing to dictated speech."""
    txt = " ".join(str(raw or "").splitlines()).strip()
    if not txt:
        return ""

    for pat, repl in _PUNCT_RULES:
        txt = pat.sub(f" {repl} ", txt)

    # Collapse redundant spaces while keeping intentional newlines/tabs intact
    txt = re.sub(r"[ \t]{2,}", " ", txt)
    txt = re.sub(r" +([.,!?;:)\"])", r"\1", txt)
    txt = re.sub(r"([(\"]) +", r"\1", txt)
    txt = re.sub(r" *\n *", "\n", txt)
    txt = txt.strip(" ")

    # Capitalize start of sentence when starting fresh or right after sentence boundary / newline
    starts_sentence = prev_char in ("", "\n", "\t") or prev_char in ".!?"
    if starts_sentence:
        m = re.match(r'^([^A-Za-z]*)([a-z])(.*)$', txt, re.S)
        if m:
            txt = m.group(1) + m.group(2).upper() + m.group(3)

    # Add a single leading separator space between consecutive spoken chunks unless starting with punctuation
    if (
        prev_char
        and prev_char not in (" ", "\n", "\t", "(", '"')
        and txt
        and txt[0] not in ".,!?;:)\"\n\t "
    ):
        txt = " " + txt

    return txt


class VoiceModeController:
    """Manages active COMMAND vs DICTATION mode, VAD hints, and continuous typing."""

    def __init__(
        self,
        *,
        on_change: Callable[[dict[str, Any]], None] | None = None,
        on_vad_change: Callable[[int], None] | None = None,
        type_fn: Callable[[str], dict[str, Any]] | None = None,
        press_fn: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._mode: str = "command"
        self._dictation_paused: bool = False
        self._last_char: str = ""
        self._chars_dictated: int = 0
        self._on_change = on_change
        self._on_vad_change = on_vad_change
        self._type_fn = type_fn
        self._press_fn = press_fn

    def bind(
        self,
        *,
        on_change: Callable[[dict[str, Any]], None] | None = None,
        on_vad_change: Callable[[int], None] | None = None,
        type_fn: Callable[[str], dict[str, Any]] | None = None,
        press_fn: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            if on_change is not None:
                self._on_change = on_change
            if on_vad_change is not None:
                self._on_vad_change = on_vad_change
            if type_fn is not None:
                self._type_fn = type_fn
            if press_fn is not None:
                self._press_fn = press_fn

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def dictation_paused(self) -> bool:
        with self._lock:
            return self._dictation_paused

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "voice_mode": self._mode,
                "dictation_paused": self._dictation_paused,
                "chars_dictated": self._chars_dictated,
            }

    def set_mode(self, mode: str, *, by_user: bool = True) -> str:
        clean = str(mode or "command").strip().lower()
        if clean not in VOICE_MODES:
            clean = "command"
        with self._lock:
            prev = self._mode
            self._mode = clean
            self._dictation_paused = False
            if clean == "dictation" and prev != "dictation":
                self._last_char = ""
            snap = {
                "voice_mode": self._mode,
                "dictation_paused": self._dictation_paused,
                "chars_dictated": self._chars_dictated,
                "by_user": bool(by_user),
            }
            cb = self._on_change
            vad_cb = self._on_vad_change
        if vad_cb is not None:
            try:
                vad_cb(1500 if clean == "dictation" else 1100)
            except Exception:
                pass
        if cb is not None:
            try:
                cb(snap)
            except Exception:
                pass
        return clean

    def pause_dictation(self, paused: bool = True) -> None:
        with self._lock:
            self._dictation_paused = bool(paused)
            snap = {
                "voice_mode": self._mode,
                "dictation_paused": self._dictation_paused,
                "chars_dictated": self._chars_dictated,
            }
            cb = self._on_change
        if cb is not None:
            try:
                cb(snap)
            except Exception:
                pass

    def classify(self, text: str) -> dict[str, Any]:
        """Classify speech cleanly between mode switch, dictation editing, dictation prose, and command."""
        raw = " ".join(str(text or "").split()).strip()
        if not raw:
            return {"kind": "empty", "text": ""}

        if _EMERGENCY_STOP_RE.match(raw):
            return {"kind": "stop", "text": raw}
        if _ENTER_DICTATION_RE.match(raw):
            return {"kind": "switch_mode", "mode": "dictation", "text": raw}
        if _EXIT_DICTATION_RE.match(raw):
            return {"kind": "switch_mode", "mode": "command", "text": raw}
        if _PAUSE_DICTATION_RE.match(raw):
            return {"kind": "pause_dictation", "paused": True, "text": raw}
        if _RESUME_DICTATION_RE.match(raw):
            return {"kind": "pause_dictation", "paused": False, "text": raw}

        with self._lock:
            cur_mode = self._mode
            is_paused = self._dictation_paused
            prev_ch = self._last_char

        if cur_mode == "dictation":
            if _BACKSPACE_RE.match(raw):
                return {"kind": "edit", "op": "backspace", "text": raw}
            if _DELETE_WORD_RE.match(raw):
                return {"kind": "edit", "op": "delete_word", "text": raw}
            if is_paused:
                return {"kind": "ignored_paused", "text": raw}
            formatted = format_dictation_text(raw, prev_char=prev_ch)
            return {"kind": "dictate", "text": formatted, "raw": raw}

        # COMMAND MODE: never misroute ordinary spoken instructions ("write a Java program...") into blind keystrokes.
        m_inline = _INLINE_DICTATE_RE.match(raw)
        if m_inline:
            body = m_inline.group(1).strip()
            return {"kind": "dictate", "text": format_dictation_text(body, prev_char=""), "raw": raw, "inline": True}
        return {"kind": "command", "text": raw}

    def _default_type(self, text: str) -> dict[str, Any]:
        from core import action_logger, screenact

        r = screenact.type_text(text, target=None, clear_first=False, auto_focus=False)
        try:
            action_logger.log_action(
                "dictation_type",
                origin="dictation",
                target=f"chars={len(text)}",
                ok=bool(getattr(r, "ok", False)),
                verified=bool(getattr(r, "ok", False)),
                capture_screenshot=False,
            )
        except Exception:
            pass
        return {"ok": bool(getattr(r, "ok", False)), "error": getattr(r, "error", "")}

    def _default_press(self, keys: str) -> dict[str, Any]:
        from core import screenact

        r = screenact.press(keys)
        return {"ok": bool(getattr(r, "ok", False)), "error": getattr(r, "error", "")}

    def handle_utterance(self, text: str) -> dict[str, Any]:
        """Classify and execute Dictation/Mode switching; return `{consumed: bool, ...}`."""
        cls = self.classify(text)
        kind = cls.get("kind", "empty")
        if kind == "empty":
            return {"consumed": False, "kind": "empty"}
        if kind == "switch_mode":
            new_mode = self.set_mode(str(cls.get("mode") or "command"), by_user=True)
            return {"consumed": True, "kind": "switch_mode", "mode": new_mode}
        if kind == "pause_dictation":
            self.pause_dictation(bool(cls.get("paused", True)))
            return {"consumed": True, "kind": "pause_dictation", "paused": bool(cls.get("paused", True))}
        if kind == "edit":
            fn = self._press_fn or self._default_press
            key = "backspace" if cls.get("op") == "backspace" else "ctrl+backspace"
            res = fn(key)
            with self._lock:
                self._last_char = ""
            return {"consumed": True, "kind": "edit", "op": cls.get("op"), **res}
        if kind == "dictate":
            out_txt = str(cls.get("text") or "")
            if not out_txt:
                return {"consumed": True, "kind": "dictate", "ok": True, "typed": ""}
            fn = self._type_fn or self._default_type
            res = fn(out_txt)
            if res.get("ok"):
                with self._lock:
                    self._last_char = out_txt[-1]
                    self._chars_dictated += len(out_txt)
            return {"consumed": True, "kind": "dictate", "typed": out_txt, **res}
        if kind == "ignored_paused":
            return {"consumed": True, "kind": "ignored_paused"}
        return {"consumed": False, "kind": kind, "text": cls.get("text", "")}


_GLOBAL_VOICE_MODES: VoiceModeController | None = None
_BIND_LOCK = threading.Lock()


def bind_voice_mode(ctrl: VoiceModeController) -> VoiceModeController:
    global _GLOBAL_VOICE_MODES
    with _BIND_LOCK:
        _GLOBAL_VOICE_MODES = ctrl
        return ctrl


def get_voice_mode() -> VoiceModeController:
    global _GLOBAL_VOICE_MODES
    with _BIND_LOCK:
        if _GLOBAL_VOICE_MODES is None:
            _GLOBAL_VOICE_MODES = VoiceModeController()
        return _GLOBAL_VOICE_MODES
