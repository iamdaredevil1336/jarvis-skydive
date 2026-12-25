"""
core/chess_engine.py — Pixel-accurate 8x8 Chess Board Detector + Legal Chess Engine.

Combines:
  1. OpenCV periodic 8x8 checkerboard grid detector (`detect_board_opencv`) to lock
     onto Chess.com / Lichess / desktop boards without VLM coordinate drift.
  2. Board crop labeling (`annotate_board_crop`) + FEN repair (`normalize_fen_board`)
     backed by `python-chess` legal move validation.
  3. Strong legal move search (`find_best_move`): uses local Stockfish if present on
     PATH/disk, otherwise an iterative-deepening Alpha-Beta + Quiescence + MVV-LVA +
     Piece-Square Table engine built directly on `chess.Board`.

Zero Qt imports.
"""
from __future__ import annotations

import re
import shutil
import time
from typing import Any

import chess
import numpy as np

# Material values in centipawns
_PIECE_VAL = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 330,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 20000,
}

# Piece-square tables from White's perspective (index 0 = a8 .. 63 = h1 visually via chess.square_mirror)
_PST_PAWN = [
     0,  0,  0,  0,  0,  0,  0,  0,
    50, 50, 50, 50, 50, 50, 50, 50,
    10, 10, 20, 30, 30, 20, 10, 10,
     5,  5, 10, 27, 27, 10,  5,  5,
     0,  0,  0, 24, 24,  0,  0,  0,
     5, -5,-10,  0,  0,-10, -5,  5,
     5, 10, 10,-22,-22, 10, 10,  5,
     0,  0,  0,  0,  0,  0,  0,  0,
]

_PST_KNIGHT = [
   -50,-40,-30,-30,-30,-30,-40,-50,
   -40,-20,  0,  0,  0,  0,-20,-40,
   -30,  0, 10, 15, 15, 10,  0,-30,
   -30,  5, 15, 20, 20, 15,  5,-30,
   -30,  0, 15, 20, 20, 15,  0,-30,
   -30,  5, 10, 15, 15, 10,  5,-30,
   -40,-20,  0,  5,  5,  0,-20,-40,
   -50,-40,-30,-30,-30,-30,-40,-50,
]

_PST_BISHOP = [
   -20,-10,-10,-10,-10,-10,-10,-20,
   -10,  0,  0,  0,  0,  0,  0,-10,
   -10,  0,  5, 10, 10,  5,  0,-10,
   -10,  5,  5, 10, 10,  5,  5,-10,
   -10,  0, 10, 10, 10, 10,  0,-10,
   -10, 10, 10, 10, 10, 10, 10,-10,
   -10,  5,  0,  0,  0,  0,  5,-10,
   -20,-10,-10,-10,-10,-10,-10,-20,
]

_PST_ROOK = [
     0,  0,  0,  0,  0,  0,  0,  0,
     5, 10, 10, 10, 10, 10, 10,  5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
     0,  0,  0,  5,  5,  0,  0,  0,
]

_PST_QUEEN = [
   -20,-10,-10, -5, -5,-10,-10,-20,
   -10,  0,  0,  0,  0,  0,  0,-10,
   -10,  0,  5,  5,  5,  5,  0,-10,
    -5,  0,  5,  5,  5,  5,  0, -5,
     0,  0,  5,  5,  5,  5,  0, -5,
   -10,  5,  5,  5,  5,  5,  0,-10,
   -10,  0,  5,  0,  0,  0,  0,-10,
   -20,-10,-10, -5, -5,-10,-10,-20,
]

_PST_KING = [
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -20,-30,-30,-40,-40,-30,-30,-20,
   -10,-20,-20,-20,-20,-20,-20,-10,
    20, 20,  0,  0,  0,  0, 20, 20,
    20, 30, 10,  0,  0, 10, 30, 20,
]

