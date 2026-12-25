"""
actions/chess_assistant.py — Visual + DOM Chess Board Detection & Cursor Piece Moving.

Helps users play and learn chess on Chess.com, Lichess, or any desktop chess app:
  - Maps algebraic squares (a1..h8) to exact logical screen coordinates for
    either White-at-bottom or Black-at-bottom orientation.
  - Moves pieces via click-from -> click-to (or drag) using JARVIS's AI cursor.
  - Analyzes the board on screen to suggest or play the best move.

Auto-discovered by core/action_loader.py. Zero Qt widget imports.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from core import outcome

_SQUARE_RE = re.compile(r"^[a-h][1-8]$", re.I)
_PAIR_RE = re.compile(r"\b([a-h][1-8])\b[\s\->to]*\b([a-h][1-8])\b", re.I)

# Cached board calibration so subsequent moves in the same game need no extra VLM call.
_BOARD_CACHE: dict[str, Any] = {
    "rect": None,          # (left, top, width, height) in logical px
    "bottom_side": "white",
    "window": "",
    "updated_at": 0.0,
}
_CACHE_TTL_S = 120.0


def _notify_cursor(x: int, y: int, label: str, duration_ms: int = 240) -> None:
    try:
        from actions.skydive_control import show_cursor_at
        show_cursor_at(int(x), int(y), label=label[:28], color="green", duration_ms=duration_ms)
    except Exception:
        pass


def parse_move_squares(move: str = "", from_sq: str = "", to_sq: str = "") -> tuple[str, str] | None:
    """Parse algebraic `(from_square, to_square)` from explicit args or strings like 'e2 to e4'."""
    f = str(from_sq or "").strip().lower()
    t = str(to_sq or "").strip().lower()
    if _SQUARE_RE.match(f) and _SQUARE_RE.match(t) and f != t:
        return f, t
    raw = str(move or "").strip().lower()
    m = _PAIR_RE.search(raw)
    if m:
        sq1, sq2 = m.group(1).lower(), m.group(2).lower()
        if sq1 != sq2:
            return sq1, sq2
    # Also accept compact 4-char UCI like "e2e4"
    m_uci = re.fullmatch(r"([a-h][1-8])([a-h][1-8])[qrbn]?", raw)
    if m_uci and m_uci.group(1) != m_uci.group(2):
        return m_uci.group(1), m_uci.group(2)
    return None


def square_to_point(
    square: str,
    board_rect: tuple[int, int, int, int],
    *,
    bottom_side: str = "white",
) -> tuple[int, int]:
    """Convert algebraic square ('a1'..'h8') to logical desktop center `(x, y)`."""
    sq = str(square or "").strip().lower()
    if not _SQUARE_RE.match(sq):
        raise ValueError(f"Invalid chess square: {square!r}")
    left, top, width, height = (int(board_rect[0]), int(board_rect[1]), int(board_rect[2]), int(board_rect[3]))
    if width < 32 or height < 32:
        raise ValueError(f"Board rect too small: {board_rect}")

    file_idx = ord(sq[0]) - ord("a")  # a=0 .. h=7
    rank_num = int(sq[1])             # 1 .. 8
    side = str(bottom_side or "white").strip().lower()
    if side.startswith("b"):
        col = 7 - file_idx
        row = rank_num - 1
    else:
        col = file_idx
        row = 8 - rank_num

    sq_w = width / 8.0
    sq_h = height / 8.0
    cx = int(round(left + (col + 0.5) * sq_w))
    cy = int(round(top + (row + 0.5) * sq_h))
    return cx, cy


def _capture_screen_pil():
    """Capture primary desktop monitor as `(PIL.Image, monitor_rect)`."""
    import mss
    from PIL import Image
    from core.skydive import primary_logical_rect

    mon_log = primary_logical_rect()
    with mss.mss() as sct:
        mons = sct.monitors
        target = mons[1] if len(mons) > 1 else mons[0]
        shot = sct.grab(target)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return img, target, mon_log


def _detect_board_via_cdp() -> tuple[tuple[int, int, int, int], str] | None:
    """Locate board rect & orientation directly from Chrome CDP DOM when attached."""
    try:
        from actions.browser_control import _registry

        if not _registry.has("chrome"):
            return None
        sess = _registry.get_existing("chrome")
        if sess is None:
            return None

        async def _probe():
            page = await sess._get_page()
            return await page.evaluate(
                """() => {
                    const sels = ['wc-chess-board', 'chess-board', 'cg-board', '.board'];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (!el) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 120 || r.height < 120) continue;
                        const cls = (el.className || '') + ' ' + ((el.closest && el.closest('.cg-wrap')) ? el.closest('.cg-wrap').className : '');
                        const black = /flipped|orientation-black/i.test(cls);
                        const ch = Math.max(0, (window.outerHeight || 0) - (window.innerHeight || 0));
                        const cw = Math.max(0, (window.outerWidth || 0) - (window.innerWidth || 0));
                        return {
                            left: Math.round((window.screenX || 0) + cw * 0.5 + r.left),
                            top: Math.round((window.screenY || 0) + ch + r.top),
                            width: Math.round(r.width),
                            height: Math.round(r.height),
                            bottom_side: black ? 'black' : 'white',
                        };
                    }
                    return null;
                }"""
            )

        info = sess.run(_probe(), timeout=5)
        if isinstance(info, dict) and info.get("width", 0) >= 120:
            rect = (int(info["left"]), int(info["top"]), int(info["width"]), int(info["height"]))
            return rect, str(info.get("bottom_side") or "white")
    except Exception:
        pass
    return None


def _extract_json_obj(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(raw[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _ask_vision_board(*, analyze_move: bool = False, skill_hint: str = "best") -> dict[str, Any]:
    """Ask Gemini Vision to locate the chess board [0..1000] and optionally suggest a move."""
    from core import gemini
    from core.skydive import normalized_to_logical

    img, _phys_mon, mon_log = _capture_screen_pil()
    w, h = img.size
    if max(w, h) > 1280:
        ratio = 1280.0 / float(max(w, h))
        img = img.resize((max(1, int(w * ratio)), max(1, int(h * ratio))))

    prompt = (
        "Inspect the chess board on this screen. Return ONLY valid JSON with keys:\n"
        '{"found": true/false, "board_rect": [x0, y0, x1, y1], "bottom_side": "white"|"black"'
        + (
            ', "turn": "white"|"black", "from_square": "e2", "to_square": "e4", '
            f'"san": "e4", "reason": "one short tactical/positional sentence ({skill_hint})"'
            if analyze_move
            else ""
        )
        + "}\n"
        "board_rect must be exact 0..1000 normalized coordinates tightly wrapping ONLY the 8x8 playable grid "
        "(excluding rank/file numbers outside the squares if possible)."
    )
    resp = gemini.call([prompt, img], tier=gemini.SMART, timeout_ms=25_000)
    data = _extract_json_obj(getattr(resp, "text", "") if resp is not None else "")
    if not data or not data.get("found"):
        return {"ok": False, "error": "No chess board detected clearly on screen."}

    coords = data.get("board_rect")
    if not (isinstance(coords, list) and len(coords) == 4):
        return {"ok": False, "error": "Vision response missing valid board_rect."}
    x0, y0, x1, y1 = [float(v) for v in coords]
    lx, ly, lw, lh = normalized_to_logical(x0, y0, max(1.0, x1 - x0), max(1.0, y1 - y0), rect=mon_log, coord_space="normalized")
    if lw < 80 or lh < 80:
        return {"ok": False, "error": f"Detected chess board box too small ({lw}x{lh})."}

    side = "black" if str(data.get("bottom_side") or "").strip().lower().startswith("b") else "white"
    out: dict[str, Any] = {
        "ok": True,
        "rect": (lx, ly, lw, lh),
        "bottom_side": side,
        "turn": str(data.get("turn") or side).lower(),
        "from_square": str(data.get("from_square") or "").strip().lower(),
        "to_square": str(data.get("to_square") or "").strip().lower(),
        "san": str(data.get("san") or "").strip(),
        "reason": str(data.get("reason") or "").strip(),
    }
    return out


def _get_or_detect_board(*, force: bool = False, bottom_override: str = "") -> tuple[tuple[int, int, int, int] | None, str, str]:
    """Return `(rect, bottom_side, error)` using CDP -> cache -> Vision."""
    cdp = _detect_board_via_cdp()
    if cdp is not None:
        rect, side = cdp
        if bottom_override:
            side = "black" if bottom_override.lower().startswith("b") else "white"
        _BOARD_CACHE.update({"rect": rect, "bottom_side": side, "updated_at": time.monotonic()})
        return rect, side, ""

    now = time.monotonic()
    if not force and _BOARD_CACHE["rect"] is not None and (now - float(_BOARD_CACHE["updated_at"])) < _CACHE_TTL_S:
        side = _BOARD_CACHE["bottom_side"]
        if bottom_override:
            side = "black" if bottom_override.lower().startswith("b") else "white"
        return _BOARD_CACHE["rect"], side, ""

    vis = _ask_vision_board(analyze_move=False)
    if not vis.get("ok"):
        return None, "white", str(vis.get("error") or "Could not detect chess board.")
    side = ("black" if bottom_override.lower().startswith("b") else "white") if bottom_override else vis["bottom_side"]
    _BOARD_CACHE.update({"rect": vis["rect"], "bottom_side": side, "updated_at": time.monotonic()})
    return vis["rect"], side, ""


def move_piece(
    from_square: str,
    to_square: str,
    *,
    bottom_side: str = "",
    method: str = "click",
    force_redetect: bool = False,
) -> dict[str, Any]:
    """Move a chess piece on screen from `from_square` to `to_square` using JARVIS's AI cursor."""
    from core import action_logger, screenact

    pair = parse_move_squares(from_sq=from_square, to_sq=to_square)
    if pair is None:
        return {"ok": False, "error": f"Invalid move squares: from={from_square!r}, to={to_square!r}"}
    f_sq, t_sq = pair

    rect, side, err = _get_or_detect_board(force=force_redetect, bottom_override=bottom_side)
    if rect is None:
        return {"ok": False, "error": err}

    fx, fy = square_to_point(f_sq, rect, bottom_side=side)
    tx, ty = square_to_point(t_sq, rect, bottom_side=side)

    ctrl = None
    try:
        from actions import skydive_control
        ctrl = getattr(skydive_control, "_CONTROLLER", None)
        if ctrl is not None and hasattr(ctrl, "begin_ai_action"):
            ctrl.begin_ai_action(settle_s=0.8)
    except Exception:
        ctrl = None

    try:
        use_drag = str(method or "click").strip().lower() == "drag"
        if use_drag:
            _notify_cursor(fx, fy, f"Grab {f_sq.upper()}", duration_ms=220)
            _notify_cursor(tx, ty, f"Drop {t_sq.upper()}", duration_ms=320)
            res = screenact.drag(
                screenact.Point(fx, fy, origin="chess_board", label=f_sq),
                screenact.Point(tx, ty, origin="chess_board", label=t_sq),
                duration=0.35,
            )
            ok = bool(getattr(res, "ok", False))
            err_s = getattr(res, "error", "")
        else:
            _notify_cursor(fx, fy, f"Piece {f_sq.upper()}", duration_ms=220)
            r1 = screenact.click(screenact.Point(fx, fy, origin="chess_board", label=f_sq), verify=False)
            if not getattr(r1, "ok", False):
                return {"ok": False, "error": getattr(r1, "error", "") or f"Could not click {f_sq}."}
            time.sleep(0.11)
            _notify_cursor(tx, ty, f"Move → {t_sq.upper()}", duration_ms=240)
            r2 = screenact.click(screenact.Point(tx, ty, origin="chess_board", label=t_sq), verify=False)
            ok = bool(getattr(r2, "ok", False))
            err_s = getattr(r2, "error", "")

        action_logger.log_action(
            "chess_move",
            x=tx,
            y=ty,
            origin="chess_board",
            target=f"{f_sq}->{t_sq}",
            ok=ok,
            verified=ok,
            detail=f"bottom={side} method={method}",
            error=err_s,
        )
        if not ok:
            return {"ok": False, "error": err_s or f"Failed moving {f_sq} to {t_sq}."}
        return {
            "ok": True,
            "from": f_sq,
            "to": t_sq,
            "bottom_side": side,
            "from_pt": (fx, fy),
            "to_pt": (tx, ty),
        }
    finally:
        if ctrl is not None and hasattr(ctrl, "end_ai_action"):
            try:
                ctrl.end_ai_action(cursor_pos=(tx, ty))
            except Exception:
                pass


