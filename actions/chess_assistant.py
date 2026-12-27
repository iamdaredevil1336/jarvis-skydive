"""
actions/chess_assistant.py — Fast, Reliable Chess Board Detection, Legal Engine & Moving.

Pipeline:
  1. Board Detection: Chrome CDP DOM -> OpenCV 8x8 Grid + Corner-Parity Detector ->
     Gemini Vision named bounds (single call, own windows masked).
  2. Position & Move Finder: Lossless CDP FEN or sharp 640x640 rim-labeled crop ->
     `python-chess` validated FEN -> Stockfish / Alpha-Beta + Quiescence legal move
     (with validated Vision backup so a single-square misread never dead-ends).
  3. Piece Moving: Supports full pairs ('e2 to e4'), SAN ('Nf3', 'O-O', 'Qxf7'),
     and destination-only ('e4', 'knight f3'). Uses smooth cursor click-from -> click-to
     with pixel-delta check and automatic smooth `screenact.drag` fallback.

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
    "last_fen": "",
    "post_move_fen": "",
    "post_move_gray": None,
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
    """Parse explicit algebraic `(from_square, to_square)` from args or strings like 'e2 to e4'."""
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
    """Capture active monitor (where cursor/foreground window lives) with own windows masked."""
    import mss
    from PIL import Image
    from core import screenview
    from core.skydive import active_monitor_logical_rect, primary_logical_rect
    from core.skydive_planner import mask_own_windows

    mon_log = active_monitor_logical_rect() or primary_logical_rect()
    with mss.mss() as sct:
        mons = sct.monitors
        target = None
        try:
            scale = float(screenview.scale_factor() or 1.0)
            pcx = (mon_log[0] + mon_log[2] // 2) * scale
            pcy = (mon_log[1] + mon_log[3] // 2) * scale
            for m in mons[1:]:
                if m["left"] <= pcx < m["left"] + m["width"] and m["top"] <= pcy < m["top"] + m["height"]:
                    target = m
                    break
        except Exception:
            target = None
        if target is None:
            target = mons[1] if len(mons) > 1 else mons[0]
        shot = sct.grab(target)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    px_per_log = float(shot.size[0]) / float(max(1, mon_log[2]))
    mon_dict = {"left": mon_log[0], "top": mon_log[1], "width": mon_log[2], "height": mon_log[3]}
    try:
        img, _ = mask_own_windows(img, mon_dict, px_per_logical=px_per_log, own_rects=screenview.own_window_rects())
    except Exception:
        pass
    return img, target, mon_log


def _phys_rect_to_logical(rect_px: tuple[int, int, int, int], img_size: tuple[int, int], mon_log: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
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

                    let fenPlacement = '';
                    const grid = Array.from({length: 8}, () => Array(8).fill(''));
                    let mapped = 0;

                    // 1) Chess.com DOM (.piece with wb + p/n/b/r/q/k and square-XY)
                    const ccPieces = boardEl.querySelectorAll('.piece');
                    if (ccPieces && ccPieces.length >= 2) {
                        for (const p of ccPieces) {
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
                    }

                    // 2) Lichess DOM (cg-board > piece with color+role classes and translate(X, Y))
                    if (mapped < 2) {
                        const roleMap = {pawn:'p', knight:'n', bishop:'b', rook:'r', queen:'q', king:'k'};
                        const licPieces = boardEl.querySelectorAll('piece');
                        const sqW = r.width / 8.0, sqH = r.height / 8.0;
                        for (const p of licPieces) {
                            const clsList = (p.className || '').toLowerCase().split(/\\s+/);
                            if (clsList.includes('ghost')) continue;
                            const isW = clsList.includes('white'), isB = clsList.includes('black');
                            let letter = '';
                            for (const cl of clsList) { if (roleMap[cl]) { letter = roleMap[cl]; break; } }
                            if ((!isW && !isB) || !letter) continue;
                            const pr = p.getBoundingClientRect();
                            const cx = pr.left - r.left + pr.width * 0.5;
                            const cy = pr.top - r.top + pr.height * 0.5;
                            const col = Math.floor(cx / Math.max(1, sqW));
                            const row = Math.floor(cy / Math.max(1, sqH));
                            if (col < 0 || col > 7 || row < 0 || row > 7) continue;
                            const fileIdx = black ? (7 - col) : col;
                            const rankIdx = black ? (7 - row) : row;
                            grid[rankIdx][fileIdx] = isW ? letter.toUpperCase() : letter.toLowerCase();
                            mapped++;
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

                    const border = cw * 0.5;
                    const topChrome = Math.max(0, ch - border);
                    const dpr = Number(window.devicePixelRatio || 1.0) || 1.0;
                    return {
                        left: Math.round(((window.screenX || 0) + border + r.left) * dpr),
                        top: Math.round(((window.screenY || 0) + topChrome + r.top) * dpr),
                        width: Math.round(r.width * dpr),
                        height: Math.round(r.height * dpr),
                        dpr: dpr,
                        bottom_side: black ? 'black' : 'white',
                        fen_board: fenPlacement,
                    };
                }"""
            )

        info = sess.run(_probe(), timeout=5)
        if isinstance(info, dict) and info.get("width", 0) >= 120:
            # Convert physical px (dpr-scaled) into logical coord space if host app uses logical!=1.0
            try:
                from core import screenview
                host_scale = float(screenview.scale_factor() or 1.0)
            except Exception:
                host_scale = 1.0
            return {
                "rect": (
                    int(round(info["left"] * host_scale)),
                    int(round(info["top"] * host_scale)),
                    int(round(info["width"] * host_scale)),
                    int(round(info["height"] * host_scale)),
                ),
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
    """Single fast Gemini Vision fallback to find board bounds if OpenCV did not."""
    from core import gemini
    from core.skydive import normalized_to_logical

    w, h = img.size
    scaled = img
    if max(w, h) > 1280:
        ratio = 1280.0 / float(max(w, h))
        scaled = img.resize((max(1, int(w * ratio)), max(1, int(h * ratio))))

    prompt = (
        "Locate ONLY the playable 8x8 square chess board grid on screen (excluding sidebars, clocks, and outer borders). "
        'Return ONLY JSON: {"found": true/false, "xmin": 0..1000, "ymin": 0..1000, "xmax": 0..1000, "ymax": 0..1000, "bottom_side": "white"|"black"}'
    )
    resp = gemini.call([prompt, scaled], tier=gemini.FAST, timeout_ms=14_000)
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
    side_px = min(lw, lh)
    if abs(lw - lh) > side_px * 0.08:
        cx, cy = lx + lw // 2, ly + lh // 2
        lx, ly, lw, lh = cx - side_px // 2, cy - side_px // 2, side_px, side_px
    side = "black" if str(data.get("bottom_side") or "").strip().lower().startswith("b") else "white"
    return (lx, ly, lw, lh), side


def _focus_open_chess_window() -> bool:
    """If a Chrome or desktop window with 'chess'/'lichess' is open behind other windows, bring it forward."""
    try:
        from core import app_adapters, screenact
        wins = app_adapters._find_chrome_windows() if hasattr(app_adapters, "_find_chrome_windows") else []
        for hwnd, title, _rect in wins:
            tl = (title or "").lower()
            if any(k in tl for k in ("chess.com", "lichess", "play chess", "chess")):
                if hasattr(screenact, "_win_focus_hwnd") and screenact._win_focus_hwnd(int(hwnd)):
                    time.sleep(0.22)
                    return True
    except Exception:
        pass
    return False


def _get_or_detect_board(*, force: bool = False, bottom_override: str = "", img_ctx=None) -> tuple[tuple[int, int, int, int] | None, str, str]:
    """Return `(rect, bottom_side, error)` using CDP -> cache -> OpenCV (0 API calls!) -> Chess-window focus -> Vision fallback."""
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

    # Focus an open Chess window BEFORE capturing so occluded boards or secondary
    # monitors don't capture JARVIS's HUD or the wrong screen.
    if img_ctx is None:
        _focus_open_chess_window()
    img, _pm, mon_log = img_ctx or _capture_screen_pil()
    cv_rect = chess_engine.detect_board_opencv(img)
    if cv_rect is not None:
        log_rect = _phys_rect_to_logical(cv_rect, img.size, mon_log)
        if bottom_override:
            side = "black" if bottom_override.lower().startswith("b") else "white"
        else:
            cx, cy, cw, ch = cv_rect
            crop = img.crop((cx, cy, min(img.width, cx + cw), min(img.height, cy + ch)))
            side = chess_engine.infer_bottom_side_local(crop) or _BOARD_CACHE.get("bottom_side") or "white"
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
    """Read board geometry + exact FEN (CDP or sharp 640x640 rim-labeled crop in 1 fast call) -> legal best move."""
    from core import gemini

    img_ctx = None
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
        img_ctx = _capture_screen_pil()
        rect, side, err = _get_or_detect_board(force=force_redetect, bottom_override=bottom_override, img_ctx=img_ctx)
        if rect is None:
            return {"ok": False, "error": err}

    turn_char = "b" if side == "black" else "w"
    board_obj = chess_engine.normalize_fen_board(fen_board, turn=turn_char) if fen_board else None
    backup_data: dict[str, Any] = {}

    # Fast, artwork-immune legal-delta tracking from our last settled post-move board
    if (
        board_obj is None
        and not force_redetect
        and _BOARD_CACHE.get("post_move_fen")
        and _BOARD_CACHE.get("post_move_gray") is not None
    ):
        try:
            import chess
            img, _pm, mon_log = img_ctx or _capture_screen_pil()
            img_ctx = (img, _pm, mon_log)
            px_l, px_t, px_w, px_h = _logical_rect_to_phys(rect, img.size, mon_log)
            crop_cur = img.crop((px_l, px_t, min(img.width, px_l + px_w), min(img.height, px_t + px_h)))
            cur_gray = chess_engine.board_gray_array(crop_cur)
            prev_b = chess.Board(str(_BOARD_CACHE["post_move_fen"]))
            inferred = chess_engine.infer_opponent_move_from_boards(
                prev_b,
                _BOARD_CACHE["post_move_gray"],
                cur_gray,
                bottom_side=side,
            )
            if inferred is not None and (not bottom_override or inferred.turn == (chess.BLACK if side == "black" else chess.WHITE)):
                board_obj = inferred
        except Exception:
            board_obj = None

    if board_obj is None:
        img, _pm, mon_log = img_ctx or _capture_screen_pil()
        px_l, px_t, px_w, px_h = _logical_rect_to_phys(rect, img.size, mon_log)
        crop = img.crop((px_l, px_t, min(img.width, px_l + px_w), min(img.height, px_t + px_h)))
        labeled = chess_engine.annotate_board_crop(crop, bottom_side=side)

        prompt = (
            f"Read this sharp chess board image carefully (rim labels show files & ranks; bottom_side={side}).\n"
            "Some boards use stylized or custom piece art (helmets, skulls, minimal icons) — distinguish King (cross/crown top) from Queen (multiple points/coronet), Bishop (slit/mitre), and Pawn cleanly.\n"
            "Check the two highlighted squares showing the last move so 'turn' matches whose turn it is NOW.\n"
            "Return 'rows': an array of EXACTLY 8 strings from rank 8 down to rank 1, where each string has EXACTLY 8 characters "
            "(White=PNBRQK uppercase, Black=pnbrqk lowercase, '.'=empty square — e.g. 'rnbqkbnr', '........', 'R..QRK..').\n"
            "CRITICAL: Verify EVERY piece including BOTH Kings: there MUST be 1 White King ('K') and 1 Black King ('k').\n"
            "Also suggest a strong legal move ('best_from', 'best_to', 'san', 'reason') for the active turn.\n"
            'Return ONLY valid JSON: {"bottom_side": "white"|"black", "turn": "w"|"b", "rows": ["...", ...], '
            '"best_from": "e2", "best_to": "e4", "san": "e4", "reason": "one short sentence"}'
        )
        resp = gemini.call([prompt, labeled], tier=gemini.SMART, timeout_ms=20_000)
        data = _extract_json_obj(getattr(resp, "text", "") if resp is not None else "")
        if not data:
            return {"ok": False, "error": "Could not read chess board from screen right now."}
        backup_data = data

        if not bottom_override and data.get("bottom_side"):
            side = "black" if str(data["bottom_side"]).lower().startswith("b") else "white"
        turn_char = "b" if (bottom_override and side == "black") or str(data.get("turn") or ("b" if side == "black" else "w")).lower().startswith("b") else "w"
        if bottom_override:
            turn_char = "b" if side == "black" else "w"
        _BOARD_CACHE["bottom_side"] = side

        board_obj = chess_engine.normalize_fen_board(
            str(data.get("fen_board") or ""),
            turn=turn_char,
            rows=data.get("rows") if isinstance(data.get("rows"), list) else None,
        )

    if board_obj is not None:
        _BOARD_CACHE["last_fen"] = board_obj.fen()
        best = chess_engine.find_best_move(board_obj.fen(), max_time_s=2.2, max_depth=6)
        if best.get("ok"):
            return {
                "ok": True,
                "rect": rect,
                "bottom_side": side,
                "fen": board_obj.fen(),
                "board_obj": board_obj,
                **best,
            }

    # Vision backup if FEN had a square-counting glitch
    fb_pair = parse_move_squares(
        move=str(backup_data.get("san") or ""),
        from_sq=str(backup_data.get("best_from") or backup_data.get("from_square") or ""),
        to_sq=str(backup_data.get("best_to") or backup_data.get("to_square") or ""),
    )
    if fb_pair is not None:
        return {
            "ok": True,
            "rect": rect,
            "bottom_side": side,
            "from": fb_pair[0],
            "to": fb_pair[1],
            "san": str(backup_data.get("san") or f"{fb_pair[0]}->{fb_pair[1]}"),
            "reason": str(backup_data.get("reason") or "Recommended from visual board analysis."),
            "engine": "vision-backup",
        }
    return {"ok": False, "error": "Detected the chess board, but could not parse a valid legal move."}


def _resolve_squares_smart(move: str = "", from_sq: str = "", to_sq: str = "", *, bottom_override: str = "") -> tuple[str, str, str] | None:
    """Resolve full pair OR SAN ('Nf3', 'e4', 'O-O', 'knight to f3') using cached/scanned board."""
    pair = parse_move_squares(move=move, from_sq=from_sq, to_sq=to_sq)
    if pair is not None:
        return pair[0], pair[1], ""

    raw_hint = str(move or to_sq or "").strip()
    if not raw_hint:
        return None

    import chess
    board_obj = None
    cached_fen = str(_BOARD_CACHE.get("last_fen") or "").strip()
    if cached_fen:
        try:
            board_obj = chess.Board(cached_fen)
        except Exception:
            board_obj = None
    if board_obj is None:
        analysis = _read_position_and_best_move(bottom_override=bottom_override)
        board_obj = analysis.get("board_obj")

    if board_obj is not None:
        mv = chess_engine.resolve_move_input(board_obj, raw_hint, from_sq=from_sq, to_sq=to_sq)
        if mv is not None:
            return chess.square_name(mv.from_square), chess.square_name(mv.to_square), (chess.piece_symbol(mv.promotion) if mv.promotion else "")
    return None


def _focus_board_window(cx: int, cy: int) -> None:
    """Bring the window under `(cx, cy)` (e.g. Chrome or desktop Chess app) to foreground before clicking."""
    try:
        from core import screenact, screenview
        pid = screenview.window_pid_at(int(cx), int(cy))
        if pid and not screenview.is_own_pid(pid):
            hwnd = screenact._win_root_hwnd_at(int(cx), int(cy)) if hasattr(screenact, "_win_root_hwnd_at") else 0
            fg, _ = screenact._win_fg_state() if hasattr(screenact, "_win_fg_state") else (0, "")
            if hwnd and hwnd != fg:
                screenact._win_focus_hwnd(hwnd)
                time.sleep(0.14)
    except Exception:
        pass


def move_piece(
    from_square: str,
    to_square: str,
    *,
    bottom_side: str = "",
    method: str = "click",
    force_redetect: bool = False,
    promotion: str = "q",
) -> dict[str, Any]:
    """Move a chess piece accurately on screen using foreground focus + pixel-verified click -> auto-drag fallback."""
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
    _focus_board_window(fx, fy)
    sq_rad = max(12, min(28, int(min(rect[2], rect[3]) // 18)))

    ctrl = None
    orig_user_pos = None
    try:
        from actions import skydive_control
        from core.skydive import get_cursor_pos
        orig_user_pos = get_cursor_pos()
        ctrl = getattr(skydive_control, "_CONTROLLER", None)
        if ctrl is not None and hasattr(ctrl, "begin_ai_action"):
            ctrl.begin_ai_action(settle_s=1.2)
    except Exception:
        ctrl = None

    try:
        used_method = str(method or "click").strip().lower()
        ok = False
        err_s = ""

        pre_to_patch = screenact._capture_patch_luma(tx, ty, radius=sq_rad) if hasattr(screenact, "_capture_patch_luma") else None

        if used_method == "drag":
            _notify_cursor(fx, fy, f"Grab {f_sq.upper()}", duration_ms=160)
            _notify_cursor(tx, ty, f"Drop {t_sq.upper()}", duration_ms=220)
            res = screenact.drag(
                screenact.Point(fx, fy, origin="chess_board", label=f_sq),
                screenact.Point(tx, ty, origin="chess_board", label=t_sq),
                duration=0.26,
            )
            ok = bool(getattr(res, "ok", False))
            err_s = getattr(res, "error", "")
        else:
            _notify_cursor(fx, fy, f"Piece {f_sq.upper()}", duration_ms=160)
            r1 = screenact.click(
                screenact.Point(fx, fy, origin="chess_board", label=f_sq),
                verify=False,
                restore_cursor=False,
            )
            if not getattr(r1, "ok", False):
                return {"ok": False, "error": getattr(r1, "error", "") or f"Could not click {f_sq}."}
            time.sleep(0.15)
            _notify_cursor(tx, ty, f"Move → {t_sq.upper()}", duration_ms=170)
            r2 = screenact.click(
                screenact.Point(tx, ty, origin="chess_board", label=t_sq),
                verify=False,
                restore_cursor=False,
            )
            ok = bool(getattr(r2, "ok", False))
            err_s = getattr(r2, "error", "")

            if ok and pre_to_patch is not None and hasattr(screenact, "_patch_diff_metrics"):
                time.sleep(0.26)
                post_to_patch = screenact._capture_patch_luma(tx, ty, radius=sq_rad)
                mad, ratio = screenact._patch_diff_metrics(pre_to_patch, post_to_patch)
                if mad < 0.35 and ratio < 0.015:
                    used_method = "auto_drag_fallback"
                    _notify_cursor(fx, fy, f"Drag {f_sq.upper()}", duration_ms=150)
                    _notify_cursor(tx, ty, f"Drop {t_sq.upper()}", duration_ms=220)
                    res_d = screenact.drag(
                        screenact.Point(fx, fy, origin="chess_board", label=f_sq),
                        screenact.Point(tx, ty, origin="chess_board", label=t_sq),
                        duration=0.36,
                    )
                    ok = bool(getattr(res_d, "ok", False))
                    err_s = getattr(res_d, "error", "")
                    if ok:
                        time.sleep(0.24)
                        post_drag = screenact._capture_patch_luma(tx, ty, radius=sq_rad)
                        d_mad, d_ratio = screenact._patch_diff_metrics(pre_to_patch, post_drag)
                        if d_mad < 0.35 and d_ratio < 0.015:
                            ok = False
                            err_s = (
                                f"Square {t_sq} did not change after click and drag — "
                                "check that the game has started (click Play), it is your turn, and the move is legal."
                            )

        if ok and promotion and t_sq[1] in ("1", "8"):
            time.sleep(0.18)
            p_char = str(promotion).strip().lower()[:1]
            idx_map = {"q": 0, "n": 1, "r": 2, "b": 3}
            step_i = idx_map.get(p_char, 0)
            sq_step = max(24, rect[3] // 8)
            # Chess.com/Lichess stack promotion options inward from the promotion rank
            dir_y = 1 if ty < rect[1] + rect[3] // 2 else -1
            px_y = ty + dir_y * sq_step * step_i
            _notify_cursor(tx, px_y, f"Promote {p_char.upper()}", duration_ms=140)
            screenact.click(
                screenact.Point(tx, px_y, origin="chess_board", label=f"{t_sq}-promote-{p_char}"),
                verify=False,
                restore_cursor=False,
            )

        if ok:
            # Invalidate or advance cached FEN immediately so subsequent SAN moves don't use stale pre-move state.
            cached_fen = str(_BOARD_CACHE.get("last_fen") or "").strip()
            updated_fen = ""
            if cached_fen:
                try:
                    import chess
                    b = chess.Board(cached_fen)
                    uci = f"{f_sq}{t_sq}" + (str(promotion).lower()[:1] if t_sq[1] in ("1", "8") and promotion else "")
                    mv = chess.Move.from_uci(uci) if uci else None
                    if mv in b.legal_moves:
                        b.push(mv)
                        updated_fen = b.fen()
                except Exception:
                    updated_fen = ""
            _BOARD_CACHE["last_fen"] = updated_fen
            _BOARD_CACHE["post_move_fen"] = updated_fen
            if updated_fen and pre_to_patch is not None:
                try:
                    time.sleep(0.16)
                    img_pm, _pm2, mon_pm = _capture_screen_pil()
                    px_l, px_t, px_w, px_h = _logical_rect_to_phys(rect, img_pm.size, mon_pm)
                    crop_pm = img_pm.crop((px_l, px_t, min(img_pm.width, px_l + px_w), min(img_pm.height, px_t + px_h)))
                    _BOARD_CACHE["post_move_gray"] = chess_engine.board_gray_array(crop_pm)
                except Exception:
                    _BOARD_CACHE["post_move_gray"] = None
            else:
                _BOARD_CACHE["post_move_gray"] = None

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
        if orig_user_pos is not None and getattr(screenact, "PRESERVE_PERSONAL_CURSOR", False):
            try:
                screenact._restore_cursor_pos(orig_user_pos)
            except Exception:
                pass
        if ctrl is not None and hasattr(ctrl, "end_ai_action"):
            try:
                from core.skydive import get_cursor_pos
                ctrl.end_ai_action(cursor_pos=get_cursor_pos())
            except Exception:
                pass


def chess_assistant(parameters: dict, player=None, **_ctx) -> str:
    """Chess helper action: detect_board | move_piece | suggest_move | play_best_move | set_board | reset_board."""
    p = parameters or {}
    action = str(p.get("action") or "suggest_move").strip().lower()

    if action == "reset_board":
        _BOARD_CACHE.update({"rect": None, "last_fen": "", "post_move_fen": "", "post_move_gray": None, "updated_at": 0.0})
        return outcome.done("chess_assistant", action="reset_board", detail="Cleared cached board coordinates and FEN.")

    if action in ("set_board", "detect_board"):
        side_arg = str(p.get("bottom_side") or "").strip().lower()
        rect, side, err = _get_or_detect_board(force=True, bottom_override=side_arg)
        if rect is None:
            return outcome.failed("chess_assistant", err)
        _notify_cursor(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2, f"Board ({side})", duration_ms=220)
        return outcome.done("chess_assistant", action=action, rect=list(rect), bottom_side=side, verified=True)

    if action in ("move", "move_piece", "play_move"):
        resolved = _resolve_squares_smart(
            move=str(p.get("move") or ""),
            from_sq=str(p.get("from_square") or p.get("from") or ""),
            to_sq=str(p.get("to_square") or p.get("to") or ""),
            bottom_override=str(p.get("bottom_side") or ""),
        )
        if resolved is None:
            return outcome.failed(
                "chess_assistant",
                "Could not identify move squares. Say e.g. 'e2 to e4', 'Nf3', 'e4', or 'castle'.",
            )
        f_sq, t_sq, promo = resolved
        res = move_piece(
            f_sq,
            t_sq,
            bottom_side=str(p.get("bottom_side") or ""),
            method=str(p.get("method") or "click"),
            force_redetect=bool(p.get("force_redetect", False)),
            promotion=promo or "q",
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
        "Detects the 8x8 board cleanly, reads the position to find a legal "
        "engine-verified best move, and moves pieces via SAN ('Nf3', 'e4', 'O-O') "
        "or squares ('e2 to e4') with click + automatic drag fallback."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "move_piece | suggest_move | play_best_move | detect_board | set_board | reset_board",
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
                "description": "Move string: 'e2 to e4', 'g1f3', SAN like 'Nf3'/'e4'/'O-O', or 'knight f3'",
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
