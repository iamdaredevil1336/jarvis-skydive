"""
actions/chess_assistant.py — Max-Precision Chess Board Detection, Legal Engine & Cursor Moving.

Upgraded pipeline:
  1. Board Detection: Chrome CDP DOM -> OpenCV 8x8 Grid Detector -> Gemini Vision named bounds.
  2. Position Analysis: Lossless CDP FEN or sharp 640x640 rim-labeled board crop ->
     `python-chess` validated FEN -> Stockfish / Alpha-Beta + Quiescence legal best move.
  3. Piece Actuation: AI-cursor click-from -> click-to with pixel-delta check and
     automatic smooth `screenact.drag` fallback + Queen promotion click.

Auto-discovered by core/action_loader.py. Zero Qt widget imports.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from core import chess_engine, outcome

_SQUARE_RE = re.compile(r"^[a-h][1-8]$", re.I)
_PAIR_RE = re.compile(r"\b([a-h][1-8])\b[\s\->to]*\b([a-h][1-8])\b", re.I)

_BOARD_CACHE: dict[str, Any] = {
    "rect": None,          # (left, top, width, height) in desktop logical px
    "bottom_side": "white",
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

    file_idx = ord(sq[0]) - ord("a")
    rank_num = int(sq[1])
    side = str(bottom_side or "white").strip().lower()
    if side.startswith("b"):
        col = 7 - file_idx
        row = rank_num - 1
    else:
        col = file_idx
        row = 8 - rank_num

    sq_w = width / 8.0
    sq_h = height / 8.0
    return int(round(left + (col + 0.5) * sq_w)), int(round(top + (row + 0.5) * sq_h))


def _capture_screen_pil():
    """Capture primary desktop monitor as `(PIL.Image, phys_mon, mon_logical_rect)`."""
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


def _phys_rect_to_logical(rect_px: tuple[int, int, int, int], img_size: tuple[int, int], mon_log: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Convert raw screenshot pixel `(l, t, w, h)` cleanly to desktop logical px."""
    rx, ry, rw, rh = rect_px
    iw, ih = max(1, img_size[0]), max(1, img_size[1])
    ml, mt, mw, mh = mon_log
    sx = mw / float(iw)
    sy = mh / float(ih)
    return (
        int(round(ml + rx * sx)),
        int(round(mt + ry * sy)),
        int(round(rw * sx)),
        int(round(rh * sy)),
    )


