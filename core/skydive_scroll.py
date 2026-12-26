"""
core/skydive_scroll.py — Column-voting vertical scroll verification.

Adapted from opensky (`app/controls/outcome.js`, MIT):
Compares local vertical strip motion around the scroll pointer rather than
whole-screen pixel diffs. This catches:
  - small scrollable sidebars/lists where whole-screen MAD is tiny;
  - stationary or bounced scroll panes even when an unrelated area (video,
    clock, cursor hover, notification) changes elsewhere on screen.
"""

from __future__ import annotations

import io
import math
from typing import Any

import numpy as np
from PIL import Image

_COMMON = 40
_ENOUGH = 100.0
_STILL = 2.0
_CURSOR_BOX = (12, 24, 16, 28)  # left, right, above, below


def _prepare_rgb_array(im: Image.Image, max_edge: int) -> tuple[np.ndarray, float]:
    rgb = im.convert("RGB")
    w, h = rgb.size
    scale = min(1.0, float(max_edge) / float(max(w, h))) if max(w, h) > max_edge else 1.0
    if scale < 1.0:
        rgb = rgb.resize(
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            Image.Resampling.BILINEAR,
        )
    return np.asarray(rgb, dtype=np.uint8), scale


def _decode_rgb(img_or_bytes: Any, *, max_edge: int = 960) -> tuple[np.ndarray, float] | None:
    if img_or_bytes is None:
        return None
    try:
        if isinstance(img_or_bytes, (bytes, bytearray)):
            with Image.open(io.BytesIO(bytes(img_or_bytes))) as im:
                return _prepare_rgb_array(im, max_edge)
        if hasattr(img_or_bytes, "convert"):
            return _prepare_rgb_array(img_or_bytes, max_edge)
    except Exception:
        return None
    return None


def _sample_column(arr: np.ndarray, left: int, gap: int, points: int) -> np.ndarray:
    """Sample a blurred RGB-interleaved narrow column (H, points) in int16."""
    h = arr.shape[0]
    xs = np.clip(left + np.arange(points, dtype=np.int32) * gap, 0, arr.shape[1] - 1)
    chs = np.arange(points, dtype=np.int32) % 3
    raw = arr[:, xs, chs].astype(np.int16)  # (H, points)
    top_pad = np.vstack([raw[0:1], raw[:-1]])
    bot_pad = np.vstack([raw[1:], raw[-1:]])
    return (top_pad + 2 * raw + bot_pad) >> 2