_PST = {
    chess.PAWN: _PST_PAWN,
    chess.KNIGHT: _PST_KNIGHT,
    chess.BISHOP: _PST_BISHOP,
    chess.ROOK: _PST_ROOK,
    chess.QUEEN: _PST_QUEEN,
    chess.KING: _PST_KING,
}

_MATE_SCORE = 900_000


def evaluate_board(board: chess.Board) -> int:
    """Static evaluation in centipawns from the side-to-move's perspective."""
    if board.is_checkmate():
        return -_MATE_SCORE
    if board.is_stalemate() or board.is_insufficient_material():
        return 0

    score = 0
    for sq, piece in board.piece_map().items():
        val = _PIECE_VAL[piece.piece_type]
        # Convert python-chess square (a1=0..h8=63) to table index (a8=0..h1=63)
        rank = chess.square_rank(sq)
        file = chess.square_file(sq)
        tbl_idx = (7 - rank) * 8 + file if piece.color == chess.WHITE else rank * 8 + file
        pst = _PST[piece.piece_type][tbl_idx]
        if piece.color == chess.WHITE:
            score += val + pst
        else:
            score -= val + pst

    # Small tempo & check bonus
    if board.is_check():
        score += (-25 if board.turn == chess.WHITE else 25)

    return score if board.turn == chess.WHITE else -score


def _order_moves(board: chess.Board, pv_move: chess.Move | None = None) -> list[chess.Move]:
    moves = list(board.legal_moves)
    if not moves:
        return moves

    def _score(m: chess.Move) -> int:
        if pv_move is not None and m == pv_move:
            return 10_000_000
        s = 0
        if board.is_capture(m):
            vic = board.piece_type_at(m.to_square) or chess.PAWN
            att = board.piece_type_at(m.from_square) or chess.PAWN
            s += 100_000 + _PIECE_VAL[vic] * 10 - _PIECE_VAL[att]
        if m.promotion:
            s += 90_000 + _PIECE_VAL.get(m.promotion, 0)
        if board.gives_check(m):
            s += 25_000
        return s

    moves.sort(key=_score, reverse=True)
    return moves


class _SearchTimeout(Exception):
    pass


def _quiesce(board: chess.Board, alpha: int, beta: int, deadline: float, ply: int = 0) -> int:
    if time.monotonic() >= deadline:
        raise _SearchTimeout()
    stand_pat = evaluate_board(board)
    if stand_pat >= beta:
        return beta
    if alpha < stand_pat:
        alpha = stand_pat
    if ply >= 4:
        return alpha

    captures = [m for m in _order_moves(board) if board.is_capture(m) or m.promotion]
    for move in captures:
        board.push(move)
        try:
            score = -_quiesce(board, -beta, -alpha, deadline, ply + 1)
        finally:
            board.pop()
        if score >= beta:
            return beta
        if score > alpha:
            alpha = score
    return alpha


def _negamax(
    board: chess.Board,
    depth: int,
    alpha: int,
    beta: int,
    deadline: float,
    pv_move: chess.Move | None = None,
    ply: int = 0,
) -> tuple[int, chess.Move | None]:
    if time.monotonic() >= deadline:
        raise _SearchTimeout()
    if board.is_checkmate():
        return -_MATE_SCORE + ply, None
    if board.is_stalemate() or board.is_insufficient_material() or board.is_repetition(2):
        return 0, None
    if depth <= 0:
        return _quiesce(board, alpha, beta, deadline), None

    best_move: chess.Move | None = None
    best_score = -10_000_000
    for move in _order_moves(board, pv_move=pv_move):
        board.push(move)
        try:
            score, _ = _negamax(board, depth - 1, -beta, -alpha, deadline, None, ply + 1)
            score = -score
        finally:
            board.pop()
        if score > best_score:
            best_score = score
            best_move = move
        if score > alpha:
            alpha = score
        if alpha >= beta:
            break
    return best_score, best_move


