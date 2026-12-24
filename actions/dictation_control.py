"""
actions/dictation_control.py — Command vs Dictation Mode & Direct Voice Typing Tool.

Enables JARVIS to enter/exit Dictation Mode (typing every spoken word continuously
into the focused box with punctuation/newline formatting) or type dictated prose on request.
No Qt imports — HUD updates flow through the bound VoiceModeController / SkydiveController.
"""
from __future__ import annotations

from typing import Any

from core import outcome
from core.voice_modes import format_dictation_text, get_voice_mode


def dictation_control(parameters: dict | None = None, **kwargs: Any) -> str:
    params = parameters or {}
    action = str(params.get("action") or "status").strip().lower()
    vm = get_voice_mode()

    if action in ("start", "on", "enable", "dictation", "dictation_mode"):
        mode = vm.set_mode("dictation", by_user=True)
        return outcome.done(
            "dictation_control",
            voice_mode=mode,
            detail="Dictation Mode enabled: spoken words will be formatted and typed into the focused field until you say 'stop dictation' or switch to 'command mode'.",
        )

    if action in ("stop", "off", "disable", "command", "command_mode"):
        mode = vm.set_mode("command", by_user=True)
        return outcome.done(
            "dictation_control",
            voice_mode=mode,
            detail="Command Mode enabled: spoken input is handled as JARVIS commands.",
        )

    if action == "pause":
        vm.pause_dictation(True)
        return outcome.done("dictation_control", **vm.snapshot())

    if action == "resume":
        vm.pause_dictation(False)
        return outcome.done("dictation_control", **vm.snapshot())

    if action in ("type", "dictate", "dictate_text"):
        raw = str(params.get("text") or "")
        if not raw.strip():
            return outcome.failed("dictation_control", "No text provided to dictate.")
        formatted = format_dictation_text(raw)
        fn = vm._type_fn or vm._default_type
        res = fn(formatted)
        if res.get("ok"):
            return outcome.done("dictation_control", typed=formatted, chars=len(formatted), verified=True)
        return outcome.failed("dictation_control", str(res.get("error") or "Failed to type dictated text."))

    if action == "status":
        return outcome.done("dictation_control", **vm.snapshot())

    return outcome.failed("dictation_control", f"Unknown dictation_control action: {action!r}")


TOOL = {
    "name": "dictation_control",
    "description": (
        "Switches between COMMAND MODE and DICTATION MODE, or types dictated text into the focused input field. "
        "Use action='start' when the user says 'start dictation' / 'dictation mode' / 'type what I say', "
        "and action='stop' / 'command' to return to Command Mode."
    ),
    "brief": "Switches between Command and Dictation voice modes or types dictated text.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "start | stop | command | pause | resume | dictate | status",
            },
            "text": {
                "type": "STRING",
                "description": "Text to format and type when action='dictate'",
            },
        },
        "required": ["action"],
    },
    "handler": dictation_control,
}
