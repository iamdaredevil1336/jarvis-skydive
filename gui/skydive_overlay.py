"""
gui/skydive_overlay.py — Click-through Windows HUD annotation overlay & floating pill bar.

Implements the visual Skydive / FreeFall layer on Windows:
  - SkydiveAnnotationOverlay: full-screen transparent, click-through overlay
    painting chamfered bounding boxes, pulsing rings, step badges, and labels.
  - SkydiveFloatingBar: compact draggable top-center HUD pill bar showing live
    mode (GUIDE / ACT / DRY-RUN / PAUSED), caption, quick mode switches, and
    emergency stop.

Both top-level tool windows apply Windows `WDA_EXCLUDEFROMCAPTURE` (0x11) on
Win10 2004+ / Win11 so `mss` screen capture never feeds JARVIS's own overlay
back into Gemini Live.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
import uuid

from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.skydive import virtual_logical_rect
from gui.style import chamfer, px_font, with_alpha
from gui.theme import C, qcol

_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_USER32_LOCK = threading.Lock()
_USER32_DLL = None


def _win_user32():
    """Return user32 with explicit 64-bit argtypes/restypes for overlay HWND calls."""
    global _USER32_DLL
    with _USER32_LOCK:
        if _USER32_DLL is not None:
            return _USER32_DLL
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        for fname in ("GetWindowLongPtrW", "GetWindowLongW"):
            fn = getattr(u32, fname, None)
            if fn is not None:
                fn.argtypes = [wintypes.HWND, ctypes.c_int]
                fn.restype = ctypes.c_ssize_t
        for fname in ("SetWindowLongPtrW", "SetWindowLongW"):
            fn = getattr(u32, fname, None)
            if fn is not None:
                fn.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
                fn.restype = ctypes.c_ssize_t
        _USER32_DLL = u32
        return _USER32_DLL


def apply_exclude_from_capture(widget: QWidget) -> bool:
    """Exclude this window from Windows screen capture (WDA_EXCLUDEFROMCAPTURE)."""
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(widget.winId())
        if hwnd:
            return bool(_win_user32().SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        pass
    return False


_GWL_EXSTYLE = -20
_WS_EX_NOACTIVATE = 0x08000000


def apply_no_activate(widget: QWidget, enable: bool = True) -> bool:
    """Enforce or clear Win32 WS_EX_NOACTIVATE so clicks/shows never steal focus from apps."""
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        user32 = _win_user32()
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        style = int(get_long(hwnd, _GWL_EXSTYLE))
        new_style = (style | _WS_EX_NOACTIVATE) if enable else (style & ~_WS_EX_NOACTIVATE)
        if new_style != style:
            set_long(hwnd, _GWL_EXSTYLE, new_style)
        return True
    except Exception:
        return False


def _palette_for_color(name: str) -> QColor:
    key = str(name or "cyan").strip().lower()
    if key.startswith("#"):
        qc = QColor(key)
        if qc.isValid():
            return qc
    if key in ("green", "act"):
        return QColor(C.GREEN)
    if key in ("amber", "warn", "dry_run"):
        return QColor(C.ACC2)
    if key in ("red", "panic", "stop"):
        return QColor(C.RED)
    if key in ("orange", "acc"):
        return QColor(C.ACC)
    if key in ("purple", "magenta", "violet"):
        return QColor("#C084FC")
    if key in ("blue", "sky"):
        return QColor("#38BDF8")
    if key in ("white", "slate"):
        return QColor(C.WHITE)
    return QColor(C.PRI)


class _AnnotationCloseBtn(QPushButton):
    """Tiny always-on-top clickable dismiss button for one Guide mark."""

    def __init__(self, aid: str, color: QColor, on_close):
        super().__init__("×")
        self.aid = aid
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(18, 18)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Dismiss this mark")
        self.setFont(px_font(11, QFont.Weight.Bold))
        col_hex = color.name()
        self.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL}; color: {C.WHITE}; border: 1px solid {col_hex}; padding: 0; }}"
            f"QPushButton:hover {{ background: {C.RED}; border-color: {C.RED}; }}"
        )
        self.clicked.connect(lambda: on_close(self.aid))

    def showEvent(self, event):
        super().showEvent(event)
        apply_exclude_from_capture(self)
        apply_no_activate(self, True)


class SkydiveAnnotationOverlay(QWidget):
    """Transparent click-through overlay spanning the desktop for live highlights."""

    annotation_closed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._items: list[dict] = []
        self._close_btns: dict[str, _AnnotationCloseBtn] = {}
        self._ai_cursor: dict | None = None
        self._desktop_rect: tuple[int, int, int, int] = virtual_logical_rect()
        self._screen_map_cache: list[tuple[tuple[int, int, int, int], QRect]] = []
        self._prev_dirty: QRect = QRect()
        self._tick = QTimer(self)
        self._tick.setInterval(200)
        self._tick.timeout.connect(self._on_tick)

    def showEvent(self, event):
        super().showEvent(event)
        apply_exclude_from_capture(self)
        apply_no_activate(self, True)

    def add_annotation(self, payload: dict) -> None:
        """Add or replace a screen-space annotation and show the overlay."""
        now = time.monotonic()
        aid = str(payload.get("aid") or uuid.uuid4().hex[:8])
        ttl = max(0.5, float(payload.get("ttl_s", 8.0)))
        label = str(payload.get("label") or "").strip()
        if len(label) > 64:
            label = label[:61] + "..."
        item = {
            "aid": aid,
            "kind": str(payload.get("kind") or "box").lower(),
            "x": int(payload.get("x", 0)),
            "y": int(payload.get("y", 0)),
            "x2": int(payload.get("x2", payload.get("x", 0))),
            "y2": int(payload.get("y2", payload.get("y", 0))),
            "w": max(0, int(payload.get("w", 0))),
            "h": max(0, int(payload.get("h", 0))),
            "label": label,
            "step": payload.get("step"),
            "color": str(payload.get("color") or "cyan"),
            "created": now,
            "expires": now + ttl,
        }
        self._items = [it for it in self._items if it["aid"] != aid]
        self._items.append(item)
        self._sync_geometry()
        self._ensure_close_btn(item)
        if not self.isVisible():
            self.show()
            apply_exclude_from_capture(self)
        if self._ai_cursor is None:
            self._tick.setInterval(200)
        if not self._tick.isActive():
            self._tick.start()
        self._update_dirty()

    def _ensure_close_btn(self, it: dict) -> None:
        aid = it["aid"]
        btn = self._close_btns.get(aid)
        if btn is None:
            btn = _AnnotationCloseBtn(aid, _palette_for_color(it["color"]), self.remove_annotation)
            self._close_btns[aid] = btn
        # Map desktop logical coordinates into Qt DIP widget space so buttons
        # align accurately on DPI-scaled and negative secondary-monitor setups.
        fx, fy, fw, _fh = self._to_widget_rect(it["x"], it["y"], it["w"], it["h"])
        origin_x, origin_y = int(self.x()), int(self.y())
        btn_x = origin_x + int(round(fx + fw + 4)) if fw > 0 else origin_x + int(round(fx + 28))
        btn_y = origin_y + int(round(fy - 22))
        app = QApplication.instance()
        scr = app.screenAt(QPoint(origin_x + int(round(fx)), origin_y + int(round(fy)))) if app is not None else None
        avail = scr.availableGeometry() if scr is not None else (app.primaryScreen().availableGeometry() if (app is not None and app.primaryScreen() is not None) else None)
        if avail is not None and avail.isValid():
            btn_x = max(avail.x() + 4, min(avail.right() - 22, btn_x))
            btn_y = max(avail.y() + 4, min(avail.bottom() - 22, btn_y))
        else:
            btn_y = max(4, btn_y)
        btn.move(btn_x, btn_y)
        if not btn.isVisible():
            btn.show()

    def remove_annotation(self, aid: str) -> bool:
        """Dismiss a single annotation mark by id and close its `×` button."""
        before = len(self._items)
        self._items = [it for it in self._items if it["aid"] != aid]
        btn = self._close_btns.pop(aid, None)
        if btn is not None:
            btn.close()
        removed = len(self._items) < before
        if not self._items and self._ai_cursor is None:
            self._prev_dirty = QRect()
            self._tick.stop()
            if self.isVisible():
                self.hide()
        else:
            self._update_dirty()
        if removed:
            self.annotation_closed.emit(aid)
        return removed

    def close_button_count(self) -> int:
        return len(self._close_btns)

    def dismiss_button(self, aid: str) -> QPushButton | None:
        return self._close_btns.get(aid)

    def clear_annotations(self, *, keep_cursor: bool = False) -> None:
        self._items.clear()
        for btn in list(self._close_btns.values()):
            btn.close()
        self._close_btns.clear()
        if not keep_cursor:
            self._ai_cursor = None
        self._prev_dirty = QRect()
        if not keep_cursor or self._ai_cursor is None:
            self._tick.stop()
            if self.isVisible():
                self.hide()
        else:
            self._update_dirty()

    def move_ai_cursor(self, payload: dict) -> None:
        """Animate the separate AI cursor flying smoothly toward `(x, y)`."""
        now = time.monotonic()
        tx = float(payload.get("x", 0))
        ty = float(payload.get("y", 0))
        dur_s = max(0.04, float(payload.get("duration_ms", 220)) / 1000.0)
        ttl_s = max(0.5, float(payload.get("ttl_s", 4.0) or 4.0))
        persistent = bool(payload.get("persistent", False))
        if self._ai_cursor is not None:
            sx, sy = self._current_cursor_pos(now)
        else:
            try:
                from core.skydive import get_cursor_pos
                cx0, cy0 = get_cursor_pos()
                sx, sy = float(cx0), float(cy0)
            except Exception:
                dl, dt, dw, dh = self._desktop_rect
                sx, sy = float(dl + dw // 2), float(dt + 24)
        lbl = str(payload.get("label") or "").strip()[:36]
        self._ai_cursor = {
            "from_x": sx,
            "from_y": sy,
            "x": sx,
            "y": sy,
            "to_x": tx,
            "to_y": ty,
            "start": now,
            "dur_s": dur_s,
            "expires": float("inf") if persistent else (now + dur_s + ttl_s),
            "persistent": persistent,
            "label": lbl,
            "color": str(payload.get("color") or "green"),
            "pulse_until": (now + dur_s + min(0.22, max(0.05, dur_s * 0.8))) if lbl.upper() not in ("", "DRIVE", "ACT", "AUTO", "BACKGROUND") else 0.0,
        }
        self._sync_geometry()
        if not self.isVisible():
            self.show()
            apply_exclude_from_capture(self)
        self._tick.setInterval(30)
        if not self._tick.isActive():
            self._tick.start()
        self._update_dirty()

    def _current_cursor_pos(self, now: float | None = None) -> tuple[float, float]:
        cur = self._ai_cursor
        if cur is None:
            return 0.0, 0.0
        ref = time.monotonic() if now is None else now
        t = min(1.0, max(0.0, (ref - cur["start"]) / max(0.01, cur["dur_s"])))
        eased = 1.0 - (1.0 - t) ** 3  # smooth ease-out cubic flight
        cx = cur["from_x"] + (cur["to_x"] - cur["from_x"]) * eased
        cy = cur["from_y"] + (cur["to_y"] - cur["from_y"]) * eased
        cur["x"] = cx
        cur["y"] = cy
        return cx, cy

    def _to_widget_rect(self, x: float, y: float, w: float, h: float) -> tuple[float, float, float, float]:
        """Map desktop logical coords (including negative multi-monitor origins) into cached Qt DIP space."""
        if len(self._screen_map_cache) > 1:
            cx = float(x) + float(w) * 0.5
            cy = float(y) + float(h) * 0.5
            for (ml, mt, mw, mh), sg in self._screen_map_cache:
                if mw > 0 and mh > 0 and ml <= cx < ml + mw and mt <= cy < mt + mh:
                    sx_m = float(max(1, sg.width())) / float(mw)
                    sy_m = float(max(1, sg.height())) / float(mh)
                    wx = (sg.x() - self.x()) + (float(x) - ml) * sx_m
                    wy = (sg.y() - self.y()) + (float(y) - mt) * sy_m
                    return wx, wy, float(w) * sx_m, float(h) * sy_m
        dl, dt, dw, dh = self._desktop_rect
        dw = max(1, int(dw))
        dh = max(1, int(dh))
        sx = float(max(1, self.width())) / float(dw)
        sy = float(max(1, self.height())) / float(dh)
        return (
            (float(x) - dl) * sx,
            (float(y) - dt) * sy,
            float(w) * sx,
            float(h) * sy,
        )

    def _dirty_rect(self) -> QRect:
        """Tight widget-space rect covering all active boxes, rings, badges, and AI cursor."""
        if not self._items and self._ai_cursor is None:
            return QRect()
        union = QRect()
        for it in self._items:
            fx, fy, fw, fh = self._to_widget_rect(it["x"], it["y"], it["w"], it["h"])
            lx, ly = int(fx), int(fy)
            w = max(48, int(fw))
            h = max(48, int(fh))
            # Generous padding for ring radius + callout badge pill.
            r = QRect(lx - 60, ly - 56, w + 420, h + 112)
            union = r if union.isNull() else union.united(r)
        if self._ai_cursor is not None:
            cx, cy = self._current_cursor_pos()
            fx, fy, _, _ = self._to_widget_rect(cx, cy, 0, 0)
            rc = QRect(int(fx) - 48, int(fy) - 48, 320, 110)
            union = rc if union.isNull() else union.united(rc)
        return union.intersected(self.rect())

    def _update_dirty(self) -> None:
        cur = self._dirty_rect()
        region = cur if self._prev_dirty.isNull() else (self._prev_dirty if cur.isNull() else cur.united(self._prev_dirty))
        self._prev_dirty = cur
        if region.isValid() and not region.isEmpty():
            self.update(region)
        else:
            self.update()

    def annotation_count(self) -> int:
        return len(self._items)

    def _sync_geometry(self) -> None:
        self._desktop_rect = virtual_logical_rect()
        app = QApplication.instance()
        self._screen_map_cache = []
        if app is not None and sys.platform == "win32":
            try:
                from core.skydive import monitors_logical
                screens = list(app.screens())
                mons = list(monitors_logical())
                if len(screens) > 1 and mons:
                    used = set()
                    for scr in screens:
                        sg = scr.geometry()
                        dpr = float(scr.devicePixelRatio() or 1.0)
                        s_phys_cx = sg.x() + (sg.width() * dpr) * 0.5
                        s_phys_cy = sg.y() + (sg.height() * dpr) * 0.5
                        best_idx = -1
                        best_dist = float("inf")
                        for idx, (ml, mt, mw, mh) in enumerate(mons):
                            if idx in used or mw <= 0 or mh <= 0:
                                continue
                            dist = abs((ml + mw * 0.5) - s_phys_cx) + abs((mt + mh * 0.5) - s_phys_cy)
                            if dist < best_dist:
                                best_dist = dist
                                best_idx = idx
                        if best_idx >= 0:
                            used.add(best_idx)
                            self._screen_map_cache.append((mons[best_idx], sg))
            except Exception:
                self._screen_map_cache = []
        if app is None:
            return
        scr = app.primaryScreen()
        if scr is not None:
            geom = scr.virtualGeometry()
            if geom.isValid() and geom.width() > 0 and geom.height() > 0:
                self.setGeometry(geom)
                return
        dl, dt, dw, dh = self._desktop_rect
        self.setGeometry(dl, dt, max(1, dw), max(1, dh))

    def _on_tick(self) -> None:
        now = time.monotonic()
        kept: list[dict] = []
        had_expired = False
        for it in self._items:
            if it["expires"] > now:
                kept.append(it)
            else:
                had_expired = True
                btn = self._close_btns.pop(it["aid"], None)
                if btn is not None:
                    btn.close()
        self._items = kept
        cursor_flying = False
        cursor_expired = False
        if self._ai_cursor is not None:
            if not self._ai_cursor.get("persistent", False) and self._ai_cursor["expires"] <= now:
                self._ai_cursor = None
                cursor_expired = True
            else:
                pulse_end = float(self._ai_cursor.get("pulse_until") or 0.0)
                cursor_flying = now < max(self._ai_cursor["start"] + self._ai_cursor["dur_s"] + 0.05, pulse_end)
        want_ms = 30 if cursor_flying else 200
        if self._tick.interval() != want_ms:
            self._tick.setInterval(want_ms)
        if not self._items and self._ai_cursor is None:
            self._prev_dirty = QRect()
            self._tick.stop()
            self.hide()
            return
        if self._items or cursor_flying or cursor_expired or had_expired:
            self._update_dirty()
        else:
            # Stationary persistent cursor needs no 5 Hz background repaints once settled
            self._tick.stop()

    def closeEvent(self, event):
        for btn in list(self._close_btns.values()):
            btn.close()
        self._close_btns.clear()
        super().closeEvent(event)

    def paintEvent(self, event):
        if not self._items and self._ai_cursor is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        now = time.monotonic()

        for it in self._items:
            col = _palette_for_color(it["color"])
            kind = it["kind"]
            lx, ly, w, h = self._to_widget_rect(it["x"], it["y"], it["w"], it["h"])
            pulse = 0.72 + 0.28 * abs((now * 2.4) % 2.0 - 1.0)
            pen_col = with_alpha(col, 0.92 * pulse)

            if kind == "arrow":
                x2, y2, _, _ = self._to_widget_rect(it.get("x2", it["x"]), it.get("y2", it["y"]), 0, 0)
                p.setPen(QPen(pen_col, 3.0))
                p.drawLine(QPointF(lx, ly), QPointF(x2, y2))
                import math
                ang = math.atan2(y2 - ly, x2 - lx)
                head = QPolygonF([
                    QPointF(x2, y2),
                    QPointF(x2 - 14.0 * math.cos(ang - 0.45), y2 - 14.0 * math.sin(ang - 0.45)),
                    QPointF(x2 - 14.0 * math.cos(ang + 0.45), y2 - 14.0 * math.sin(ang + 0.45)),
                ])
                p.setBrush(pen_col)
                p.drawPolygon(head)
                label_anchor_x = int(lx)
                label_anchor_y = int(ly - 26)
            elif kind in ("ring", "cursor") or (w <= 0 and h <= 0):
                cx = lx + (w / 2.0 if w > 0 else 0.0)
                cy = ly + (h / 2.0 if h > 0 else 0.0)
                r_outer = 24.0 + 4.0 * pulse
                p.setPen(QPen(pen_col, 2.5))
                p.setBrush(with_alpha(col, 0.12))
                p.drawEllipse(QPoint(int(cx), int(cy)), int(r_outer), int(r_outer))
                p.setBrush(pen_col)
                p.drawEllipse(QPoint(int(cx), int(cy)), 5, 5)
                label_anchor_x = int(cx + r_outer + 8)
                label_anchor_y = int(cy - 12)
            else:
                rect = QRectF(lx, ly, max(18, w), max(18, h))
                poly = chamfer(rect, min(10.0, rect.width() * 0.15, rect.height() * 0.2))
                p.setPen(QPen(pen_col, 2.5))
                p.setBrush(with_alpha(col, 0.10))
                p.drawPolygon(poly)

                # Corner accent ticks
                p.setPen(QPen(QColor(C.WHITE), 2.0))
                tk = min(10.0, rect.width() * 0.25, rect.height() * 0.25)
                p.drawLine(int(rect.left()), int(rect.top()), int(rect.left() + tk), int(rect.top()))
                p.drawLine(int(rect.left()), int(rect.top()), int(rect.left()), int(rect.top() + tk))
                p.drawLine(int(rect.right()), int(rect.bottom()), int(rect.right() - tk), int(rect.bottom()))
                p.drawLine(int(rect.right()), int(rect.bottom()), int(rect.right()), int(rect.bottom() - tk))

                label_anchor_x = int(rect.left())
                label_anchor_y = int(rect.top() - 26 if rect.top() > 34 else rect.bottom() + 6)

            badge_text = ""
            if it.get("step") is not None:
                badge_text += f"#{it['step']} "
            badge_text += it["label"]
            badge_text = badge_text.strip()
            if badge_text:
                f = px_font(12, QFont.Weight.DemiBold)
                p.setFont(f)
                fm = p.fontMetrics()
                tw = fm.horizontalAdvance(badge_text) + 16
                th = fm.height() + 8
                bx = max(8, min(self.width() - tw - 8, label_anchor_x))
                by = max(8, min(self.height() - th - 8, label_anchor_y))
                pill = QRectF(bx, by, tw, th)
                p.setPen(QPen(col, 1.5))
                p.setBrush(qcol(C.PANEL, 232))
                p.drawPolygon(chamfer(pill, 6.0))
                p.setPen(QColor(C.WHITE))
                p.drawText(pill, Qt.AlignmentFlag.AlignCenter, badge_text)

        if self._ai_cursor is not None:
            cur = self._ai_cursor
            cx, cy = self._current_cursor_pos(now)
            px_pos, py_pos, _, _ = self._to_widget_rect(cx, cy, 0, 0)
            ccol = QColor(C.GREEN) if cur.get("persistent") else _palette_for_color(cur["color"])
            pulse = 0.78 + 0.22 * abs((now * 3.0) % 2.0 - 1.0)
            p.setPen(QPen(with_alpha(ccol, 0.92 * pulse), 2.2))
            p.setBrush(with_alpha(ccol, 0.16))
            p.drawEllipse(QPoint(int(px_pos), int(py_pos)), 17, 17)
            pulse_until = float(cur.get("pulse_until") or 0.0)
            arrive_t = cur["start"] + cur["dur_s"]
            if arrive_t <= now <= pulse_until:
                prog = (now - arrive_t) / max(0.02, pulse_until - arrive_t)
                rad = int(14 + 20 * prog)
                p.setPen(QPen(with_alpha(ccol, max(0.10, 0.85 * (1.0 - prog))), 2.4))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPoint(int(px_pos), int(py_pos)), rad, rad)

            arrow = QPolygonF([
                QPointF(px_pos, py_pos),
                QPointF(px_pos + 6.5, py_pos + 22.0),
                QPointF(px_pos + 11.5, py_pos + 14.5),
                QPointF(px_pos + 20.0, py_pos + 14.5),
            ])
            p.setPen(QPen(QColor(C.WHITE), 1.8))
            p.setBrush(ccol)
            p.drawPolygon(arrow)

            tag = f"AI · {cur['label']}" if cur.get("label") else "AI"
            f = px_font(10, QFont.Weight.Bold)
            p.setFont(f)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(tag) + 12
            th = fm.height() + 6
            tx = max(6, min(self.width() - tw - 6, int(px_pos + 20)))
            ty = max(6, min(self.height() - th - 6, int(py_pos + 18)))
            tag_rect = QRectF(tx, ty, tw, th)
            p.setPen(QPen(ccol, 1.4))
            p.setBrush(qcol(C.PANEL, 238))
            p.drawPolygon(chamfer(tag_rect, 5.0))
            p.setPen(QColor(C.WHITE))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, tag)

        p.end()


class SkydiveFloatingBar(QWidget):
    """Compact always-on-top Skydive HUD top-center panel excluded from screen capture."""

    mode_requested = pyqtSignal(str)
    pause_toggled = pyqtSignal(bool)
    mic_mute_toggled = pyqtSignal(bool)
    channel_toggled = pyqtSignal()
    voice_mode_toggled = pyqtSignal()
    speed_cycle_requested = pyqtSignal()
    color_cycle_requested = pyqtSignal()
    clear_annotations_requested = pyqtSignal()
    text_submitted = pyqtSignal(str)
    stop_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._mode = "off"
        self._effective_mode = "off"
        self._paused = False
        self._muted = False
        self._input_channel = "voice"
        self._voice_mode = "command"
        self._speed = "balanced"
        self._guide_color = "cyan"
        self._screen_sharing = False
        self._stream_target = ""
        self._active_app = ""
        self._perception_source = ""
        self._model_name = ""
        self._mouse_activity = "idle"
        self._task_status = "idle"
        self._preview_enabled = False
        self._last_visual_key: tuple | None = None
        self._drag_offset: QPoint | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self._frame = QWidget(self)
        self._frame.setObjectName("SkydiveBarFrame")
        self._frame.setStyleSheet(
            f"#SkydiveBarFrame {{ background: rgba(7, 13, 22, 238); border: 1px solid {C.BORDER_B}; border-radius: 8px; }}"
        )
        outer.addWidget(self._frame)

        col_lay = QVBoxLayout(self._frame)
        col_lay.setContentsMargins(10, 6, 10, 6)
        col_lay.setSpacing(5)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self._badge = QLabel("SKYDIVE · OFF")
        self._badge.setFont(px_font(10, QFont.Weight.Bold, spacing=0.8))
        row.addWidget(self._badge)

        self._inline_step = QLabel("Ready")
        self._inline_step.setFont(px_font(9, QFont.Weight.DemiBold))
        self._inline_step.setStyleSheet(f"color: {C.TEXT_MED}; padding: 0 6px;")
        self._inline_step.setMaximumWidth(210)
        row.addWidget(self._inline_step)

        self._share_pill = QLabel("○ SCREEN PRIVATE")
        self._share_pill.setFont(px_font(8, QFont.Weight.Bold, spacing=0.5))
        self._share_pill.setToolTip("Shows whether screen frames are actively streaming to AI")
        row.addWidget(self._share_pill)

        self._btn_auto = self._mk_btn("AUTO", lambda: self.mode_requested.emit("auto"))
        self._btn_auto.setToolTip("Auto mode: Guide for 'how do I' questions, UIA/Drive for actions")
        self._btn_guide = self._mk_btn("GUIDE", lambda: self.mode_requested.emit("guide"))
        self._btn_guide.setToolTip("Guide mode (Cyan): highlights & notes only — never moves mouse")
        self._btn_bg = self._mk_btn("BG", lambda: self.mode_requested.emit("background"))
        self._btn_bg.setToolTip("Background UIA mode: acts via accessibility without moving your pointer")
        self._btn_act = self._mk_btn("DRIVE", lambda: self.mode_requested.emit("act"))
        self._btn_act.setToolTip("Drive mode (Green): full mouse & keyboard control with green AI cursor")
        self._btn_dry = self._mk_btn("DRY", lambda: self.mode_requested.emit("dry_run"))
        self._btn_dry.setToolTip("Dry-run mode (Amber): previews planned clicks/keys without acting")
        self._btn_channel = self._mk_btn("VOICE", lambda: self.channel_toggled.emit())
        self._btn_channel.setToolTip("Switch Voice / Text mode in same session  [Ctrl+D]")
        self._btn_vmode = self._mk_btn("CMD", lambda: self.voice_mode_toggled.emit())
        self._btn_vmode.setToolTip("Toggle Command Mode vs Dictation Mode (continuous voice typing)")
        self._btn_preview = self._mk_btn("VIEW", self._toggle_preview)
        self._btn_preview.setToolTip("Show/hide compact live screen perception preview thumbnail")
        self._btn_speed = self._mk_btn("SPD:BAL", lambda: self.speed_cycle_requested.emit())
        self._btn_speed.setToolTip("Cycle action speed: Deliberate → Balanced → Fast")
        self._btn_color = self._mk_btn("COL:CYAN", lambda: self.color_cycle_requested.emit())
        self._btn_color.setToolTip("Cycle Guide mark color")
        self._btn_clear = self._mk_btn("CLEAR", lambda: self.clear_annotations_requested.emit())
        self._btn_clear.setToolTip("Clear all on-screen Guide marks")
        self._btn_mic = self._mk_btn("MIC ON", self._emit_mic_toggle)
        self._btn_pause = self._mk_btn("PAUSE", self._emit_pause_toggle)
        self._btn_pause.setToolTip("Pause / Resume active Skydive task")
        self._btn_stop = self._mk_btn("STOP", lambda: self.stop_requested.emit())
        self._btn_stop.setToolTip("Emergency stop [2×Esc]: cancel task & release keys/cursor")
        self._details_open = False
        self._btn_more = self._mk_btn("⋯", self._toggle_details)
        self._btn_more.setToolTip("Expand Skydive modes, speed, color & live telemetry")

        # Sleek primary top bar: Mode · Step · Share · Pause · CMD/DICT · Voice/Text · Mic · Stop · More
        for b in (
            self._btn_pause,
            self._btn_vmode,
            self._btn_channel,
            self._btn_mic,
            self._btn_stop,
            self._btn_more,
        ):
            row.addWidget(b)
        col_lay.addLayout(row)

        self._details_box = QWidget()
        det_lay = QVBoxLayout(self._details_box)
        det_lay.setContentsMargins(0, 4, 0, 0)
        det_lay.setSpacing(5)

        det_btns1 = QHBoxLayout()
        det_btns1.setContentsMargins(0, 0, 0, 0)
        det_btns1.setSpacing(5)
        mode_lbl = QLabel("MODE:")
        mode_lbl.setFont(px_font(8, QFont.Weight.Bold))
        mode_lbl.setStyleSheet(f"color: {C.TEXT_DIM};")
        det_btns1.addWidget(mode_lbl)
        for b in (
            self._btn_act,
            self._btn_auto,
            self._btn_guide,
            self._btn_bg,
            self._btn_dry,
        ):
            det_btns1.addWidget(b)
        det_btns1.addSpacing(8)
        for b in (
            self._btn_speed,
            self._btn_color,
            self._btn_clear,
            self._btn_preview,
        ):
            det_btns1.addWidget(b)
        det_btns1.addStretch(1)
        det_lay.addLayout(det_btns1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(10)

        self._step_lbl = QLabel("STEP: Idle")
        self._step_lbl.setFont(px_font(9, QFont.Weight.DemiBold))
        self._step_lbl.setStyleSheet(f"color: {C.PRI};")
        self._step_lbl.setMaximumWidth(300)
        row2.addWidget(self._step_lbl)

        self._transcript_lbl = QLabel("Ready · say a task or press Ctrl+D to type")
        self._transcript_lbl.setFont(px_font(9))
        self._transcript_lbl.setStyleSheet(f"color: {C.TEXT_MED};")
        self._transcript_lbl.setMaximumWidth(320)
        row2.addWidget(self._transcript_lbl, 1)

        self._caption = QLabel("Ctrl+Shift+Space Panel · 2×Esc Stop")
        self._caption.setFont(px_font(8))
        self._caption.setStyleSheet(f"color: {C.TEXT_DIM};")
        self._caption.setMaximumWidth(210)
        row2.addWidget(self._caption)
        det_lay.addLayout(row2)

        row3 = QHBoxLayout()
        row3.setContentsMargins(0, 0, 0, 0)
        row3.setSpacing(8)
        self._telemetry_lbl = QLabel("APP: —  |  SENS: UIA+OCR  |  MOUSE: IDLE  |  MODEL: —  |  TASK: IDLE")
        self._telemetry_lbl.setFont(px_font(9, QFont.Weight.DemiBold))
        self._telemetry_lbl.setStyleSheet(f"color: {C.TEXT_DIM};")
        row3.addWidget(self._telemetry_lbl, 1)
        det_lay.addLayout(row3)

        self._preview_lbl = QLabel()
        self._preview_lbl.setFixedSize(180, 100)
        self._preview_lbl.setStyleSheet(f"background: {C.BG}; border: 1px solid {C.BORDER_B}; border-radius: 4px;")
        self._preview_lbl.hide()
        det_lay.addWidget(self._preview_lbl)

        self._details_box.hide()
        col_lay.addWidget(self._details_box)

        self._quick_input = QLineEdit()
        self._quick_input.setPlaceholderText("Type command for Skydive (Ctrl+D for voice)…")
        self._quick_input.setFont(px_font(11))
        self._quick_input.setStyleSheet(
            f"QLineEdit {{ background: {C.PANEL2}; color: {C.WHITE}; border: 1px solid {C.BORDER_B}; padding: 3px 8px; }}"
        )
        self._quick_input.returnPressed.connect(self._submit_quick_input)
        self._quick_input.hide()
        col_lay.addWidget(self._quick_input)

        self._apply_visual_state()

    def _mk_btn(self, text: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setFixedHeight(24)
        b.setFont(px_font(10, QFont.Weight.DemiBold, spacing=0.8))
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        return b

    def _emit_pause_toggle(self) -> None:
        self.pause_toggled.emit(not self._paused)

    def _emit_mic_toggle(self) -> None:
        self.mic_mute_toggled.emit(not self._muted)

    def _submit_quick_input(self) -> None:
        txt = self._quick_input.text().strip()
        if not txt:
            return
        self._quick_input.clear()
        self.text_submitted.emit(txt)

    def showEvent(self, event):
        super().showEvent(event)
        apply_exclude_from_capture(self)
        apply_no_activate(self, self._input_channel != "text")
        self._position_top_center()

    def _set_text_focusable(self, can_focus: bool) -> None:
        apply_no_activate(self, not can_focus)
        want_no_focus = not can_focus
        cur_has_no_focus = bool(self.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        if cur_has_no_focus != want_no_focus:
            was_vis = self.isVisible()
            self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, want_no_focus)
            if was_vis:
                self.show()
                apply_exclude_from_capture(self)
                apply_no_activate(self, want_no_focus)
        if can_focus and self._quick_input.isVisible():
            self.activateWindow()
            self._quick_input.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _position_top_center(self) -> None:
        app = QApplication.instance()
        if app is None:
            return
        scr = app.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        self.adjustSize()
        x = avail.x() + max(0, (avail.width() - self.width()) // 2)
        y = avail.y() + 10
        self.move(x, y)

    def set_state(self, state: dict) -> None:
        self._mode = str(state.get("mode") or "off").lower()
        self._effective_mode = str(state.get("effective_mode") or ("guide" if self._mode == "auto" else self._mode)).lower()
        self._paused = bool(state.get("paused", False))
        if "muted" in state:
            self._muted = bool(state.get("muted", False))
        if "input_channel" in state:
            ch = str(state.get("input_channel") or "voice").strip().lower()
            self._input_channel = "text" if ch == "text" else "voice"
        if "voice_mode" in state:
            vm = str(state.get("voice_mode") or "command").strip().lower()
            self._voice_mode = "dictation" if vm == "dictation" else "command"
        if "active_app" in state:
            self._active_app = str(state.get("active_app") or "").strip()[:32]
        if "perception_source" in state:
            self._perception_source = str(state.get("perception_source") or "").strip()[:24]
        if "model_name" in state:
            self._model_name = str(state.get("model_name") or "").strip()[:28]
        if "mouse_activity" in state:
            self._mouse_activity = str(state.get("mouse_activity") or "idle").strip()[:20]
        if "task_status" in state:
            self._task_status = str(state.get("task_status") or "idle").strip()[:20]
        if "speed" in state:
            sp = str(state.get("speed") or "balanced").strip().lower()
            self._speed = sp if sp in ("deliberate", "balanced", "fast") else "balanced"
        if "guide_color" in state:
            self._guide_color = str(state.get("guide_color") or "cyan").strip().lower()
        self._screen_sharing = bool(state.get("screen_sharing", False)) and not self._paused and self._mode != "off"
        self._stream_target = str(state.get("stream_target") or "") if self._screen_sharing else ""
        caption = str(state.get("caption") or "").strip()
        timing = str(state.get("timing_summary") or "").strip()
        dry_steps = tuple(state.get("dry_run_steps") or ())
        step = str(state.get("current_step") or "").strip()
        transcript = " ".join(str(state.get("transcript") or "").split())

        vis_key = (
            self._mode,
            self._effective_mode,
            self._paused,
            self._muted,
            self._input_channel,
            self._voice_mode,
            self._speed,
            self._guide_color,
            self._screen_sharing,
            self._stream_target,
            self._active_app,
            self._perception_source,
            self._model_name,
            self._mouse_activity,
            self._task_status,
            self._preview_enabled,
            caption,
            timing,
            dry_steps,
            step,
            transcript,
        )
        should_show = self._should_show_bar()
        if vis_key == self._last_visual_key and self.isVisible() == should_show:
            return
        self._last_visual_key = vis_key

        if timing and caption:
            self._caption.setText(f"{caption} · {timing}"[:64])
        elif timing:
            self._caption.setText(timing[:64])
        else:
            self._caption.setText(caption if caption else "Ctrl+Shift+Space · 2×Esc Panic")
        if dry_steps and self._effective_mode == "dry_run":
            plan_txt = f"PLAN ({len(dry_steps)}): " + " → ".join(f"#{i + 1} {s}" for i, s in enumerate(dry_steps))
            step_disp = (plan_txt[:45] + "...") if len(plan_txt) > 48 else plan_txt
            self._step_lbl.setText(step_disp)
            self._step_lbl.setToolTip("\n".join(f"#{i + 1}: {s}" for i, s in enumerate(dry_steps)))
            self._inline_step.setText((f"Plan: {dry_steps[0]}"[:32] + "...") if len(f"Plan: {dry_steps[0]}") > 35 else f"Plan: {dry_steps[0]}")
        else:
            if not step and caption:
                step = caption
            step_disp = (step[:45] + "...") if len(step) > 48 else step
            self._step_lbl.setText(f"STEP: {step_disp}" if step_disp else "STEP: Idle")
            self._step_lbl.setToolTip("")
            if step_disp:
                self._inline_step.setText((step_disp[:30] + "...") if len(step_disp) > 33 else step_disp)
            elif self._active_app:
                self._inline_step.setText(self._active_app[:28])
            else:
                self._inline_step.setText("Paused" if self._paused else "Ready")
        if transcript:
            t_disp = ("..." + transcript[-58:]) if len(transcript) > 61 else transcript
            self._transcript_lbl.setText(t_disp)
        else:
            self._transcript_lbl.setText("Ready · say a task or press Ctrl+D to type")
        self._telemetry_lbl.setText(
            f"APP: {self._active_app or '—'}  |  "
            f"SENS: {(self._perception_source or 'UIA+OCR').upper()}  |  "
            f"MOUSE: {self._mouse_activity.upper()}  |  "
            f"MODEL: {self._model_name or '—'}  |  "
            f"TASK: {self._task_status.upper()}"
        )
        self._apply_visual_state()

        if not should_show:
            if self.isVisible():
                self.hide()
        else:
            self.adjustSize()
            if not self.isVisible():
                self.show()
                apply_exclude_from_capture(self)

    def _apply_visual_state(self) -> None:
        eff = self._effective_mode if self._mode == "auto" else self._mode
        if self._paused:
            badge_col = C.RED
            badge_txt = f"SKYDIVE · PAUSED ({self._mode.upper()})"
        elif self._mode == "auto":
            if eff == "act":
                badge_col = C.GREEN
                badge_txt = "SKYDIVE · AUTO→DRIVE"
            elif eff == "background":
                badge_col = "#38BDF8"
                badge_txt = "SKYDIVE · AUTO→BG"
            elif eff == "dry_run":
                badge_col = C.ACC2
                badge_txt = "SKYDIVE · AUTO→DRY"
            else:
                badge_col = C.PRI
                badge_txt = "SKYDIVE · AUTO→GUIDE"
        elif self._mode == "background":
            badge_col = "#38BDF8"
            badge_txt = "SKYDIVE · BG (UIA)"
        elif self._mode == "act":
            badge_col = C.GREEN
            badge_txt = "SKYDIVE · DRIVE"
        elif self._mode == "dry_run":
            badge_col = C.ACC2
            badge_txt = "SKYDIVE · DRY-RUN"
        elif self._mode == "guide":
            badge_col = C.PRI
            badge_txt = "SKYDIVE · GUIDE"
        else:
            badge_col = C.TEXT_DIM
            badge_txt = "SKYDIVE · OFF"

        self._frame.setStyleSheet(
            f"#SkydiveBarFrame {{ background: rgba(7, 13, 22, 238); border: 1px solid {badge_col}; border-radius: 8px; }}"
        )
        self._badge.setText(badge_txt)
        self._badge.setStyleSheet(f"color: {badge_col}; padding-right: 4px;")
        if self._screen_sharing:
            dest = self._stream_target or "MODEL"
            self._share_pill.setText(f"● LIVE → {dest}")
            self._share_pill.setStyleSheet(
                f"color: {C.ACC2}; border: 1px solid {C.ACC2}; border-radius: 4px; padding: 1px 6px;"
            )
        else:
            self._share_pill.setText("○ SCREEN PRIVATE")
            self._share_pill.setStyleSheet(
                f"color: {C.TEXT_DIM}; border: 1px solid {C.BORDER}; border-radius: 4px; padding: 1px 6px;"
            )
        self._btn_pause.setText("RESUME" if self._paused else "PAUSE")
        is_text = self._input_channel == "text"
        self._btn_channel.setText("TEXT" if is_text else "VOICE")
        ch_col = C.ACC2 if is_text else C.PRI
        self._btn_channel.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {ch_col}; "
            f"border: 1px solid {ch_col}; padding: 0 8px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; }}"
        )
        was_text = bool(not (self.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
        self._quick_input.setVisible(is_text and self._mode != "off")
        if is_text and self._mode != "off":
            if not was_text:
                self._set_text_focusable(True)
        elif was_text:
            self._set_text_focusable(False)
        is_dict = self._voice_mode == "dictation"
        self._btn_vmode.setText("DICT" if is_dict else "CMD")
        vm_col = C.GREEN if is_dict else C.PRI
        self._btn_vmode.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {vm_col}; border: 1px solid {vm_col}; padding: 0 7px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; }}"
        )
        pv_col = C.PRI if self._preview_enabled else C.TEXT_DIM
        self._btn_preview.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {pv_col}; border: 1px solid {pv_col}; padding: 0 7px; }}"
        )
        sp_tag = {"deliberate": "SPD:DELIB", "balanced": "SPD:BAL", "fast": "SPD:FAST"}.get(self._speed, "SPD:BAL")
        self._btn_speed.setText(sp_tag)
        self._btn_speed.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED}; border: 1px solid {C.BORDER_B}; padding: 0 7px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; }}"
        )
        g_qcol = _palette_for_color(self._guide_color).name()
        self._btn_color.setText(f"COL:{self._guide_color.upper()[:6]}")
        self._btn_color.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {g_qcol}; border: 1px solid {g_qcol}; padding: 0 7px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; }}"
        )
        self._btn_clear.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED}; border: 1px solid {C.BORDER_B}; padding: 0 7px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; border-color: {C.PRI}; }}"
        )
        self._btn_mic.setText("MIC MUTED" if self._muted else "MIC ON")
        mic_col = C.RED if self._muted else C.GREEN
        self._btn_mic.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {mic_col}; "
            f"border: 1px solid {mic_col}; padding: 0 8px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; }}"
        )

        for mode_name, btn, accent in (
            ("auto", self._btn_auto, C.WHITE),
            ("guide", self._btn_guide, C.PRI),
            ("background", self._btn_bg, "#38BDF8"),
            ("act", self._btn_act, C.GREEN),
            ("dry_run", self._btn_dry, C.ACC2),
        ):
            active = self._mode == mode_name
            bg = C.PRI_GHO if active else C.PANEL2
            fg = accent if active else C.TEXT_DIM
            bd = accent if active else C.BORDER
            btn.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {bd}; padding: 0 8px; }}"
                f"QPushButton:hover {{ color: {C.WHITE}; border-color: {accent}; }}"
            )

        self._btn_pause.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {C.ACC2 if self._paused else C.TEXT_MED}; "
            f"border: 1px solid {C.BORDER_B}; padding: 0 8px; }}"
            f"QPushButton:hover {{ color: {C.WHITE}; }}"
        )
        self._btn_stop.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {C.RED}; "
            f"border: 1px solid {C.RED}; padding: 0 8px; }}"
            f"QPushButton:hover {{ background: {C.RED}; color: {C.BG}; }}"
        )

        self._btn_more.setStyleSheet(
            f"QPushButton {{ background: {C.PANEL2}; color: {C.PRI if self._details_open else C.TEXT_DIM}; border: 1px solid {C.BORDER_B}; padding: 0 7px; }}"
        )

    def _should_show_bar(self) -> bool:
        return self._mode != "off"

    def _toggle_details(self) -> None:
        self._details_open = not self._details_open
        self._details_box.setVisible(self._details_open and self._mode != "off")
        self._apply_visual_state()
        self.adjustSize()
        show_now = self._should_show_bar()
        if self.isVisible() != show_now:
            self.setVisible(show_now)
            if show_now:
                apply_exclude_from_capture(self)

    def _toggle_preview(self) -> None:
        self._preview_enabled = not self._preview_enabled
        if self._preview_enabled and not self._details_open:
            self._details_open = True
            self._details_box.setVisible(self._mode != "off")
        self._preview_lbl.setVisible(self._preview_enabled and self._mode != "off")
        self._apply_visual_state()
        self.adjustSize()
        show_now = self._should_show_bar()
        if self.isVisible() != show_now:
            self.setVisible(show_now)
            if show_now:
                apply_exclude_from_capture(self)

    def set_preview_jpeg(self, jpeg_bytes: bytes) -> None:
        if not self._preview_enabled or not jpeg_bytes:
            return
        from PyQt6.QtGui import QImage, QPixmap
        img = QImage.fromData(jpeg_bytes, "JPG")
        if not img.isNull():
            pix = QPixmap.fromImage(img).scaled(
                self._preview_lbl.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._preview_lbl.setPixmap(pix)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)
