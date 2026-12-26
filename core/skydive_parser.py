"""
core/skydive_parser.py — Strict incremental streaming command-line parser.

Supported verbs (one command per newline, executed as soon as `\n` arrives):
  Pointer / OS input:
    move X Y | move #N
    click X Y [left|right|middle] ["label"] | click #N [left|right|middle]
    double X Y | double #N
    right X Y | right #N
    drag X1 Y1 X2 Y2 | drag #N X2 Y2
    scroll up|down|left|right [N] | scroll X Y DX DY | scroll #N up|down [N]
    type "text" | type #N "text" | type plain_text
    press KEY[+KEY]
    wait MS                         (0..30000 ms)
    open "app_or_url" | open app
    focus "app" | focus #N | focus app
  Guide / Overlay annotations:
    point X Y ["label"] | point #N ["label"]
    circle X Y R ["label"] | circle #N [R] ["label"]
    arrow X1 Y1 X2 Y2 ["label"]
    highlight X Y W H ["label"] | highlight #N ["label"]
    note [X Y | #N] "text"
    clear
  Session / Dialogue:
    say "text"
    done ["summary"]

Rejects anything malformed (missing arguments, unclosed quotes, bad numbers,
non-positive radii/sizes, unknown `#N` element ids, unknown verbs) and records
the error in `LineParser.errors` without guessing.
"""

from __future__ import annotations

import math
import re
from typing import Iterable

ALLOWED_COLORS = frozenset(
    {"cyan", "green", "amber", "red", "orange", "yellow", "blue", "purple", "pink", "white"}
)
_HEX_COLOR_RX = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_KEY_TOKEN_RX = re.compile(r"^[a-zA-Z0-9_+\-\[\]]+$")
_EID_RX = re.compile(r"^#(\d+)$")

_ALIASES = {
    "double_click": "double",
    "doubleclick": "double",
    "dblclick": "double",
    "right_click": "right",
    "rightclick": "right",
    "hover": "move",
    "mouse_move": "move",
    "hotkey": "press",
    "keypress": "press",
    "box": "highlight",
    "rect": "highlight",
    "sleep": "wait",
    "card": "note",
    "label": "note",
    "finish": "done",
}

ALL_VERBS = frozenset(
    {
        "move",
        "click",
        "double",
        "right",
        "drag",
        "scroll",
        "type",
        "press",
        "wait",
        "open",
        "focus",
        "point",
        "circle",
        "arrow",
        "highlight",
        "note",
        "clear",
        "say",
        "done",
    }
)


class ParseError(ValueError):
    """Raised internally when a command line fails strict validation."""


def _parse_float(tok: str, *, allow_negative: bool = False) -> float:
    try:
        v = float(tok)
    except (TypeError, ValueError) as exc:
        raise ParseError(f"Expected number, got {tok!r}") from exc
    if not math.isfinite(v):
        raise ParseError(f"Non-finite number {tok!r}")
    if not allow_negative and v < 0:
        raise ParseError(f"Negative coordinate {v} not allowed")
    return v


def _parse_eid(tok: str, valid_eids: set[int] | None) -> int:
    m = _EID_RX.match(tok.strip())
    if not m:
        raise ParseError(f"Invalid element id {tok!r}")
    eid = int(m.group(1))
    if valid_eids is not None and eid not in valid_eids:
        raise ParseError(f"Unknown element #{eid}")
    return eid


def _unquote(s: str) -> tuple[str, str]:
    """Parse a quoted string `"..."` (handling \\" and \\n/\\t) and return (text, rest)."""
    s = s.lstrip()
    if not s or s[0] not in ('"', "'"):
        raise ParseError("Expected quoted string")
    quote = s[0]
    out: list[str] = []
    i = 1
    escaped = False
    while i < len(s):
        ch = s[i]
        if escaped:
            if ch == "n":
                out.append("\n")
            elif ch == "t":
                out.append("\t")
            else:
                out.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == quote:
            return "".join(out), s[i + 1 :].strip()
        else:
            out.append(ch)
        i += 1
    raise ParseError("Unclosed string quote")


def _split_tokens_preserving_quotes(rest: str) -> tuple[list[str], str]:
    """Tokenize positional args before an optional trailing quoted/free label."""
    s = rest.strip()
    tokens: list[str] = []
    i = 0
    while i < len(s):
        while i < len(s) and s[i].isspace():
            i += 1
        if i >= len(s):
            break
        if s[i] in ('"', "'"):
            text, rem = _unquote(s[i:])
            tokens.append(f"\x00Q:{text}")
            s = rem
            i = 0
            continue
        start = i
        while i < len(s) and not s[i].isspace():
            i += 1
        tokens.append(s[start:i])
    return tokens, ""