def scroll_moved_frames(
    before: Any,
    after: Any,
    *,
    nx: float = 500.0,
    ny: float = 500.0,
    direction: str = "down",
    mouse_nx: float | None = None,
    mouse_ny: float | None = None,
) -> bool | None:
    """Return True if pane visibly scrolled in `direction`, False if stationary/wrong-way, None if inconclusive."""
    d_low = str(direction or "down").strip().lower()
    if d_low in ("left", "right"):
        return None
    dy_sign = -1 if d_low == "up" else 1

    try:
        fnx = float(nx)
        fny = float(ny)
    except Exception:
        return None
    if not (0.0 <= fnx <= 1000.0 and 0.0 <= fny <= 1000.0):
        return None

    da = _decode_rgb(before)
    db = _decode_rgb(after)
    if da is None or db is None:
        return None
    arr_a, scale_a = da
    arr_b, _ = db
    if arr_a.shape != arr_b.shape:
        return None

    height, width = arr_a.shape[:2]
    # Small synthetic fixtures don't carry enough vertical UI rows for reliable voting.
    if width < 160 or height < 120:
        return None

    def _px(px_nx: float, px_ny: float) -> tuple[int, int]:
        return (
            int(round(px_nx * (width - 1) / 1000.0)),
            int(round(px_ny * (height - 1) / 1000.0)),
        )

    cx, cy = _px(fnx, fny)
    arrows = [(cx, cy)]
    if mouse_nx is not None and mouse_ny is not None:
        try:
            mnx, mny = float(mouse_nx), float(mouse_ny)
            if 0.0 <= mnx <= 1000.0 and 0.0 <= mny <= 1000.0:
                arrows.append(_px(mnx, mny))
        except Exception:
            pass

    c_left = max(4, int(round(_CURSOR_BOX[0] * scale_a)))
    c_right = max(8, int(round(_CURSOR_BOX[1] * scale_a)))
    c_above = max(6, int(round(_CURSOR_BOX[2] * scale_a)))
    c_below = max(10, int(round(_CURSOR_BOX[3] * scale_a)))

    wide = max(8, width // 34)
    gap = max(1, wide // 16)
    points = max(4, wide // gap)
    farthest = max(8, int(height * 0.88))

    vote_len = 2 * farthest + 1
    votes = np.zeros(vote_len, dtype=np.float64)
    columns = np.zeros(vote_len, dtype=np.uint64)
    parts = np.zeros(vote_len, dtype=np.uint64)
    now_weights = np.zeros(height, dtype=np.float64)
    then_weights = np.zeros(height, dtype=np.float64)

    radius = math.ceil(height * 0.38)
    pace = max(1, round(height / 270.0))
    band = pace * 4

    top_bound = 0
    bottom_bound = height
    low_row = height
    high_row = 0
    total = 0.0
    textured_samples = 0
    stayed_columns = 0

    def _flat_mask(col: np.ndarray) -> np.ndarray:
        if col.shape[1] <= 3:
            return np.ones(col.shape[0], dtype=bool)
        diffs = np.abs(col[:, 3:] - col[:, :-3])
        return np.max(diffs, axis=1) <= 6

    def _places(from_col: np.ndarray, to_col: np.ndarray, row: int, change: int, t0: int, b0: int) -> list[int] | None:
        moved = change >= points * 2.2
        limit = max(points * 1.3, change * 0.4 if moved else 0.0)
        lo = max(t0, row - farthest)
        hi = min(b0, row + farthest + 1)
        if hi <= lo:
            return []
        span = to_col[lo:hi]
        sad = np.abs(span - from_col[row]).sum(axis=1)
        gap_min = 2 if moved else 4
        rows_other = np.arange(lo, hi, dtype=np.int32)
        mask = (np.abs(rows_other - row) >= gap_min) & (sad <= limit)
        hits = rows_other[mask] - row
        if hits.size > _COMMON:
            return None
        return [int(v) for v in hits]

    def _look(left: int, bit: int) -> bool:
        nonlocal top_bound, bottom_bound, low_row, high_row, total, textured_samples, stayed_columns

        col_before = _sample_column(arr_a, left, gap, points)
        col_after = _sample_column(arr_b, left, gap, points)
        flat_after = _flat_mask(col_after)
        flat_before = _flat_mask(col_before)
        row_diff = np.abs(col_after - col_before).sum(axis=1)

        changed: list[tuple[int, int]] = []
        ends = [top_bound, bottom_bound]
        covers = [pt for pt in arrows if left <= pt[0] + c_right and left + wide > pt[0] - c_left]

        stayed = 0.0
        around = 0.0
        went = 0.0

        for side, way in enumerate((-1, 1)):
            quiet = 0.0
            edge = None
            row = cy if side else cy - pace
            idx = 0
            while abs(row - cy) <= radius and top_bound <= row < bottom_bound:
                in_cursor = any((pt[1] - c_above) <= row <= (pt[1] + c_below) for pt in covers)
                if not in_cursor:
                    change = int(row_diff[row])
                    is_flat = bool(flat_after[row])
                    if not is_flat:
                        textured_samples += 1
                    if change >= points * 2.2:
                        stayed += quiet
                        quiet = 0.0
                        edge = None
                        changed.append((row, change))
                        low_row = min(low_row, row)
                        high_row = max(high_row, row + pace)
                    elif idx % 2 == 0:
                        fits = _places(col_after, col_before, row, change, top_bound, bottom_bound)
                        if fits is not None:
                            if edge is None:
                                edge = row
                            worth = (0.1 if is_flat else 1.0) / float(max(1, len(fits)))
                            quiet += worth
                            if quiet >= _STILL:
                                ends[side] = edge if side else (edge + 1)
                                break
                row += way * pace
                idx += 1
            around += quiet

        if total == 0.0 and (ends[1] - ends[0]) >= height * 0.1:
            top_bound, bottom_bound = ends
        else:
            stayed += around

        for row, change in changed:
            for from_c, to_c, sign, weights, flat_f in (
                (col_after, col_before, 1, now_weights, flat_after),
                (col_before, col_after, -1, then_weights, flat_before),
            ):
                fits = _places(from_c, to_c, row, change, top_bound, bottom_bound)
                if not fits:
                    continue
                worth = (0.1 if bool(flat_f[row]) else 1.0) / float(len(fits))
                went += worth
                total += worth
                weights[row] += worth
                for shift in fits:
                    slot = shift * sign + farthest
                    if 0 <= slot < vote_len:
                        votes[slot] += worth
                        columns[slot] |= bit
                        was = (row + shift) if sign > 0 else row
                        parts[slot] |= 1 << (int(was // max(1, band)) % 31)

        if stayed >= 1.0 and stayed > went:
            stayed_columns += 1
            return True
        return False

    start = min(width - wide, max(0, cx - (wide >> 1)))
    if _look(start, 1):
        # Center scroll column stayed stationary relative to changed content -> check texture before concluding.
        return False if textured_samples >= 6 else None

    open_sides = [True, True]
    rooms = [[top_bound, bottom_bound], [top_bound, bottom_bound]]
    col_step = 1
    while (open_sides[0] or open_sides[1]) and (col_step <= 2 or total < _ENOUGH):
        for side in (0, 1):
            left_px = start + (col_step if side else -col_step) * wide
            if total == 0.0:
                top_bound, bottom_bound = rooms[side]
            if open_sides[side]:
                if 0 <= left_px and left_px + wide <= width:
                    bit = 1 << (1 + ((2 * col_step + side) % 30))
                    if _look(left_px, bit):
                        open_sides[side] = False
                else:
                    open_sides[side] = False
            if total == 0.0:
                rooms[side] = [top_bound, bottom_bound]
        col_step += 1

    if low_row < cy - radius * 0.7:
        low_row = top_bound
    if high_row > cy + radius * 0.7:
        high_row = bottom_bound

    if total < 5.0 and stayed_columns == 0 and textured_samples < 6:
        return None

    def _popcount_at_least(bits: int, least: int) -> bool:
        return int(bits).bit_count() >= least

    def _best(direction_sign: int) -> tuple[float, float]:
        score = 0.0
        best_dist = 0
        most = min(farthest, int(max(0, high_row - low_row) * 0.88))
        for shift in range(2, most + 1):
            idx = farthest + shift * direction_sign
            nxt = idx + direction_sign
            near = float(votes[idx] + (votes[nxt] if 0 <= nxt < vote_len else 0.0))
            if near <= score:
                continue
            col_mask = int(columns[idx]) | (int(columns[nxt]) if 0 <= nxt < vote_len else 0)
            part_mask = int(parts[idx]) | (int(parts[nxt]) if 0 <= nxt < vote_len else 0)
            if _popcount_at_least(col_mask, 2) and _popcount_at_least(part_mask, 3):
                score = near
                best_dist = shift * direction_sign
        a0 = max(0, low_row - best_dist)
        a1 = min(height, high_row - best_dist)
        b0 = max(0, low_row + best_dist)
        b1 = min(height, high_row + best_dist)
        possible = float(now_weights[a0:a1].sum() + then_weights[b0:b1].sum())
        share = (score / possible) if possible > 1e-9 else 0.0
        return score, share

    f_score, f_share = _best(dy_sign)
    b_score, b_share = _best(-dy_sign)
    passed = (
        f_score >= 5.0
        and f_share >= 0.40
        and (f_score * f_share) > (b_score * b_share * 3.0)
    )
    if passed:
        return True
    if stayed_columns > 0 or total >= 5.0 or textured_samples >= 6:
        return False
    return None