def chess_assistant(parameters: dict, player=None, **_ctx) -> str:
    """Chess helper action: move_piece | suggest_move | play_best_move | set_board | reset_board."""
    p = parameters or {}
    action = str(p.get("action") or "suggest_move").strip().lower()

    if action == "reset_board":
        _BOARD_CACHE.update({"rect": None, "updated_at": 0.0})
        return outcome.done("chess_assistant", action="reset_board", detail="Cleared cached board coordinates.")

    if action == "set_board":
        side = "black" if str(p.get("bottom_side") or "").strip().lower().startswith("b") else "white"
        _BOARD_CACHE["bottom_side"] = side
        if _BOARD_CACHE["rect"] is None:
            rect, _, err = _get_or_detect_board(force=True, bottom_override=side)
            if rect is None:
                return outcome.failed("chess_assistant", err)
        return outcome.done("chess_assistant", action="set_board", bottom_side=side)

    if action in ("move", "move_piece", "play_move"):
        pair = parse_move_squares(
            move=str(p.get("move") or ""),
            from_sq=str(p.get("from_square") or p.get("from") or ""),
            to_sq=str(p.get("to_square") or p.get("to") or ""),
        )
        if pair is None:
            return outcome.failed("chess_assistant", "Provide from_square and to_square (e.g. from_square='e2', to_square='e4') or move='e2 to e4'.")
        res = move_piece(
            pair[0],
            pair[1],
            bottom_side=str(p.get("bottom_side") or ""),
            method=str(p.get("method") or "click"),
            force_redetect=bool(p.get("force_redetect", False)),
        )
        if res.get("ok"):
            return outcome.done("chess_assistant", action="move_piece", **res)
        return outcome.failed("chess_assistant", res.get("error") or "move_piece failed")

    if action in ("suggest", "suggest_move", "best_move", "analyze", "play_best_move"):
        vis = _ask_vision_board(analyze_move=True, skill_hint=str(p.get("style") or "strongest tactical/positional move"))
        if not vis.get("ok"):
            return outcome.failed("chess_assistant", vis.get("error") or "Could not analyze board.")
        _BOARD_CACHE.update({"rect": vis["rect"], "bottom_side": vis["bottom_side"], "updated_at": time.monotonic()})
        pair = parse_move_squares(from_sq=vis.get("from_square", ""), to_sq=vis.get("to_square", ""))
        if pair is None:
            return outcome.failed("chess_assistant", "Analyzed board, but could not parse suggested square coordinates.")

        f_sq, t_sq = pair
        fx, fy = square_to_point(f_sq, vis["rect"], bottom_side=vis["bottom_side"])
        tx, ty = square_to_point(t_sq, vis["rect"], bottom_side=vis["bottom_side"])

        if action == "play_best_move":
            mres = move_piece(f_sq, t_sq, bottom_side=vis["bottom_side"], method=str(p.get("method") or "click"))
            if not mres.get("ok"):
                return outcome.failed("chess_assistant", mres.get("error") or "Could not execute best move.")
            return outcome.done(
                "chess_assistant",
                action="play_best_move",
                san=vis.get("san", f"{f_sq}->{t_sq}"),
                from_sq=f_sq,
                to_sq=t_sq,
                reason=vis.get("reason", ""),
                verified=True,
            )

        # Highlight suggested move cleanly with AI cursor & overlay indicator without clicking.
        try:
            from actions import skydive_control
            ctrl = getattr(skydive_control, "_CONTROLLER", None)
            if ctrl is not None and hasattr(ctrl, "emit_annotation"):
                sq_w = max(24, vis["rect"][2] // 8)
                sq_h = max(24, vis["rect"][3] // 8)
                ctrl.emit_annotation({"kind": "highlight", "x": fx - sq_w // 2, "y": fy - sq_h // 2, "w": sq_w, "h": sq_h, "label": f"1. {f_sq.upper()}", "color": "cyan", "ttl_s": 8.0})
                ctrl.emit_annotation({"kind": "highlight", "x": tx - sq_w // 2, "y": ty - sq_h // 2, "w": sq_w, "h": sq_h, "label": f"2. {t_sq.upper()}", "color": "green", "ttl_s": 8.0})
        except Exception:
            pass
        _notify_cursor(fx, fy, f"Try {f_sq.upper()}→{t_sq.upper()}", duration_ms=260)
        return outcome.done(
            "chess_assistant",
            action="suggest_move",
            san=vis.get("san", f"{f_sq}->{t_sq}"),
            from_sq=f_sq,
            to_sq=t_sq,
            turn=vis.get("turn", vis["bottom_side"]),
            reason=vis.get("reason", ""),
        )

    return outcome.failed("chess_assistant", f"Unknown chess_assistant action: {action!r}")


TOOL = {
    "name": "chess_assistant",
    "description": (
        "Plays or teaches chess on screen (Chess.com, Lichess, or any chess app). "
        "Detects the 8x8 chess board, translates algebraic squares (e.g. 'e2' to 'e4') "
        "to real coordinates, moves pieces using JARVIS's AI cursor, and can analyze "
        "the position to suggest or play the best move."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "move_piece | suggest_move | play_best_move | set_board | reset_board",
            },
            "from_square": {
                "type": "STRING",
                "description": "Starting square in algebraic notation, e.g. 'e2'",
            },
            "to_square": {
                "type": "STRING",
                "description": "Destination square in algebraic notation, e.g. 'e4'",
            },
            "move": {
                "type": "STRING",
                "description": "Optional move string such as 'e2 to e4' or 'g1f3'",
            },
            "bottom_side": {
                "type": "STRING",
                "description": "Optional orientation override: 'white' or 'black'",
            },
            "method": {
                "type": "STRING",
                "description": "'click' (click piece then target square, default) | 'drag'",
            },
            "force_redetect": {
                "type": "BOOLEAN",
                "description": "Re-scan screen for the chess board instead of using cached coordinates",
            },
        },
        "required": ["action"],
    },
    "handler": chess_assistant,
}