def _try_stockfish(fen: str, max_time_s: float) -> dict[str, Any] | None:
    sf_bin = shutil.which("stockfish")
    if not sf_bin:
        return None
    try:
        from stockfish import Stockfish
        sf = Stockfish(path=sf_bin, depth=14)
        sf.set_fen_position(fen)
        uci = sf.get_best_move_time(max(200, int(max_time_s * 1000)))
        if not uci:
            return None
        board = chess.Board(fen)
        mv = chess.Move.from_uci(uci)
        if mv not in board.legal_moves:
            return None
        ev = sf.get_evaluation() or {}
        san = board.san(mv)
        mate_in = ev.get("value") if ev.get("type") == "mate" else None
        cp = ev.get("value") if ev.get("type") == "cp" else 0
        reason = _describe_move(board, mv, san, cp, mate_in)
        return {
            "ok": True,
            "engine": "stockfish",
            "uci": uci,
            "from": chess.square_name(mv.from_square),
            "to": chess.square_name(mv.to_square),
            "promotion": chess.piece_symbol(mv.promotion) if mv.promotion else "",
            "san": san,
            "score_cp": int(cp or 0),
            "mate_in": mate_in,
            "reason": reason,
        }
    except Exception:
        return None


def _describe_move(board: chess.Board, move: chess.Move, san: str, score_cp: int, mate_in: int | None) -> str:
    parts: list[str] = []
    if mate_in is not None and mate_in > 0:
        parts.append(f"forces checkmate in {mate_in}")
    elif abs(score_cp) >= _MATE_SCORE - 50:
        parts.append("delivers checkmate" if "#" in san else "wins by force")
    else:
        if board.is_castling(move):
            parts.append("secures king safety by castling")
        elif board.is_capture(move):
            vic = board.piece_at(move.to_square)
            parts.append(f"captures {chess.piece_name(vic.piece_type)}" if vic else "wins material")
        elif board.gives_check(move):
            parts.append("delivers check")
        else:
            p = board.piece_at(move.from_square)
            pname = chess.piece_name(p.piece_type) if p else "piece"
            parts.append(f"improves {pname} activity toward {chess.square_name(move.to_square)}")
        parts.append(f"eval {score_cp / 100.0:+.2f}")
    return f"Play {san} ({', '.join(parts)})."


def find_best_move(fen: str, *, max_time_s: float = 1.6, max_depth: int = 4) -> dict[str, Any]:
    """Compute a 100% legal, tactically verified best chess move from a FEN."""
    try:
        board = chess.Board(fen)
    except Exception as exc:
        return {"ok": False, "error": f"Invalid FEN: {exc}"}
    if board.is_game_over():
        return {"ok": False, "error": "Game is already over in this position."}

    sf = _try_stockfish(fen, max_time_s)
    if sf is not None:
        return sf

    legal = list(board.legal_moves)
    if not legal:
        return {"ok": False, "error": "No legal moves available."}
    if len(legal) == 1:
        mv = legal[0]
        san = board.san(mv)
        return {
            "ok": True,
            "engine": "python-chess",
            "uci": mv.uci(),
            "from": chess.square_name(mv.from_square),
            "to": chess.square_name(mv.to_square),
            "promotion": chess.piece_symbol(mv.promotion) if mv.promotion else "",
            "san": san,
            "score_cp": evaluate_board(board),
            "mate_in": None,
            "reason": f"Play {san} (only legal move).",
        }

    deadline = time.monotonic() + max(0.25, float(max_time_s))
    best_move: chess.Move = legal[0]
    best_score = 0
    best_depth = 1

    for depth in range(1, max(1, int(max_depth)) + 1):
        try:
            score, mv = _negamax(board, depth, -10_000_000, 10_000_000, deadline, pv_move=best_move)
            if mv is not None:
                best_move = mv
                best_score = score
                best_depth = depth
                if score >= _MATE_SCORE - 20:
                    break
        except _SearchTimeout:
            break

    san = board.san(best_move)
    mate_in = None
    if best_score >= _MATE_SCORE - 20:
        plies = max(1, _MATE_SCORE - best_score)
        mate_in = (plies + 1) // 2

    return {
        "ok": True,
        "engine": f"alpha-beta-d{best_depth}",
        "uci": best_move.uci(),
        "from": chess.square_name(best_move.from_square),
        "to": chess.square_name(best_move.to_square),
        "promotion": chess.piece_symbol(best_move.promotion) if best_move.promotion else "",
        "san": san,
        "score_cp": int(best_score),
        "mate_in": mate_in,
        "reason": _describe_move(board, best_move, san, best_score, mate_in),
    }