def _extract_opts(tokens: list[str]) -> tuple[list[str], dict]:
    """Pull optional trailing `color=...`, `step=N`, `@id` modifiers."""
    kept: list[str] = []
    opts: dict = {}
    for tok in tokens:
        if tok.startswith("\x00Q:"):
            kept.append(tok)
            continue
        low = tok.lower()
        if low.startswith("color="):
            col = tok.split("=", 1)[1].strip()
            if col.lower() in ALLOWED_COLORS or _HEX_COLOR_RX.match(col):
                opts["color"] = col.lower() if col.lower() in ALLOWED_COLORS else col
            else:
                raise ParseError(f"Unsupported color {col!r}")
        elif low.startswith("step="):
            try:
                st = int(tok.split("=", 1)[1])
            except ValueError as exc:
                raise ParseError(f"Invalid step modifier {tok!r}") from exc
            if st < 1 or st > 99:
                raise ParseError(f"Step out of range: {st}")
            opts["step"] = st
        elif tok.startswith("@") and len(tok) > 1 and re.match(r"^@[A-Za-z0-9_-]{1,24}$", tok):
            opts["aid"] = tok[1:]
        else:
            kept.append(tok)
    return kept, opts


def _unpack_str(tok: str) -> str:
    return tok[3:] if tok.startswith("\x00Q:") else tok


def _check_bounds(x: float, y: float, bounds: tuple[float, float] | None) -> None:
    if bounds is None:
        return
    bw, bh = bounds
    if x > bw or y > bh:
        raise ParseError(f"Coordinates ({x}, {y}) exceed frame bounds ({bw}x{bh})")


