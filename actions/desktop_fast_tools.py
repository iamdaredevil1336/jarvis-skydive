"""
actions/desktop_fast_tools.py — Small, fast, atomic computer-use tools.

Exposes the 8 single-purpose tools auto-discovered via `core/action_loader.py`:
  `move`, `click`, `double_click`, `drag`, `scroll`, `type_text`,
  `press_key`, `read_screen`

All pointer/keyboard actions follow AGENTS.md strictly (no Qt widget imports),
resolve UIA/OCR/normalized/image coordinates cleanly, display JARVIS's glowing
cursor, enforce `assess_action` safety confirmations, and save annotated click
screenshots via `core.action_logger`.
"""
from __future__ import annotations

import json
from typing import Any

from actions import computer_control
from core import outcome, perception
from core.skydive_safety import wrap_untrusted_screen_text


def _act_move(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    p["action"] = "move"
    return computer_control.computer_control(p, player=player)


def _act_click(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    p["action"] = "right_click" if str(p.get("button") or "").lower() == "right" else "click"
    res = computer_control.computer_control(p, player=player)
    if p.get("target_text") and isinstance(res, str) and "status=failed" in res.lower():
        import time
        time.sleep(0.15)
        res = computer_control.computer_control(p, player=player)
    return res


def _act_double_click(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    p["action"] = "double_click"
    res = computer_control.computer_control(p, player=player)
    if p.get("target_text") and isinstance(res, str) and "status=failed" in res.lower():
        import time
        time.sleep(0.15)
        res = computer_control.computer_control(p, player=player)
    return res


def _act_drag(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    p["action"] = "drag"
    return computer_control.computer_control(p, player=player)


def _act_scroll(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    p["action"] = "scroll"
    return computer_control.computer_control(p, player=player)


def _act_type_text(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    p["action"] = "smart_type" if p.get("clear_first") else "type"
    return computer_control.computer_control(p, player=player)


def _act_press_key(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    raw = str(p.get("key") or p.get("keys") or "").strip()
    if "+" in raw and len(raw) > 1:
        p["action"] = "hotkey"
        p["keys"] = raw
    else:
        p["action"] = "press"
        p["key"] = raw or "enter"
    return computer_control.computer_control(p, player=player)


def _act_read_screen(parameters: dict, player=None, **_ctx) -> str:
    p = dict(parameters or {})
    max_lines = max(10, min(160, int(p.get("max_lines") or 80)))
    allow_ocr = bool(p.get("allow_ocr", True))
    info = perception.read_screen_text(max_lines=max_lines, allow_ocr=allow_ocr)
    payload = {
        "app": info["app"],
        "title": info["title"],
        "source": info["source"],
        "loading": info["loading"],
        "active_dialog": info["active_dialog"],
        "popups": info["popups"],
        "errors": info["errors"],
        "element_count": info["element_count"],
        "lines": info["lines"],
    }
    wrapped = wrap_untrusted_screen_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "screen")
    return outcome.done(
        "read_screen",
        app=info["app"] or "?",
        source=info["source"],
        elements=info["element_count"],
        lines=len(info["lines"]),
        data=wrapped,
    )


_COORD_PROPS: dict[str, Any] = {
    "target_text": {"type": "STRING", "description": "Visible button, link, or input text (preferred: UIA + OCR resolution)."},
    "x": {"type": "NUMBER", "description": "X coordinate (logical px by default, or 0..1000 when coord_space='normalized')."},
    "y": {"type": "NUMBER", "description": "Y coordinate (logical px by default, or 0..1000 when coord_space='normalized')."},
    "coord_space": {"type": "STRING", "description": "'logical' (default) | 'normalized' (0..1000) | 'image'."},
    "app_name": {"type": "STRING", "description": "Optional app name to focus first."},
}


TOOLS = [
    {
        "name": "move",
        "tier": "core",
        "brief": "Move mouse cursor to target_text or x,y coordinates.",
        "description": "Move the real Windows mouse cursor to a UIA/OCR target or coordinates.",
        "parameters": {"type": "OBJECT", "properties": dict(_COORD_PROPS)},
        "handler": _act_move,
    },
    {
        "name": "click",
        "tier": "core",
        "brief": "Click UI element by target_text or x,y coordinates.",
        "description": "Click a button, link, video, or control by visible target_text (UIA+OCR) or coordinates — or call with no coordinates for 'open this' at cursor. Try this first for clickable items on screen. Asks confirmation before send/delete/pay.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                **_COORD_PROPS,
                "button": {"type": "STRING", "description": "'left' (default) | 'right'"},
            },
        },
        "handler": _act_click,
    },
    {
        "name": "double_click",
        "tier": "core",
        "brief": "Double-click UI element by target_text or x,y.",
        "description": "Double-click an item, file, folder, icon, or entry by target_text or coordinates (or no args at cursor). Try this first when opening items/folders visible on screen.",
        "parameters": {"type": "OBJECT", "properties": dict(_COORD_PROPS)},
        "handler": _act_double_click,
    },
    {
        "name": "drag",
        "tier": "core",
        "brief": "Drag mouse from (x1,y1) to (x2,y2).",
        "description": "Click and drag from start (x1,y1 or target_text) to end (x2,y2 or end_text).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "x1": {"type": "NUMBER", "description": "Start X"},
                "y1": {"type": "NUMBER", "description": "Start Y"},
                "x2": {"type": "NUMBER", "description": "End X"},
                "y2": {"type": "NUMBER", "description": "End Y"},
                "target_text": {"type": "STRING", "description": "Optional start element text"},
                "end_text": {"type": "STRING", "description": "Optional destination element text"},
                "coord_space": {"type": "STRING", "description": "'logical' | 'normalized' | 'image'"},
            },
        },
        "handler": _act_drag,
    },
    {
        "name": "scroll",
        "tier": "core",
        "brief": "Scroll up, down, left, or right.",
        "description": "Scroll the active window or page up/down/left/right, optionally targeting a point or control.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "direction": {"type": "STRING", "description": "up | down | left | right"},
                "amount": {"type": "INTEGER", "description": "Scroll notches (default 3)"},
                **_COORD_PROPS,
            },
        },
        "handler": _act_scroll,
    },
    {
        "name": "type_text",
        "tier": "core",
        "brief": "Type Unicode text into the focused field or target_text.",
        "description": "Type exact text (supporting Unicode/newlines/symbols) into the focused input or a target_text control.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING", "description": "Text to type"},
                "target_text": {"type": "STRING", "description": "Optional input label/placeholder to click first"},
                "x": {"type": "NUMBER", "description": "Optional X coordinate of input box"},
                "y": {"type": "NUMBER", "description": "Optional Y coordinate of input box"},
                "coord_space": {"type": "STRING", "description": "'logical' (default) | 'normalized' (0..1000) | 'image'"},
                "app_name": {"type": "STRING", "description": "Optional window to focus first"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear existing contents first"},
            },
            "required": ["text"],
        },
        "handler": _act_type_text,
    },
    {
        "name": "press_key",
        "tier": "core",
        "brief": "Press a key or chord like enter, esc, ctrl+l.",
        "description": "Press a single key (e.g. 'enter', 'tab', 'esc') or shortcut chord (e.g. 'ctrl+l', 'ctrl+c').",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key": {"type": "STRING", "description": "Key or shortcut chord, e.g. 'enter' or 'ctrl+l'"},
                "app_name": {"type": "STRING", "description": "Optional window to focus first"},
            },
            "required": ["key"],
        },
        "handler": _act_press_key,
    },
    {
        "name": "read_screen",
        "tier": "core",
        "brief": "Read active app, title, visible UIA + OCR text, popups, and errors.",
        "description": "Inspect the active window using Windows UI Automation + OCR text extraction, returning active app, title, popups/errors, loading status, and readable lines.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "max_lines": {"type": "INTEGER", "description": "Maximum text lines to return (default 80)"},
                "allow_ocr": {"type": "BOOLEAN", "description": "Include RapidOCR screen text fusion (default true)"},
            },
        },
        "handler": _act_read_screen,
    },
]