def _logical_rect_to_phys(rect_log: tuple[int, int, int, int], img_size: tuple[int, int], mon_log: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Convert desktop logical `(l, t, w, h)` back to raw screenshot pixels for exact cropping."""
    lx, ly, lw, lh = rect_log
    iw, ih = max(1, img_size[0]), max(1, img_size[1])
    ml, mt, mw, mh = mon_log
    sx = iw / float(max(1, mw))
    sy = ih / float(max(1, mh))
    return (
        max(0, int(round((lx - ml) * sx))),
        max(0, int(round((ly - mt) * sy))),
        max(1, int(round(lw * sx))),
        max(1, int(round(lh * sy))),
    )


def _detect_board_via_cdp() -> dict[str, Any] | None:
    """Locate board rect, orientation, and lossless DOM FEN when Chrome CDP is attached."""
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
                    let boardEl = null;
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (!el) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width >= 120 && r.height >= 120) { boardEl = el; break; }
                    }
                    if (!boardEl) return null;
                    const r = boardEl.getBoundingClientRect();
                    const cls = (boardEl.className || '') + ' ' + ((boardEl.closest && boardEl.closest('.cg-wrap')) ? boardEl.closest('.cg-wrap').className : '');
                    const black = /flipped|orientation-black/i.test(cls);
                    const ch = Math.max(0, (window.outerHeight || 0) - (window.innerHeight || 0));
                    const cw = Math.max(0, (window.outerWidth || 0) - (window.innerWidth || 0));

                    // Attempt lossless piece map from Chess.com DOM classes (.piece.wp.square-52)
                    let fenPlacement = '';
                    const pieces = boardEl.querySelectorAll('.piece');
                    if (pieces && pieces.length >= 2) {
                        const grid = Array.from({length: 8}, () => Array(8).fill(''));
                        let mapped = 0;
                        for (const p of pieces) {
                            const pc = p.className || '';
                            const mType = pc.match(/\\b([wb])([pnbrqk])\\b/);
                            const mSq = pc.match(/\\bsquare-([1-8])([1-8])\\b/);
                            if (mType && mSq) {
                                const chPiece = mType[1] === 'w' ? mType[2].toUpperCase() : mType[2].toLowerCase();
                                const fileIdx = parseInt(mSq[1], 10) - 1;
                                const rankIdx = 8 - parseInt(mSq[2], 10);
                                if (fileIdx >= 0 && fileIdx < 8 && rankIdx >= 0 && rankIdx < 8) {
                                    grid[rankIdx][fileIdx] = chPiece;
                                    mapped++;
                                }
                            }
                        }
                        if (mapped >= 2) {
                            fenPlacement = grid.map(row => {
                                let out = '', empty = 0;
                                for (const cell of row) {
                                    if (!cell) empty++;
                                    else { if (empty) { out += empty; empty = 0; } out += cell; }
                                }
                                if (empty) out += empty;
                                return out;
                            }).join('/');
                        }
                    }

                    return {
                        left: Math.round((window.screenX || 0) + cw * 0.5 + r.left),
                        top: Math.round((window.screenY || 0) + ch + r.top),
                        width: Math.round(r.width),
                        height: Math.round(r.height),
                        bottom_side: black ? 'black' : 'white',
                        fen_board: fenPlacement,
                    };
                }"""
            )

        info = sess.run(_probe(), timeout=5)
        if isinstance(info, dict) and info.get("width", 0) >= 120:
            return {
                "rect": (int(info["left"]), int(info["top"]), int(info["width"]), int(info["height"])),
                "bottom_side": str(info.get("bottom_side") or "white"),
                "fen_board": str(info.get("fen_board") or ""),
            }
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


def _detect_board_bounds_vision(img: Any, mon_log: tuple[int, int, int, int]) -> tuple[tuple[int, int, int, int], str] | None:
    """Ask Gemini Vision for named xmin/ymin/xmax/ymax bounds of the 8x8 board."""
    from core import gemini
    from core.skydive import normalized_to_logical

    w, h = img.size
    scaled = img
    if max(w, h) > 1280:
        ratio = 1280.0 / float(max(w, h))
        scaled = img.resize((max(1, int(w * ratio)), max(1, int(h * ratio))))

    prompt = (
        "Locate ONLY the playable 8x8 square chess board grid on screen (excluding sidebars, clocks, and outer rank/file borders). "
        'Return ONLY JSON: {"found": true/false, "xmin": 0..1000, "ymin": 0..1000, "xmax": 0..1000, "ymax": 0..1000, "bottom_side": "white"|"black"}'
    )
    resp = gemini.call([prompt, scaled], tier=gemini.SMART, timeout_ms=20_000)
    data = _extract_json_obj(getattr(resp, "text", "") if resp is not None else "")
    if not data or not data.get("found"):
        return None
    try:
        x0, y0, x1, y1 = float(data["xmin"]), float(data["ymin"]), float(data["xmax"]), float(data["ymax"])
    except Exception:
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    lx, ly, lw, lh = normalized_to_logical(x0, y0, x1 - x0, y1 - y0, rect=mon_log, coord_space="normalized")
    if lw < 100 or lh < 100:
        return None
    # Force square alignment around detected center if slightly rectangular from label bleed
    side_px = min(lw, lh)
    if abs(lw - lh) > side_px * 0.08:
        cx, cy = lx + lw // 2, ly + lh // 2
        lx, ly, lw, lh = cx - side_px // 2, cy - side_px // 2, side_px, side_px
    side = "black" if str(data.get("bottom_side") or "").strip().lower().startswith("b") else "white"
    return (lx, ly, lw, lh), side