class LineParser:
    """Streaming newline parser for strict Skydive/FreeFall command lines."""

    def __init__(
        self,
        *,
        valid_eids: Iterable[int] | None = None,
        frame_bounds: tuple[float, float] | None = None,
        allow_negative: bool = False,
    ):
        self._buf = ""
        self.valid_eids: set[int] | None = set(valid_eids) if valid_eids is not None else None
        self.frame_bounds = frame_bounds
        self.allow_negative = bool(allow_negative)
        self.errors: list[tuple[str, str]] = []

    def set_valid_eids(self, eids: Iterable[int] | None) -> None:
        self.valid_eids = set(eids) if eids is not None else None

    def feed(self, chunk: str) -> list[dict]:
        if not chunk:
            return []
        self._buf += chunk
        cmds: list[dict] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            parsed = self.parse_line(line)
            if parsed is not None:
                cmds.append(parsed)
        return cmds

    def flush(self) -> list[dict]:
        if not self._buf.strip():
            self._buf = ""
            return []
        parsed = self.parse_line(self._buf)
        self._buf = ""
        return [parsed] if parsed is not None else []

    def parse_line(self, raw: str) -> dict | None:
        line = (raw or "").strip()
        if not line or line.startswith("```"):
            return None
        try:
            return self._parse_strict(line)
        except ParseError as exc:
            self.errors.append((line, str(exc)))
            return None

    def _parse_strict(self, line: str) -> dict:
        parts = line.split(None, 1)
        raw_verb = parts[0].strip().lower()
        verb = _ALIASES.get(raw_verb, raw_verb)
        if verb not in ALL_VERBS:
            raise ParseError(f"Unknown verb {raw_verb!r}")
        rest = parts[1].strip() if len(parts) > 1 else ""

        if verb == "clear":
            if rest and rest.lower() not in ("annotations", "all"):
                raise ParseError(f"Unexpected arguments for clear: {rest!r}")
            return {"action": "clear_highlights"}

        if verb == "wait":
            toks, _ = _split_tokens_preserving_quotes(rest)
            if len(toks) != 1:
                raise ParseError("wait requires exactly one millisecond integer")
            try:
                ms = int(toks[0])
            except ValueError as exc:
                raise ParseError(f"Invalid wait ms {toks[0]!r}") from exc
            if ms < 0 or ms > 30000:
                raise ParseError(f"wait ms out of range (0..30000): {ms}")
            return {"action": "wait", "ms": ms}

        if verb == "press":
            if not rest:
                raise ParseError("press requires key or combo")
            toks, _ = _split_tokens_preserving_quotes(rest)
            if len(toks) != 1 or not _KEY_TOKEN_RX.match(_unpack_str(toks[0])):
                raise ParseError(f"Invalid key chord {rest!r}")
            return {"action": "press", "keys": _unpack_str(toks[0]).lower()}

        if verb in ("open", "focus", "say", "done"):
            return self._parse_text_or_target_verb(verb, rest)

        if verb == "type":
            return self._parse_type(rest)

        toks, _ = _split_tokens_preserving_quotes(rest)
        pos, opts = _extract_opts(toks)

        if verb == "move":
            out = self._parse_point_target("move", pos)
            out.update(opts)
            return out

        if verb in ("click", "double", "right"):
            return self._parse_click_like(verb, pos, opts)

        if verb == "drag":
            return self._parse_drag(pos, opts)

        if verb == "scroll":
            return self._parse_scroll(pos, opts)

        if verb == "point":
            return self._parse_point_annot(pos, opts)

        if verb == "circle":
            return self._parse_circle(pos, opts)

        if verb == "arrow":
            return self._parse_arrow(pos, opts)

        if verb == "highlight":
            return self._parse_highlight(pos, opts)

        if verb == "note":
            return self._parse_note(pos, opts)

        raise ParseError(f"Unhandled verb {verb!r}")

    def _parse_text_or_target_verb(self, verb: str, rest: str) -> dict:
        if verb == "done" and not rest:
            return {"action": "done", "summary": ""}
        if not rest:
            raise ParseError(f"{verb} requires an argument")
        if rest[0] in ('"', "'"):
            txt, rem = _unquote(rest)
            if rem:
                raise ParseError(f"Unexpected trailing text after string: {rem!r}")
            if verb == "open":
                if not txt.strip():
                    raise ParseError("open target cannot be empty")
                return {"action": "open", "target": txt.strip()}
            if verb == "focus":
                if not txt.strip():
                    raise ParseError("focus target cannot be empty")
                return {"action": "focus_app", "app_name": txt.strip()}
            if verb == "say":
                return {"action": "say", "text": txt}
            return {"action": "done", "summary": txt}

        if verb == "focus" and _EID_RX.match(rest.strip()):
            return {"action": "focus_app", "eid": _parse_eid(rest.strip(), self.valid_eids)}
        if verb == "open":
            return {"action": "open", "target": rest}
        if verb == "focus":
            return {"action": "focus_app", "app_name": rest}
        if verb == "say":
            return {"action": "say", "text": rest}
        return {"action": "done", "summary": rest}

    def _parse_type(self, rest: str) -> dict:
        if not rest:
            raise ParseError("type requires text")
        if _EID_RX.match(rest.split(None, 1)[0]):
            first, *more = rest.split(None, 1)
            eid = _parse_eid(first, self.valid_eids)
            if not more:
                raise ParseError("type #N requires text")
            txt_raw = more[0].strip()
            opts: dict = {}
            if txt_raw[0] in ('"', "'"):
                txt, rem = _unquote(txt_raw)
                if rem:
                    toks, _ = _split_tokens_preserving_quotes(rem)
                    kept, opts = _extract_opts(toks)
                    if kept:
                        raise ParseError(f"Unexpected tokens after type text: {rem!r}")
            else:
                txt = txt_raw
            if not txt:
                raise ParseError("type text cannot be empty")
            return {"action": "type", "eid": eid, "text": txt, **opts}
        if rest[0] in ('"', "'"):
            txt, rem = _unquote(rest)
            opts = {}
            if rem:
                toks, _ = _split_tokens_preserving_quotes(rem)
                kept, opts = _extract_opts(toks)
                if kept:
                    raise ParseError(f"Unexpected tokens after type text: {rem!r}")
            if not txt:
                raise ParseError("type text cannot be empty")
            return {"action": "type", "text": txt, **opts}
        return {"action": "type", "text": rest}

    def _parse_point_target(self, action: str, pos: list[str]) -> dict:
        if len(pos) == 1 and _EID_RX.match(pos[0]):
            return {"action": action, "eid": _parse_eid(pos[0], self.valid_eids)}
        if len(pos) == 2:
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            _check_bounds(x, y, self.frame_bounds)
            return {"action": action, "x": x, "y": y}
        raise ParseError(f"{action} requires X Y or #N")

    def _parse_click_like(self, verb: str, pos: list[str], opts: dict) -> dict:
        action_name = {"click": "click", "double": "double_click", "right": "right_click"}[verb]
        if not pos:
            raise ParseError(f"{verb} requires coordinates or #N")
        out: dict = {"action": action_name}
        idx = 0
        if _EID_RX.match(pos[0]):
            out["eid"] = _parse_eid(pos[0], self.valid_eids)
            idx = 1
        elif pos[0].startswith("\x00Q:"):
            target_txt = _unpack_str(pos[0]).strip()
            if not target_txt:
                raise ParseError(f"{verb} target text cannot be empty")
            out["target_text"] = target_txt
            idx = 1
        elif len(pos) >= 2:
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            _check_bounds(x, y, self.frame_bounds)
            out["x"] = x
            out["y"] = y
            idx = 2
        else:
            raise ParseError(f"{verb} requires X Y, #N, or \"target text\"")

        rem = pos[idx:]
        if verb == "click" and rem and not rem[0].startswith("\x00Q:") and rem[0].lower() in ("left", "right", "middle"):
            out["button"] = rem[0].lower()
            rem = rem[1:]
        if rem:
            label = " ".join(_unpack_str(t) for t in rem).strip()
            if label:
                out["label"] = label
        out.update(opts)
        return out

    def _parse_drag(self, pos: list[str], opts: dict) -> dict:
        if len(pos) == 3 and _EID_RX.match(pos[0]):
            eid = _parse_eid(pos[0], self.valid_eids)
            ex = _parse_float(pos[1], allow_negative=self.allow_negative)
            ey = _parse_float(pos[2], allow_negative=self.allow_negative)
            _check_bounds(ex, ey, self.frame_bounds)
            out = {"action": "drag", "eid": eid, "end_x": ex, "end_y": ey}
            out.update(opts)
            return out
        if len(pos) == 4:
            x1 = _parse_float(pos[0], allow_negative=self.allow_negative)
            y1 = _parse_float(pos[1], allow_negative=self.allow_negative)
            x2 = _parse_float(pos[2], allow_negative=self.allow_negative)
            y2 = _parse_float(pos[3], allow_negative=self.allow_negative)
            _check_bounds(x1, y1, self.frame_bounds)
            _check_bounds(x2, y2, self.frame_bounds)
            out = {"action": "drag", "x": x1, "y": y1, "end_x": x2, "end_y": y2}
            out.update(opts)
            return out
        raise ParseError("drag requires X1 Y1 X2 Y2 or #N X2 Y2")

    def _parse_scroll(self, pos: list[str], opts: dict) -> dict:
        if not pos:
            raise ParseError("scroll requires direction or X Y DX DY")
        idx = 0
        out: dict = {"action": "scroll"}
        if _EID_RX.match(pos[0]):
            out["eid"] = _parse_eid(pos[0], self.valid_eids)
            idx = 1
        elif (
            len(pos) in (3, 4)
            and pos[0].lower() not in ("up", "down", "left", "right")
            and pos[2].lower() in ("up", "down", "left", "right")
        ):
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            _check_bounds(x, y, self.frame_bounds)
            direction = pos[2].lower()
            amt = 3.0
            if len(pos) == 4:
                if pos[3].startswith("\x00Q:"):
                    lbl = _unpack_str(pos[3]).strip()
                    if lbl:
                        out["label"] = lbl
                else:
                    amt = _parse_float(pos[3], allow_negative=False)
            out["x"] = x
            out["y"] = y
            out["direction"] = direction
            out["amount"] = max(1, min(30, int(round(amt))))
            out.update(opts)
            return out
        elif len(pos) == 4 and not pos[0].lower() in ("up", "down", "left", "right"):
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            dx = _parse_float(pos[2], allow_negative=True)
            dy = _parse_float(pos[3], allow_negative=True)
            _check_bounds(x, y, self.frame_bounds)
            if dx == 0 and dy == 0:
                raise ParseError("scroll DX DY cannot both be 0")
            if abs(dy) >= abs(dx):
                out.update({"x": x, "y": y, "direction": "down" if dy > 0 else "up", "amount": max(1, min(50, int(round(abs(dy) / 100.0)) or 3)), "dx": dx, "dy": dy})
            else:
                out.update({"x": x, "y": y, "direction": "right" if dx > 0 else "left", "amount": max(1, min(50, int(round(abs(dx) / 100.0)) or 3)), "dx": dx, "dy": dy})
            out.update(opts)
            return out

        rem = pos[idx:]
        if not rem or rem[0].lower() not in ("up", "down", "left", "right") or len(rem) > 2:
            raise ParseError(f"Invalid scroll arguments: {pos!r}")
        out["direction"] = rem[0].lower()
        if len(rem) == 2:
            try:
                amt = int(rem[1])
            except ValueError as exc:
                raise ParseError(f"Invalid scroll amount {rem[1]!r}") from exc
            if amt < 1 or amt > 50:
                raise ParseError(f"Scroll amount out of range (1..50): {amt}")
            out["amount"] = amt
        else:
            out["amount"] = 3
        out.update(opts)
        return out

    def _parse_point_annot(self, pos: list[str], opts: dict) -> dict:
        out: dict = {"action": "point"}
        if pos and _EID_RX.match(pos[0]):
            out["eid"] = _parse_eid(pos[0], self.valid_eids)
            rem = pos[1:]
        elif len(pos) >= 2:
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            _check_bounds(x, y, self.frame_bounds)
            out["x"], out["y"] = x, y
            rem = pos[2:]
        else:
            raise ParseError("point requires X Y or #N")
        if rem:
            out["label"] = " ".join(_unpack_str(t) for t in rem).strip()
        out.update(opts)
        return out

    def _parse_circle(self, pos: list[str], opts: dict) -> dict:
        out: dict = {"action": "circle"}
        if pos and _EID_RX.match(pos[0]):
            out["eid"] = _parse_eid(pos[0], self.valid_eids)
            rem = pos[1:]
            if rem and not rem[0].startswith("\x00Q:"):
                try:
                    r = _parse_float(rem[0], allow_negative=False)
                    if r <= 0:
                        raise ParseError("circle radius must be > 0")
                    out["r"] = r
                    rem = rem[1:]
                except ParseError as exc:
                    if "must be > 0" in str(exc):
                        raise
        elif len(pos) >= 3:
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            r = _parse_float(pos[2], allow_negative=False)
            if r <= 0:
                raise ParseError("circle radius must be > 0")
            _check_bounds(x, y, self.frame_bounds)
            out["x"], out["y"], out["r"] = x, y, r
            rem = pos[3:]
        else:
            raise ParseError("circle requires X Y R or #N")
        if rem:
            out["label"] = " ".join(_unpack_str(t) for t in rem).strip()
        out.update(opts)
        return out

    def _parse_arrow(self, pos: list[str], opts: dict) -> dict:
        if len(pos) < 4:
            raise ParseError("arrow requires X1 Y1 X2 Y2")
        x1 = _parse_float(pos[0], allow_negative=self.allow_negative)
        y1 = _parse_float(pos[1], allow_negative=self.allow_negative)
        x2 = _parse_float(pos[2], allow_negative=self.allow_negative)
        y2 = _parse_float(pos[3], allow_negative=self.allow_negative)
        _check_bounds(x1, y1, self.frame_bounds)
        _check_bounds(x2, y2, self.frame_bounds)
        out: dict = {"action": "arrow", "x1": x1, "y1": y1, "x2": x2, "y2": y2}
        if len(pos) > 4:
            out["label"] = " ".join(_unpack_str(t) for t in pos[4:]).strip()
        out.update(opts)
        return out

    def _parse_highlight(self, pos: list[str], opts: dict) -> dict:
        out: dict = {"action": "highlight"}
        if pos and _EID_RX.match(pos[0]):
            out["eid"] = _parse_eid(pos[0], self.valid_eids)
            rem = pos[1:]
        elif len(pos) >= 4:
            x = _parse_float(pos[0], allow_negative=self.allow_negative)
            y = _parse_float(pos[1], allow_negative=self.allow_negative)
            w = _parse_float(pos[2], allow_negative=False)
            h = _parse_float(pos[3], allow_negative=False)
            if w <= 0 or h <= 0:
                raise ParseError("highlight width and height must be > 0")
            _check_bounds(x, y, self.frame_bounds)
            out["x"], out["y"], out["w"], out["h"] = x, y, w, h
            rem = pos[4:]
        else:
            raise ParseError("highlight requires X Y W H or #N")
        if rem:
            out["label"] = " ".join(_unpack_str(t) for t in rem).strip()
        out.update(opts)
        return out

    def _parse_note(self, pos: list[str], opts: dict) -> dict:
        if not pos:
            raise ParseError("note requires text")
        out: dict = {"action": "note"}
        if _EID_RX.match(pos[0]):
            out["eid"] = _parse_eid(pos[0], self.valid_eids)
            rem = pos[1:]
        elif len(pos) >= 3 and not pos[0].startswith("\x00Q:") and not pos[1].startswith("\x00Q:"):
            try:
                x = _parse_float(pos[0], allow_negative=self.allow_negative)
                y = _parse_float(pos[1], allow_negative=self.allow_negative)
                _check_bounds(x, y, self.frame_bounds)
                out["x"], out["y"] = x, y
                rem = pos[2:]
            except ParseError:
                rem = pos
        else:
            rem = pos
        text = " ".join(_unpack_str(t) for t in rem).strip()
        if not text:
            raise ParseError("note text cannot be empty")
        out["text"] = text
        out.update(opts)
        return out
