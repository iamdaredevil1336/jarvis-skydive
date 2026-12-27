"""
core/perception.py — Unified Desktop Screen Perception (UIA + OCR + OpenCV + VLM).

Combines:
  1. Windows UI Automation (`core.screenview.look`)
  2. RapidOCR / PaddleOCR fused text detection (`ocr_lines`)
  3. OpenCV (`cv2`, lazy-imported) rectangular UI candidate / dialog dimmer /
     change detection (`visual_boxes`)
  4. Active window identity, popup/dialog, loading/progress, and error banners
  5. Clean delta comparison across consecutive captures (`delta_summary`)

Designed to keep JARVIS aware without requiring a cloud vision round-trip on
every simple screen check, while feeding rich UIA+OCR grounding into Gemini
(and optional local Qwen-VL if configured).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import time
from typing import Any

from core import screenview
from core.lazyimport import installed

_HAS_CV2 = installed("cv2")

_LOADING_RX = re.compile(r"\b(?:loading|please\s+wait|buffering|connecting|updating|initializing)\b", re.I)
_ERROR_RX = re.compile(
    r"\b(?:error|failed|unable\s+to|could\s+not|not\s+responding|access\s+denied|something\s+went\s+wrong|try\s+again)\b",
    re.I,
)
_POPUP_RX = re.compile(r"\b(?:are\s+you\s+sure|allow|confirm|ok|cancel|yes|no|dismiss|accept\s+all)\b", re.I)


@dataclass
class ScreenPerception:
    """Rich multi-layer snapshot of the desktop screen."""

    app: str = ""
    title: str = ""
    window_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    monitor: dict[str, int] = field(default_factory=lambda: {"left": 0, "top": 0, "width": 1920, "height": 1080})
    px_per_logical: float = 1.0
    source: str = "screen"
    view: screenview.View | None = None
    image: Any = None
    elements: list[screenview.Element] = field(default_factory=list)
    ocr_lines: list[dict[str, Any]] = field(default_factory=list)
    visual_boxes: list[tuple[int, int, int, int]] = field(default_factory=list)
    popups: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    loading: bool = False
    active_dialog: str = ""
    delta_summary: dict[str, Any] = field(default_factory=dict)
    captured_at: float = 0.0
    elapsed_ms: float = 0.0

    def find(self, text: str, *, interactable_only: bool = False, limit: int = 5) -> list[screenview.Element]:
        if self.view is not None:
            return self.view.find(text, interactable_only=interactable_only, limit=limit)
        want = screenview.fold(text)
        hits = [el for el in self.elements if want and want in screenview.fold(el.name or el.value)]
        return hits[:limit]

    def text_lines(self, *, max_lines: int = 80) -> list[str]:
        rows: list[tuple[int, int, int, str]] = []
        for line in self.ocr_lines:
            t = str(line.get("text") or "").strip()
            rect = line.get("rect") or [0, 0, 0, 0]
            if t:
                rows.append((int(rect[1]) // 18, int(rect[0]), 0, t))
        for el in self.elements:
            t = str(el.name or el.value or "").strip()
            if t:
                rows.append((int(el.top) // 18, int(el.left), 1, t))
        rows.sort(key=lambda r: (r[0], r[1], r[2]))
        out: list[str] = []
        seen: set[str] = set()
        for _ry, _rx, _prio, t in rows:
            k = " ".join(t.lower().split())
            if not k or k in seen:
                continue
            seen.add(k)
            out.append(t)
            if len(out) >= max_lines:
                break
        return out[:max_lines]


def _extract_cv_boxes(image: Any, monitor: dict[str, int], px: float, *, max_boxes: int = 40) -> list[tuple[int, int, int, int]]:
    """Detect candidate rectangular UI controls/cards via OpenCV edges cleanly."""
    if not _HAS_CV2 or image is None:
        return []
    try:
        import cv2
        import numpy as np

        arr = np.asarray(image.convert("L"))
        h, w = arr.shape[:2]
        # Downscale by 2x for ~3-5ms detection regardless of monitor size
        scale_ds = 0.5 if max(w, h) >= 1200 else 1.0
        small = cv2.resize(arr, (max(1, int(w * scale_ds)), max(1, int(h * scale_ds)))) if scale_ds < 1.0 else arr
        edges = cv2.Canny(small, 45, 140)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 3))
        dilated = cv2.dilate(edges, kernel, iterations=1)
        contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        scale_inv = 1.0 / (scale_ds * float(px or 1.0))
        logical_scale = screenview.scale_factor()
        ml = float(monitor.get("left", 0))
        mt = float(monitor.get("top", 0))
        boxes: list[tuple[int, int, int, int]] = []
        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            lx = int(round((ml + x * scale_inv) * logical_scale))
            ly = int(round((mt + y * scale_inv) * logical_scale))
            lw = int(round(bw * scale_inv * logical_scale))
            lh = int(round(bh * scale_inv * logical_scale))
            if 24 <= lw <= int(w * 0.75) and 18 <= lh <= 140:
                boxes.append((lx, ly, lw, lh))
                if len(boxes) >= max_boxes:
                    break
        return boxes
    except Exception:
        return []


def _extract_ocr_lines(view: screenview.View | None) -> list[dict[str, Any]]:
    if view is None:
        return []
    lines: list[dict[str, Any]] = []
    for el in view.elements:
        if el.role == screenview.ROLE_TEXT or (el.name and el.role in (screenview.ROLE_BUTTON, screenview.ROLE_LINK, screenview.ROLE_MENUITEM, screenview.ROLE_TAB, screenview.ROLE_EDIT)):
            cx, cy = el.center
            lines.append({
                "eid": el.eid,
                "role": el.role,
                "text": el.name or el.value,
                "rect": [el.left, el.top, el.width, el.height],
                "center": [cx, cy],
            })
    return lines


def _compute_delta(prev: ScreenPerception | None, cur: ScreenPerception) -> dict[str, Any]:
    if prev is None:
        return {"first_frame": True, "window_changed": True}
    prev_texts = {str(x.get("text") or "").strip() for x in prev.ocr_lines if x.get("text")}
    cur_texts = {str(x.get("text") or "").strip() for x in cur.ocr_lines if x.get("text")}
    added = sorted(t for t in (cur_texts - prev_texts) if t)[:12]
    removed = sorted(t for t in (prev_texts - cur_texts) if t)[:12]
    pixel_mad = 0.0
    try:
        if prev.image is not None and cur.image is not None:
            import numpy as np
            a = np.asarray(prev.image.convert("L").resize((160, 90)), dtype=np.int16)
            b = np.asarray(cur.image.convert("L").resize((160, 90)), dtype=np.int16)
            pixel_mad = round(float(np.mean(np.abs(a - b))), 2)
    except Exception:
        pass
    return {
        "first_frame": False,
        "window_changed": (prev.app != cur.app) or (prev.title != cur.title),
        "pixel_mad": pixel_mad,
        "added_texts": added,
        "removed_texts": removed,
        "tree_changed": (prev.view.digest != cur.view.digest) if (prev.view and cur.view) else True,
    }


def perceive(
    *,
    allow_ocr: bool = True,
    fuse_ocr: bool = True,
    allow_cv: bool = False,
    capture_image: bool = True,
    budget_s: float = 1.4,
    prev: ScreenPerception | None = None,
) -> ScreenPerception:
    """Capture and fuse UIA accessibility + OCR + optional OpenCV contours + delta."""
    t0 = time.monotonic()
    view = screenview.look(budget_s=budget_s, allow_ocr=allow_ocr, fuse_ocr=fuse_ocr)
    mon = screenview.monitor_rect(view)
    img = None
    px = 1.0
    if capture_image and screenview.capabilities().get("capture_available"):
        try:
            img, mon, px = screenview.capture(mon)
        except Exception:
            img = None

    ocr_lines = _extract_ocr_lines(view)
    cv_boxes = _extract_cv_boxes(img, mon, px) if (allow_cv and img is not None) else []

    popups: list[str] = []
    errors: list[str] = []
    loading = False
    active_dialog = ""

    if view is not None:
        dlg = view.dialog
        if dlg is not None:
            active_dialog = dlg.name or dlg.value or "Dialog"
            popups.append(active_dialog)
        for el in view.elements:
            if el.role == screenview.ROLE_PROGRESS:
                loading = True
            txt = f"{el.name} {el.value}".strip()
            if not txt:
                continue
            if _LOADING_RX.search(txt):
                loading = True
            if _ERROR_RX.search(txt) and el.role in (screenview.ROLE_TEXT, screenview.ROLE_DIALOG):
                errors.append(txt[:120])
            if el.role == screenview.ROLE_DIALOG and txt not in popups:
                popups.append(txt[:120])
            elif len(popups) < 6 and el.role == screenview.ROLE_BUTTON and _POPUP_RX.search(el.name):
                popups.append(f"btn:{el.name[:40]}")

    snap = ScreenPerception(
        app=view.app if view else "",
        title=view.title if view else "",
        window_rect=view.window_rect if view else (0, 0, 0, 0),
        monitor=dict(mon),
        px_per_logical=float(px or 1.0),
        source=view.source if view else "none",
        view=view,
        image=img,
        elements=list(view.elements) if view else [],
        ocr_lines=ocr_lines,
        visual_boxes=cv_boxes,
        popups=popups[:8],
        errors=errors[:6],
        loading=loading,
        active_dialog=active_dialog,
        captured_at=time.monotonic(),
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
    )
    snap.delta_summary = _compute_delta(prev, snap)
    return snap


def read_screen_text(*, max_lines: int = 80, allow_ocr: bool = True) -> dict[str, Any]:
    """Return active window metadata, UIA+OCR lines, and popup/loading flags."""
    p = perceive(allow_ocr=allow_ocr, fuse_ocr=True, allow_cv=False, capture_image=False, budget_s=2.2)
    return {
        "app": p.app,
        "title": p.title,
        "source": p.source,
        "loading": p.loading,
        "active_dialog": p.active_dialog,
        "popups": p.popups,
        "errors": p.errors,
        "lines": p.text_lines(max_lines=max_lines),
        "element_count": len(p.elements),
        "elapsed_ms": p.elapsed_ms,
    }