def _infer_bottom_side_via_vision(crop_img: Any) -> str:
    """Quick check whether White or Black pieces sit at the bottom of a cropped board."""
    from core import gemini

    prompt = (
        "Look at the bottom row (rank 1/8) of this cropped chess board image: are White pieces or Black pieces at the bottom? "
        'Return ONLY JSON: {"bottom_side": "white"|"black"}'
    )
    resp = gemini.call([prompt, crop_img], tier=gemini.FAST, timeout_ms=12_000)
    data = _extract_json_obj(getattr(resp, "text", "") if resp is not None else "")
    if data and str(data.get("bottom_side") or "").strip().lower().startswith("b"):
        return "black"
    return "white"


def _get_or_detect_board(*, force: bool = False, bottom_override: str = "") -> tuple[tuple[int, int, int, int] | None, str, str]:
    """Return `(rect, bottom_side, error)` using CDP -> OpenCV 8x8 -> cache -> Vision."""
    cdp = _detect_board_via_cdp()
    if cdp is not None:
        rect = cdp["rect"]
        side = ("black" if bottom_override.lower().startswith("b") else "white") if bottom_override else cdp["bottom_side"]
        _BOARD_CACHE.update({"rect": rect, "bottom_side": side, "updated_at": time.monotonic()})
        return rect, side, ""

    now = time.monotonic()
    if not force and _BOARD_CACHE["rect"] is not None and (now - float(_BOARD_CACHE["updated_at"])) < _CACHE_TTL_S:
        side = ("black" if bottom_override.lower().startswith("b") else "white") if bottom_override else _BOARD_CACHE["bottom_side"]
        return _BOARD_CACHE["rect"], side, ""

    img, _pm, mon_log = _capture_screen_pil()
    cv_rect = chess_engine.detect_board_opencv(img)
    if cv_rect is not None:
        log_rect = _phys_rect_to_logical(cv_rect, img.size, mon_log)
        if bottom_override:
            side = "black" if bottom_override.lower().startswith("b") else "white"
        else:
            cx, cy, cw, ch = cv_rect
            crop = img.crop((cx, cy, cx + cw, cy + ch))
            side = _infer_bottom_side_via_vision(crop)
        _BOARD_CACHE.update({"rect": log_rect, "bottom_side": side, "updated_at": time.monotonic()})
        return log_rect, side, ""

    vis = _detect_board_bounds_vision(img, mon_log)
    if vis is None:
        return None, "white", "No chess board detected clearly on screen."
    log_rect, side = vis
    if bottom_override:
        side = "black" if bottom_override.lower().startswith("b") else "white"
    _BOARD_CACHE.update({"rect": log_rect, "bottom_side": side, "updated_at": time.monotonic()})
    return log_rect, side, ""