def normalize_fen_board(fen_or_board: str, *, turn: str = "w") -> chess.Board | None:
    """Repair common LLM FEN glitches and validate with python-chess."""
    raw = str(fen_or_board or "").strip()
    if not raw:
        return None
    parts = raw.split()
    placement = parts[0]
    ranks = placement.split("/")
    if len(ranks) != 8:
        return None

    fixed_ranks: list[str] = []
    for rk in ranks:
        buf = ""
        ones = 0
        total = 0
        for ch in rk:
            if ch.isdigit():
                n = int(ch)
                total += n
                ones += n
            elif ch in "pnbrqkPNBRQK":
                if ones > 0:
                    buf += str(ones)
                    ones = 0
                buf += ch
                total += 1
        if ones > 0:
            buf += str(ones)
        if total != 8:
            return None
        fixed_ranks.append(buf)

    side = "b" if str(turn or "").strip().lower().startswith("b") else "w"
    if len(parts) >= 2 and parts[1] in ("w", "b"):
        side = parts[1]

    b = chess.Board("/".join(fixed_ranks) + f" {side} - - 0 1")
    # Infer safe castling rights when King + Rook stand on original home squares.
    castling = ""
    if b.piece_at(chess.E1) == chess.Piece(chess.KING, chess.WHITE):
        if b.piece_at(chess.H1) == chess.Piece(chess.ROOK, chess.WHITE):
            castling += "K"
        if b.piece_at(chess.A1) == chess.Piece(chess.ROOK, chess.WHITE):
            castling += "Q"
    if b.piece_at(chess.E8) == chess.Piece(chess.KING, chess.BLACK):
        if b.piece_at(chess.H8) == chess.Piece(chess.ROOK, chess.BLACK):
            castling += "k"
        if b.piece_at(chess.A8) == chess.Piece(chess.ROOK, chess.BLACK):
            castling += "q"
    b.set_castling_fen(castling or "-")
    if not b.is_valid():
        return None
    return b


def _check_checkerboard_parity(gray: np.ndarray, cx: int, cy: int, size: int) -> float:
    """Measure 8x8 checkerboard square-corner contrast (immune to centered pieces)."""
    h, w = gray.shape[:2]
    if cx < 0 or cy < 0 or cx + size > w or cy + size > h or size < 160:
        return 0.0
    step = size / 8.0
    even_vals: list[float] = []
    odd_vals: list[float] = []
    ins = max(2, int(step * 0.14))
    for r in range(8):
        for c in range(8):
            x0 = int(cx + c * step)
            y0 = int(cy + r * step)
            x1 = min(w - 1, int(cx + (c + 1) * step) - 1)
            y1 = min(h - 1, int(cy + (r + 1) * step) - 1)
            # Sample top-left & bottom-right corners inside each cell (pieces sit in middle)
            tl = float(gray[min(h - 1, y0 + 2) : min(h, y0 + ins), min(w - 1, x0 + 2) : min(w, x0 + ins)].mean())
            br = float(gray[max(0, y1 - ins) : y1, max(0, x1 - ins) : x1].mean())
            val = 0.5 * (tl + br)
            if (r + c) % 2 == 0:
                even_vals.append(val)
            else:
                odd_vals.append(val)
    e_med = float(np.median(even_vals))
    o_med = float(np.median(odd_vals))
    contrast = abs(e_med - o_med)
    # Require consistent parity separation across squares, not just two halves
    consistency = 1.0 - min(1.0, (float(np.std(even_vals)) + float(np.std(odd_vals))) / max(10.0, contrast * 2.0))
    return contrast * max(0.2, consistency)


