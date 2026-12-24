"""Early reversible step routing & live verbal interruption for Mark LVIII (P3.2).

Rules enforced here:
  - Acting before end-of-speech ONLY happens for clear, single-clause,
    reversible actions that also pass `assess_action(...) == "allow"`.
  - Verbal corrections mid-task ("no, the other one", "wrong button") cancel
    queued actions immediately and trigger fresh-screen replanning.
  - Stop/abort phrases trigger `emergency_stop`.
"""
from __future__ import annotations

import re
import threading
from typing import Any

from core.skydive_instant import match_instant
from core.skydive_safety import assess_action

_REVERSIBLE_ACTIONS = frozenset({
    "scroll",
    "move",
    "focus_app",
    "open",
    "clear_highlights",
    "point",
    "circle",
    "arrow",
    "highlight",
    "note",
    "say",
})

_REVERSIBLE_KEYS = frozenset({
    "ctrl+tab",
    "ctrl+shift+tab",
    "cmd+tab",
    "ctrl+equal",
    "ctrl+minus",
    "ctrl+0",
    "cmd+equal",
    "cmd+minus",
    "cmd+0",
    "alt+left",
    "alt+right",
    "cmd+left",
    "cmd+right",
    "pageup",
    "pagedown",
    "ctrl+f",
    "cmd+f",
    "esc",
})

_STOP_RE = re.compile(
    r"^(?:stop|stop\s+it|stop\s+skydive|cancel\s+everything|abort|emergency\s+stop)[.!?\s]*$",
    re.I,
)

_PAUSE_RE = re.compile(
    r"^(?:pause|hold\s+on|wait\s+a\s+second|wait\s+a\s+minute|hang\s+on)[.!?\s]*$",
    re.I,
)

_CORRECTION_RE = re.compile(
    r"\b(?:no,?\s+the\s+other|not\s+that|wrong\s+(?:one|button|tab|window|field)|"
    r"no\s+wait|actually\s+(?:click|open|pick|choose|select|use)|"
    r"instead\s+(?:click|open|pick|choose)|cancel\s+that|never\s*mind|"
    r"scroll\s+(?:more|further|down\s+more|up\s+more|back)|"
    r"keep\s+scrolling|go\s+back|try\s+again|skip\s+that)\b",
    re.I,
)

# Clause boundary marker for safe early extraction while user keeps speaking
_CLAUSE_SPLIT_RE = re.compile(r"^(.*?)(?:\s*(?:,|;|\band\s+then\b|\bthen\b)\s+)(.+)$", re.I)


def is_reversible_action(cmd: dict[str, Any]) -> bool:
    """True only if `cmd` is safe and reversible before the user stops speaking."""
    if not isinstance(cmd, dict):
        return False
    action = str(cmd.get("action") or "").strip().lower()
    if action in _REVERSIBLE_ACTIONS:
        return assess_action(action, cmd, target_text=str(cmd.get("target_text") or ""), label=str(cmd.get("label") or "")).decision == "allow"
    if action == "press":
        keys = str(cmd.get("keys") or "").strip().lower()
        if keys not in _REVERSIBLE_KEYS:
            return False
        return assess_action(action, cmd, label=str(cmd.get("label") or keys)).decision == "allow"
    return False


def classify_interruption(text: str) -> str | None:
    """Return ``'stop'``, ``'pause'``, ``'correct'``, or ``None`` for partial speech."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return None
    if _STOP_RE.match(clean):
        return "stop"
    if _PAUSE_RE.match(clean):
        return "pause"
    if _CORRECTION_RE.search(clean):
        return "correct"
    return None


class PartialSpeechRouter:
    """Tracks one in-progress user utterance and routes early reversible/correction intents."""

    def __init__(self):
        self._lock = threading.Lock()
        self._early_clause_ran: str = ""
        self._early_commands: list[dict[str, Any]] = []
        self._correction_sent_for: str = ""
        self._stop_sent: bool = False

    def reset(self) -> None:
        with self._lock:
            self._early_clause_ran = ""
            self._early_commands.clear()
            self._correction_sent_for = ""
            self._stop_sent = False

    def on_partial(
        self,
        partial_text: str,
        *,
        skydive_active: bool,
        task_running: bool,
        voice_mode: str = "command",
    ) -> dict[str, Any]:
        """Inspect streaming speech transcription before `turn_complete`."""
        clean = " ".join(str(partial_text or "").split()).strip()
        if not clean:
            return {"kind": "none"}

        with self._lock:
            intr = classify_interruption(clean)
            if intr == "stop" and (skydive_active or task_running):
                if not self._stop_sent:
                    self._stop_sent = True
                    return {"kind": "stop", "text": clean}
                return {"kind": "none"}

            if voice_mode == "dictation":
                # Suppress early navigation/scroll triggers while dictating ordinary prose.
                return {"kind": "none"}

            if intr == "pause" and (skydive_active or task_running):
                if clean != self._correction_sent_for:
                    self._correction_sent_for = clean
                    return {"kind": "pause", "text": clean}
                return {"kind": "none"}

            if intr == "correct" and task_running:
                if clean != self._correction_sent_for:
                    self._correction_sent_for = clean
                    return {"kind": "correct", "feedback": clean}
                return {"kind": "none"}

            if not skydive_active or self._early_clause_ran:
                return {"kind": "none"}

            # Only consider an early action once a complete first clause has ended
            # (e.g. "scroll down, and click settings" or "next tab then check mail")
            # OR an unambiguous complete standalone navigation phrase with delimiter/pause.
            m = _CLAUSE_SPLIT_RE.match(clean)
            if not m:
                return {"kind": "none"}
            first_clause = m.group(1).strip()
            remainder = m.group(2).strip()
            if not first_clause or not remainder:
                return {"kind": "none"}

            cmds = match_instant(first_clause)
            if not cmds:
                return {"kind": "none"}
            if not all(is_reversible_action(c) for c in cmds):
                return {"kind": "none"}

            self._early_clause_ran = first_clause
            self._early_commands = [dict(c) for c in cmds]
            return {
                "kind": "early",
                "clause": first_clause,
                "remainder": remainder,
                "commands": [dict(c) for c in cmds],
            }

    def on_final(self, full_text: str) -> dict[str, Any]:
        """Consume turn state and strip any clause already executed early."""
        clean = " ".join(str(full_text or "").split()).strip()
        with self._lock:
            prefix = self._early_clause_ran
            ran_cmds = list(self._early_commands)
            self._early_clause_ran = ""
            self._early_commands.clear()
            self._correction_sent_for = ""
            self._stop_sent = False

        if not prefix:
            return {"early_ran": False, "remaining_text": clean, "early_commands": []}

        # Strip the executed leading clause + connector so turn_complete executes only the remainder
        if clean.lower().startswith(prefix.lower()):
            tail = clean[len(prefix):].lstrip(" ,;")
            tail = re.sub(r"^(?:and\s+then|then|and)\s+", "", tail, flags=re.I).strip()
            return {"early_ran": True, "remaining_text": tail, "early_commands": ran_cmds}
        return {"early_ran": True, "remaining_text": clean, "early_commands": ran_cmds}