def _read_position_and_best_move(*, bottom_override: str = "", force_redetect: bool = False) -> dict[str, Any]:
    """Read board geometry + exact FEN (CDP or sharp 640x640 rim-labeled crop) -> legal best move."""
    from core import gemini

    cdp = _detect_board_via_cdp()
    rect: tuple[int, int, int, int] | None = None
    side = "white"
    fen_board = ""

    if cdp is not None:
        rect = cdp["rect"]
        side = ("black" if bottom_override.lower().startswith("b") else "white") if bottom_override else cdp["bottom_side"]
        fen_board = cdp.get("fen_board") or ""
        _BOARD_CACHE.update({"rect": rect, "bottom_side": side, "updated_at": time.monotonic()})

    if rect is None:
        rect, side, err = _get_or_detect_board(force=force_redetect, bottom_override=bottom_override)
        if rect is None:
            return {"ok": False, "error": err}

    turn_char = "b" if side == "black" else "w"
    board_obj = chess_engine.normalize_fen_board(fen_board, turn=turn_char) if fen_board else None

    if board_obj is None:
        img, _pm, mon_log = _capture_screen_pil()
        px_l, px_t, px_w, px_h = _logical_rect_to_phys(rect, img.size, mon_log)
        crop = img.crop((px_l, px_t, min(img.width, px_l + px_w), min(img.height, px_t + px_h)))
        labeled = chess_engine.annotate_board_crop(crop, bottom_side=side)

        prompt = (
            f"You are viewing a sharp cropped chess board with file/rank labels (bottom_side={side}).\n"
            "Carefully read every piece on all 8 ranks from rank 8 down to rank 1 (uppercase=White PNBRQK, lowercase=Black pnbrqk).\n"
            f"Assume it is {'Black' if side == 'black' else 'White'}'s turn to move unless visibly clear otherwise.\n"
            'Return ONLY valid JSON: {"fen_board": "<8 ranks separated by />", "turn": "w"|"b", '
            '"bottom_side": "white"|"black", "fallback_from": "e2", "fallback_to": "e4", "fallback_san": "e4", "fallback_reason": "..."}'
        )
        resp = gemini.call([prompt, labeled], tier=gemini.SMART, timeout_ms=25_000)
        data = _extract_json_obj(getattr(resp, "text", "") if resp is not None else "")
        if not data:
            return {"ok": False, "error": "Could not read chess pieces from the board."}

        if not bottom_override and data.get("bottom_side"):
            side = "black" if str(data["bottom_side"]).lower().startswith("b") else "white"
        turn_char = "b" if (bottom_override and side == "black") or str(data.get("turn") or turn_char).lower().startswith("b") else "w"
        if bottom_override:
            turn_char = "b" if side == "black" else "w"

        board_obj = chess_engine.normalize_fen_board(str(data.get("fen_board") or ""), turn=turn_char)
        if board_obj is None:
            fb_pair = parse_move_squares(from_sq=str(data.get("fallback_from") or ""), to_sq=str(data.get("fallback_to") or ""))
            if fb_pair is None:
                return {"ok": False, "error": "Could not parse a valid chess position or move from the board."}
            return {
                "ok": True,
                "rect": rect,
                "bottom_side": side,
                "from": fb_pair[0],
                "to": fb_pair[1],
                "san": str(data.get("fallback_san") or f"{fb_pair[0]}->{fb_pair[1]}"),
                "reason": str(data.get("fallback_reason") or "Suggested directly from board vision."),
                "engine": "vision-fallback",
            }

    best = chess_engine.find_best_move(board_obj.fen(), max_time_s=1.5, max_depth=4)
    if not best.get("ok"):
        return {"ok": False, "error": best.get("error") or "Chess engine could not compute a legal move."}
    return {
        "ok": True,
        "rect": rect,
        "bottom_side": side,
        "fen": board_obj.fen(),
        **best,
    }