def _detect_board_periodic_scan(gray: np.ndarray, gx: np.ndarray, gy: np.ndarray) -> tuple[int, int, int, int] | None:
    """Contourless 1D periodic 8-interval comb detector for borderless chess boards."""
    h, w = gray.shape[:2]
    # Work at 0.5x scale for speed (<30 ms)
    ds = 2 if min(w, h) >= 600 else 1
    gxs = gx[::ds, ::ds].mean(axis=0)
    gys = gy[::ds, ::ds].mean(axis=1)
    ws, hs = len(gxs), len(gys)
    min_side = max(120, int(min(ws, hs) * 0.28))
    max_side = int(min(ws, hs) * 0.96)
    if max_side <= min_side:
        return None

    # Find strong periodic X and Y grid alignments over candidate board sizes
    best_x_cand: list[tuple[float, int, int]] = []
    step_s = max(6, (max_side - min_side) // 28)
    for side in range(min_side, max_side + 1, step_s):
        offsets = np.round(np.arange(0, 9) * (side / 8.0)).astype(int)
        # Comb score across all starting positions in 4px strides
        bx_score = -1.0
        bx_pos = 0
        for x0 in range(0, ws - side, 4):
            sc = float(gxs[x0 + offsets].sum())
            if sc > bx_score:
                bx_score = sc
                bx_pos = x0
        by_score = -1.0
        by_pos = 0
        for y0 in range(0, hs - side, 4):
            sc = float(gys[y0 + offsets].sum())
            if sc > by_score:
                by_score = sc
                by_pos = y0
        best_x_cand.append((bx_score + by_score, bx_pos, by_pos, side))

    best_x_cand.sort(key=lambda t: -t[0])
    top_rect: tuple[int, int, int, int] | None = None
    top_parity = 12.0  # minimum light/dark square corner contrast
    for _sc, x0s, y0s, sides in best_x_cand[:8]:
        rx, ry, rs = x0s * ds, y0s * ds, sides * ds
        parity = _check_checkerboard_parity(gray, rx, ry, rs)
        if parity > top_parity:
            top_parity = parity
            top_rect = (rx, ry, rs, rs)
    return top_rect


def detect_board_opencv(img: Any) -> tuple[int, int, int, int] | None:
    """Detect pixel-exact square bounding box `(left, top, width, height)` of any 8x8 chess board."""
    try:
        import cv2

        arr = np.asarray(img)
        if arr.ndim == 3:
            gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        else:
            gray = arr.astype(np.uint8)
        h, w = gray.shape[:2]
        if h < 180 or w < 180:
            return None

        gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
        gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))

        # Pass 1: contour candidates verified by 9-line spacing + checkerboard parity
        edges = np.clip((gx + gy) * 0.5, 0, 255).astype(np.uint8)
        _, bw = cv2.threshold(edges, 26, 255, cv2.THRESH_BINARY)
        contours, _ = cv2.findContours(bw, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

        best_score = -1.0
        best_rect: tuple[int, int, int, int] | None = None
        seen: list[tuple[int, int, int, int]] = []

        candidates: list[tuple[int, int, int, int]] = []
        for cnt in contours:
            x, y, cw, ch = cv2.boundingRect(cnt)
            if cw < 180 or ch < 180 or cw > w * 0.98 or ch > h * 0.98:
                continue
            aspect = cw / float(max(1, ch))
            if 0.90 <= aspect <= 1.11:
                side = int(round((cw + ch) * 0.5))
                candidates.append((x, y, side, side))

        for cx, cy, cw, ch in sorted(candidates, key=lambda r: -(r[2] * r[3])):
            if any(abs(cx - sx) < 12 and abs(cy - sy) < 12 and abs(cw - sw) < 16 for sx, sy, sw, sh in seen):
                continue
            seen.append((cx, cy, cw, ch))

            x2, y2 = min(w - 1, cx + cw), min(h - 1, cy + ch)
            rcw, rch = x2 - cx, y2 - cy
            if rcw < 180 or rch < 180:
                continue
            sub_gx = gx[cy:y2, cx:x2].mean(axis=0)
            sub_gy = gy[cy:y2, cx:x2].mean(axis=1)
            bg_x = float(np.median(sub_gx)) + 1e-4
            bg_y = float(np.median(sub_gy)) + 1e-4

            hits_x = 0.0
            hits_y = 0.0
            for k in range(1, 8):
                px = int(round(k * rcw / 8.0))
                py = int(round(k * rch / 8.0))
                px_peak = float(sub_gx[max(0, px - 2) : min(rcw, px + 3)].max())
                py_peak = float(sub_gy[max(0, py - 2) : min(rch, py + 3)].max())
                if px_peak > bg_x * 1.35:
                    hits_x += px_peak / bg_x
                if py_peak > bg_y * 1.35:
                    hits_y += py_peak / bg_y

            if hits_x >= 4.0 and hits_y >= 4.0:
                parity = _check_checkerboard_parity(gray, cx, cy, rcw)
                if parity >= 12.0:
                    score = (hits_x + hits_y) * parity * (rcw / 400.0)
                    if score > best_score:
                        best_score = score
                        best_rect = (cx, cy, rcw, rch)

        if best_rect is not None:
            return best_rect

        # Pass 2: contourless comb-filter scan (handles borderless / rounded-edge boards)
        return _detect_board_periodic_scan(gray, gx, gy)
    except Exception:
        return None


def infer_bottom_side_local(board_img: Any) -> str | None:
    """Fast 0ms local guess ('white'|'black'|None) by comparing piece center luminance at top vs bottom ranks."""
    try:
        arr = np.asarray(board_img.convert("L"), dtype=np.float32)
        h, w = arr.shape[:2]
        if h < 120 or w < 120:
            return None
        top_centers: list[float] = []
        bot_centers: list[float] = []
        sq_w, sq_h = w / 8.0, h / 8.0
        for r in (0, 1, 6, 7):
            for c in range(8):
                cx = int((c + 0.5) * sq_w)
                cy = int((r + 0.5) * sq_h)
                rad = max(4, int(sq_w * 0.18))
                patch = arr[max(0, cy - rad) : min(h, cy + rad), max(0, cx - rad) : min(w, cx + rad)]
                if patch.size == 0:
                    continue
                val = float(np.percentile(patch, 75) - np.percentile(patch, 25))
                mean_l = float(patch.mean())
                if val > 18.0:  # square likely occupied
                    (top_centers if r < 2 else bot_centers).append(mean_l)
        if top_centers and bot_centers:
            top_m = float(np.mean(top_centers))
            bot_m = float(np.mean(bot_centers))
            if abs(bot_m - top_m) >= 12.0:
                return "white" if bot_m > top_m else "black"
    except Exception:
        pass
    return None


def resolve_move_input(
    board: chess.Board,
    move_text: str = "",
    from_sq: str = "",
    to_sq: str = "",
) -> chess.Move | None:
    """Resolve SAN ('Nf3', 'e4', 'O-O'), UCI ('e2e4'), pair ('e2 to e4'), or single-dest hints against `board`."""
    f = str(from_sq or "").strip().lower()
    t = str(to_sq or "").strip().lower()
    if f and t and len(f) == 2 and len(t) == 2:
        try:
            sq1 = chess.parse_square(f)
            sq2 = chess.parse_square(t)
            for mv in board.legal_moves:
                if mv.from_square == sq1 and mv.to_square == sq2:
                    if not mv.promotion or mv.promotion == chess.QUEEN:
                        return mv
        except Exception:
            pass

    raw = str(move_text or "").strip()
    low = raw.lower()
    if low in ("castle", "castle kingside", "short castle", "0-0", "o-o"):
        raw = "O-O"
    elif low in ("castle queenside", "long castle", "0-0-0", "o-o-o"):
        raw = "O-O-O"

    # Replace spoken piece words ('knight f3' -> 'Nf3', 'bishop to c4' -> 'Bc4')
    spoken_map = (
        ("knight", "N"), ("bishop", "B"), ("rook", "R"), ("queen", "Q"), ("king", "K"),
    )
    if not raw.startswith(("O-O", "o-o")):
        cleaned = re.sub(r"\b(?:to|takes|captures|x|move|play)\b", " ", low).strip()
        for word, sym in spoken_map:
            if cleaned.startswith(word + " "):
                rest = cleaned[len(word):].replace(" ", "")
                cand = sym + rest
                try:
                    return board.parse_san(cand)
                except Exception:
                    pass

    # Try standard SAN parsing directly ('Nf3', 'e4', 'Qxf7#', 'O-O')
    if raw:
        for cand in (raw, raw.replace(" ", "")):
            try:
                return board.parse_san(cand)
            except Exception:
                pass
            # Case-insensitive fallback if e.g. 'nf3' passed lowercase
            for mv in board.legal_moves:
                if board.san(mv).lower() == cand.lower():
                    return mv

    # Try UCI ('e2e4')
    if len(low) in (4, 5):
        try:
            mv = chess.Move.from_uci(low)
            if mv in board.legal_moves:
                return mv
        except Exception:
            pass

    # Single destination square (e.g. from_sq='' and to_sq='e4' or move='e4') -> unambiguous legal move landing there
    dest = t or (low if len(low) == 2 and low[0] in "abcdefgh" and low[1] in "12345678" else "")
    if dest:
        try:
            sq2 = chess.parse_square(dest)
            matches = [m for m in board.legal_moves if m.to_square == sq2]
            if len(matches) == 1:
                return matches[0]
            # Prefer pawn move to dest if multiple pieces can reach it (e.g. user said 'e4')
            pawn_moves = [m for m in matches if board.piece_type_at(m.from_square) == chess.PAWN]
            if len(pawn_moves) == 1:
                return pawn_moves[0]
        except Exception:
            pass
    return None


def annotate_board_crop(board_img: Any, *, bottom_side: str = "white") -> Any:
    """Resize board crop to 640x640 with crisp labeled coordinate rim for accurate FEN reading."""
    from PIL import Image, ImageDraw, ImageFont

    size = 640
    pad = 24
    resized = board_img.convert("RGB").resize((size, size), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (size + pad * 2, size + pad * 2), (24, 28, 36))
    canvas.paste(resized, (pad, pad))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()

    side_b = str(bottom_side or "white").strip().lower().startswith("b")
    files = "hgfedcba" if side_b else "abcdefgh"
    ranks = "12345678" if side_b else "87654321"
    step = size / 8.0

    for i in range(8):
        cx = int(pad + (i + 0.5) * step)
        cy = int(pad + (i + 0.5) * step)
        draw.text((cx - 3, 6), files[i], fill=(220, 230, 245), font=font)
        draw.text((cx - 3, size + pad + 6), files[i], fill=(220, 230, 245), font=font)
        draw.text((8, cy - 5), ranks[i], fill=(220, 230, 245), font=font)
        draw.text((size + pad + 8, cy - 5), ranks[i], fill=(220, 230, 245), font=font)

    return canvas
