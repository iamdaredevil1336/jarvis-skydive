"""
core/action_logger.py — Structured desktop action log + annotated click screenshots.

Every mouse / keyboard / automation action can record:
  - action kind, target label, origin (dom / uia / ocr / vision / user)
  - logical coordinates (x, y) and optional drag destination / target bbox
  - DPI awareness / scale metadata
  - verification state (ok, verified, attempts, error)
  - a screenshot PNG annotated cleanly with a target crosshair, ring, bbox, and summary bar
    stored under `<repo>/logs/actions/<session>/` (gitignored).
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any


def _repo_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_LOCK = threading.Lock()
_CUSTOM_DIR: Path | None = None
_SESSION_DIR: Path | None = None
_STEP_SEQ = 0
_RECENT: list[dict[str, Any]] = []
_MAX_RECENT = 80
_MAX_SCREENSHOTS_PER_SESSION = 250


def set_log_dir(path: str | Path | None) -> Path:
    """Override the action screenshot/JSONL log directory (useful for isolated tests)."""
    global _CUSTOM_DIR, _SESSION_DIR, _STEP_SEQ
    with _LOCK:
        _CUSTOM_DIR = Path(path) if path is not None else None
        _SESSION_DIR = None
        _STEP_SEQ = 0
        return _resolve_session_dir_locked()


def _resolve_session_dir_locked() -> Path:
    global _SESSION_DIR
    if _CUSTOM_DIR is not None:
        _CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
        return _CUSTOM_DIR
    if _SESSION_DIR is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        _SESSION_DIR = _repo_root() / "logs" / "actions" / f"session_{stamp}"
    _SESSION_DIR.mkdir(parents=True, exist_ok=True)
    return _SESSION_DIR


def get_session_dir() -> Path:
    with _LOCK:
        return _resolve_session_dir_locked()


def get_recent_logs(limit: int = 20) -> list[dict[str, Any]]:
    with _LOCK:
        return list(_RECENT[-max(1, int(limit)):])


def _safe_filename_part(s: str) -> str:
    clean = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in str(s or "act").lower())
    return (clean.strip("_") or "act")[:24]


def _pick_monitor_for_point(x: int | None, y: int | None) -> dict[str, int] | None:
    try:
        from core import screenview

        mons = screenview.monitors()
        screens = mons[1:] if len(mons) > 1 else mons
        if x is not None and y is not None:
            for m in screens:
                if (
                    m["left"] <= int(x) < m["left"] + m["width"]
                    and m["top"] <= int(y) < m["top"] + m["height"]
                ):
                    return m
        return screens[0] if screens else None
    except Exception:
        return None


def _draw_annotations(
    image: Any,
    monitor: dict[str, int],
    px_per_unit: float,
    *,
    action: str,
    x: int | None,
    y: int | None,
    end_x: int | None,
    end_y: int | None,
    rect: tuple[int, int, int, int] | None,
    origin: str,
    target: str,
    ok: bool,
    verified: bool | None,
) -> Any:
    from PIL import ImageDraw

    annotated = image.copy().convert("RGB")
    draw = ImageDraw.Draw(annotated)
    scale = float(px_per_unit or 1.0)
    ml = float(monitor.get("left", 0))
    mt = float(monitor.get("top", 0))

    accent = (0, 229, 130) if ok else (255, 75, 75)
    if verified is False and ok:
        accent = (255, 190, 50)
    marker_red = (255, 58, 72)

    if rect is not None and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
        rx1 = int(round((rect[0] - ml) * scale))
        ry1 = int(round((rect[1] - mt) * scale))
        rx2 = int(round((rect[0] + rect[2] - ml) * scale))
        ry2 = int(round((rect[1] + rect[3] - mt) * scale))
        draw.rectangle([rx1, ry1, rx2, ry2], outline=(0, 212, 255), width=3)

    if x is not None and y is not None:
        ix = int(round((float(x) - ml) * scale))
        iy = int(round((float(y) - mt) * scale))
        draw.ellipse([ix - 20, iy - 20, ix + 20, iy + 20], outline=marker_red, width=3)
        draw.ellipse([ix - 8, iy - 8, ix + 8, iy + 8], outline=(255, 255, 255), width=2)
        draw.line([ix - 28, iy, ix + 28, iy], fill=marker_red, width=2)
        draw.line([ix, iy - 28, ix, iy + 28], fill=marker_red, width=2)
        draw.ellipse([ix - 3, iy - 3, ix + 3, iy + 3], fill=marker_red)

        if end_x is not None and end_y is not None:
            ex = int(round((float(end_x) - ml) * scale))
            ey = int(round((float(end_y) - mt) * scale))
            draw.line([ix, iy, ex, ey], fill=(0, 229, 255), width=3)
            draw.ellipse([ex - 10, ey - 10, ex + 10, ey + 10], outline=(0, 229, 255), width=3)

    ver_tag = f"verified={verified}" if verified is not None else "verified=n/a"
    coord_tag = f"({x},{y})" if (x is not None and y is not None) else ""
    tgt_tag = str(target or "").replace("\n", " ")[:48]
    banner = f"{action.upper()} {coord_tag} [{origin or 'desktop'}] ok={ok} {ver_tag} {tgt_tag}".strip()
    draw.rectangle([0, 0, min(annotated.width, max(420, len(banner) * 8 + 20)), 28], fill=(12, 18, 28))
    draw.text((10, 8), banner, fill=accent)
    return annotated


def log_action(
    action: str,
    *,
    x: int | None = None,
    y: int | None = None,
    end_x: int | None = None,
    end_y: int | None = None,
    rect: tuple[int, int, int, int] | None = None,
    origin: str = "",
    target: str = "",
    button: str = "",
    ok: bool = True,
    verified: bool | None = None,
    attempts: int = 1,
    detail: str = "",
    error: str = "",
    sensitive: bool = False,
    capture_screenshot: bool = True,
    screenshot_image: Any = None,
    monitor: dict[str, int] | None = None,
    px_per_unit: float = 1.0,
    app_name: str = "",
    window_title: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a structured JSONL action record and save an annotated click screenshot."""
    if os.environ.get("JARVIS_DISABLE_ACTION_SCREENSHOTS") == "1":
        capture_screenshot = False

    safe_target = "[REDACTED]" if sensitive else str(target or "")[:120]
    safe_detail = "[REDACTED]" if sensitive else str(detail or "")[:200]
    safe_error = str(error or "")[:200]

    try:
        from core.platform_support import ensure_dpi_awareness, monitor_dpi_scale

        dpi_mode = ensure_dpi_awareness()
        dpi_scale = monitor_dpi_scale(int(x or 0), int(y or 0))
    except Exception:
        dpi_mode = ""
        dpi_scale = 1.0

    shot_path = ""
    with _LOCK:
        global _STEP_SEQ
        _STEP_SEQ += 1
        seq = _STEP_SEQ
        sdir = _resolve_session_dir_locked()
        fname = f"step_{seq:04d}_{_safe_filename_part(action)}.png"
        fpath = sdir / fname
        jpath = sdir / "actions.jsonl"

    if capture_screenshot or screenshot_image is not None:
        try:
            img = screenshot_image
            mon = dict(monitor or {}) if monitor else None
            px = float(px_per_unit or 1.0)
            if img is None:
                from core import screenview

                caps = screenview.capabilities()
                if caps.get("capture_available"):
                    mon = mon or _pick_monitor_for_point(x, y)
                    img, mon, px = screenview.capture(mon)
            if img is not None:
                mon = mon or {"left": 0, "top": 0, "width": img.width, "height": img.height}
                marked = _draw_annotations(
                    img,
                    mon,
                    px,
                    action=action,
                    x=x,
                    y=y,
                    end_x=end_x,
                    end_y=end_y,
                    rect=rect,
                    origin=origin,
                    target=safe_target,
                    ok=bool(ok),
                    verified=verified,
                )
                marked.save(str(fpath), format="PNG", compress_level=1)
                shot_path = str(fpath)
                # Keep session directory bounded.
                try:
                    pngs = sorted(sdir.glob("step_*.png"))
                    if len(pngs) > _MAX_SCREENSHOTS_PER_SESSION:
                        for old in pngs[: len(pngs) - _MAX_SCREENSHOTS_PER_SESSION]:
                            old.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            shot_path = ""

    entry: dict[str, Any] = {
        "seq": seq,
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "monotonic": round(time.monotonic(), 4),
        "action": str(action or "").lower(),
        "x": x,
        "y": y,
        "end_x": end_x,
        "end_y": end_y,
        "rect": list(rect) if rect is not None else None,
        "origin": str(origin or ""),
        "target": safe_target,
        "button": str(button or ""),
        "ok": bool(ok),
        "verified": verified,
        "attempts": int(attempts or 1),
        "detail": safe_detail,
        "error": safe_error,
        "app_name": str(app_name or ""),
        "window_title": str(window_title or "")[:120],
        "dpi_mode": dpi_mode,
        "dpi_scale": round(float(dpi_scale), 3),
        "screenshot": shot_path,
    }
    if meta:
        entry["meta"] = {k: v for k, v in dict(meta).items() if k != "text" or not sensitive}

    try:
        with _LOCK:
            with open(jpath, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _RECENT.append(entry)
            if len(_RECENT) > _MAX_RECENT:
                del _RECENT[: len(_RECENT) - _MAX_RECENT]
    except Exception:
        pass
    return entry