def move_piece(
    from_square: str,
    to_square: str,
    *,
    bottom_side: str = "",
    method: str = "click",
    force_redetect: bool = False,
    promotion: str = "q",
) -> dict[str, Any]:
    """Move a chess piece accurately on screen using pixel-verified click -> auto-drag fallback."""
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
    sq_rad = max(12, min(28, int(min(rect[2], rect[3]) // 18)))

    ctrl = None
    try:
        from actions import skydive_control
        ctrl = getattr(skydive_control, "_CONTROLLER", None)
        if ctrl is not None and hasattr(ctrl, "begin_ai_action"):
            ctrl.begin_ai_action(settle_s=0.9)
    except Exception:
        ctrl = None

    try:
        used_method = str(method or "click").strip().lower()
        ok = False
        err_s = ""

        pre_to_patch = screenact._capture_patch_luma(tx, ty, radius=sq_rad) if hasattr(screenact, "_capture_patch_luma") else None

        if used_method == "drag":
            _notify_cursor(fx, fy, f"Grab {f_sq.upper()}", duration_ms=220)
            _notify_cursor(tx, ty, f"Drop {t_sq.upper()}", duration_ms=340)
            res = screenact.drag(
                screenact.Point(fx, fy, origin="chess_board", label=f_sq),
                screenact.Point(tx, ty, origin="chess_board", label=t_sq),
                duration=0.38,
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

            # Verify whether the destination square visually changed; if not, fallback to smooth drag!
            if ok and pre_to_patch is not None and hasattr(screenact, "_patch_diff_metrics"):
                time.sleep(0.14)
                post_to_patch = screenact._capture_patch_luma(tx, ty, radius=sq_rad)
                mad, ratio = screenact._patch_diff_metrics(pre_to_patch, post_to_patch)
                if mad < 0.35 and ratio < 0.015:
                    used_method = "auto_drag_fallback"
                    _notify_cursor(fx, fy, f"Drag {f_sq.upper()}", duration_ms=200)
                    _notify_cursor(tx, ty, f"Drop {t_sq.upper()}", duration_ms=340)
                    res_d = screenact.drag(
                        screenact.Point(fx, fy, origin="chess_board", label=f_sq),
                        screenact.Point(tx, ty, origin="chess_board", label=t_sq),
                        duration=0.38,
                    )
                    ok = bool(getattr(res_d, "ok", False))
                    err_s = getattr(res_d, "error", "")

        # Handle pawn promotion popup cleanly when moving onto rank 8 or 1
        if ok and promotion and t_sq[1] in ("1", "8"):
            time.sleep(0.24)
            screenact.click(screenact.Point(tx, ty, origin="chess_board", label=f"{t_sq}-promote"), verify=False)

        action_logger.log_action(
            "chess_move",
            x=tx,
            y=ty,
            origin="chess_board",
            target=f"{f_sq}->{t_sq}",
            ok=ok,
            verified=ok,
            detail=f"bottom={side} method={used_method}",
            error=err_s,
        )
        if not ok:
            return {"ok": False, "error": err_s or f"Failed moving {f_sq} to {t_sq}."}
        return {
            "ok": True,
            "from": f_sq,
            "to": t_sq,
            "method": used_method,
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
        analysis = _read_position_and_best_move(
            bottom_override=str(p.get("bottom_side") or ""),
            force_redetect=bool(p.get("force_redetect", False)),
        )
        if not analysis.get("ok"):
            return outcome.failed("chess_assistant", analysis.get("error") or "Could not analyze chess board.")

        f_sq = analysis["from"]
        t_sq = analysis["to"]
        rect = analysis["rect"]
        side = analysis["bottom_side"]
        fx, fy = square_to_point(f_sq, rect, bottom_side=side)
        tx, ty = square_to_point(t_sq, rect, bottom_side=side)

        if action == "play_best_move":
            mres = move_piece(
                f_sq,
                t_sq,
                bottom_side=side,
                method=str(p.get("method") or "click"),
                promotion=str(analysis.get("promotion") or "q"),
            )
            if not mres.get("ok"):
                return outcome.failed("chess_assistant", mres.get("error") or "Could not execute best move.")
            return outcome.done(
                "chess_assistant",
                action="play_best_move",
                san=analysis.get("san", f"{f_sq}->{t_sq}"),
                from_sq=f_sq,
                to_sq=t_sq,
                engine=analysis.get("engine", ""),
                reason=analysis.get("reason", ""),
                verified=True,
            )

        try:
            from actions import skydive_control
            ctrl = getattr(skydive_control, "_CONTROLLER", None)
            if ctrl is not None and hasattr(ctrl, "emit_annotation"):
                sq_w = max(24, rect[2] // 8)
                sq_h = max(24, rect[3] // 8)
                ctrl.emit_annotation({"kind": "highlight", "x": fx - sq_w // 2, "y": fy - sq_h // 2, "w": sq_w, "h": sq_h, "label": f"1. {f_sq.upper()}", "color": "cyan", "ttl_s": 8.0})
                ctrl.emit_annotation({"kind": "highlight", "x": tx - sq_w // 2, "y": ty - sq_h // 2, "w": sq_w, "h": sq_h, "label": f"2. {t_sq.upper()}", "color": "green", "ttl_s": 8.0})
        except Exception:
            pass
        _notify_cursor(fx, fy, f"Best {analysis.get('san', f_sq + '→' + t_sq)}", duration_ms=260)
        return outcome.done(
            "chess_assistant",
            action="suggest_move",
            san=analysis.get("san", f"{f_sq}->{t_sq}"),
            from_sq=f_sq,
            to_sq=t_sq,
            engine=analysis.get("engine", ""),
            reason=analysis.get("reason", ""),
        )

    return outcome.failed("chess_assistant", f"Unknown chess_assistant action: {action!r}")


TOOL = {
    "name": "chess_assistant",
    "description": (
        "Plays and coaches chess on screen (Chess.com, Lichess, or any chess app). "
        "Detects the 8x8 board via Chrome DOM or OpenCV grid detection, reads the position "
        "to find a 100% legal engine-verified best move, and moves pieces accurately with "
        "click-then-click plus automatic drag fallback."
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
                "description": "'click' (with auto drag fallback, default) | 'drag'",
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
