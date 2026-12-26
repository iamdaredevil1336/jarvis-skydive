"""Background Windows UI Automation driver for Mark LVIII Skydive (P4.3).

Executes UI controls via UIA patterns (`InvokePattern`, `SelectionItemPattern`,
`TogglePattern`, `ExpandCollapsePattern`, `ValuePattern`, `ScrollPattern`) WITHOUT
moving the user's pointer or generating global mouse/keyboard events.

If a target lacks UIA pattern support (or on macOS/Linux), returns
``needs_drive=True`` so callers ask the user before falling back to Drive.
"""
from __future__ import annotations

from dataclasses import dataclass
import sys
from typing import Any, Callable

# Fixed Windows UI Automation pattern IDs
_UIA_INVOKE = 10000
_UIA_SELECTION = 10001
_UIA_VALUE = 10002
_UIA_SCROLL = 10004
_UIA_EXPAND_COLLAPSE = 10005
_UIA_SELECTION_ITEM = 10010
_UIA_TOGGLE = 10015


@dataclass
class BackgroundAct:
    """Structured result of a background UIA operation."""

    ok: bool
    action: str
    supported: bool = True
    needs_drive: bool = False
    pattern: str = ""
    detail: str = ""
    error: str = ""


def _rect_iou(r1: tuple[int, int, int, int], r2: tuple[int, int, int, int]) -> float:
    x1, y1, w1, h1 = r1
    x2, y2, w2, h2 = r2
    ax1, ay1, ax2, ay2 = x1, y1, x1 + max(0, w1), y1 + max(0, h1)
    bx1, by1, bx2, by2 = x2, y2, x2 + max(0, w2), y2 + max(0, h2)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = max(1, (w1 * h1) + (w2 * h2) - inter)
    return inter / float(union)


def _find_uia_info(element: Any = None, target_text: str = "", app_name: str = "") -> Any | None:
    """Find live `pywinauto.uia_element_info.UIAElementInfo` matching `element` or `target_text`."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from collections import deque
        from pywinauto.uia_element_info import UIAElementInfo
        from core.platform_support import ensure_dpi_awareness
        from core.screenview import fold, scale_factor
    except Exception:
        return None

    ensure_dpi_awareness()
    scale = scale_factor()
    user32 = ctypes.windll.user32
    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    want_name = fold(target_text or getattr(element, "name", "") or "")
    want_rect = getattr(element, "rect", None)

    cand_hwnds: list[int] = []
    if app_name:
        try:
            from core import appidentity

            for hw in appidentity._hwnds_for(app_name):
                if hw and hw not in cand_hwnds:
                    cand_hwnds.append(int(hw))
        except Exception:
            pass
    if fg_hwnd and fg_hwnd not in cand_hwnds:
        cand_hwnds.append(fg_hwnd)

    # Also include popup/dialog top-level HWNDs owned by the target PIDs.
    try:
        target_pids: set[int] = set()
        for hw in cand_hwnds:
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hw, ctypes.byref(pid))
            if pid.value:
                target_pids.add(int(pid.value))
        if target_pids:
            popup_hwnds: list[int] = []
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def _enum_cb(hwnd, _lp):
                try:
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    pid = ctypes.c_ulong(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if int(pid.value) in target_pids:
                        cls = ctypes.create_unicode_buffer(64)
                        user32.GetClassNameW(hwnd, cls, 64)
                        if cls.value in ("#32768", "#32770") or int(hwnd) not in cand_hwnds:
                            popup_hwnds.append(int(hwnd))
                except Exception:
                    pass
                return True

            user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
            for phw in popup_hwnds:
                if phw not in cand_hwnds:
                    cand_hwnds.insert(0, phw) if phw == fg_hwnd else cand_hwnds.append(phw)
    except Exception:
        pass

    roots: list[Any] = []
    for hw in cand_hwnds:
        try:
            roots.append(UIAElementInfo(hw))
        except Exception:
            continue
    if not roots:
        return None

    best_info = None
    best_score = -1.0
    queue: deque[tuple[Any, int]] = deque((r, 0) for r in roots)
    visited = 0
    while queue and visited < 600:
        node, depth = queue.popleft()
        visited += 1
        try:
            if want_rect is not None:
                rc = node.rectangle
                n_rect = (
                    int(round(rc.left * scale)),
                    int(round(rc.top * scale)),
                    int(round((rc.right - rc.left) * scale)),
                    int(round((rc.bottom - rc.top) * scale)),
                )
                iou = _rect_iou(want_rect, n_rect)
                if iou >= 0.75:
                    return node
                if iou > best_score:
                    best_score = iou
                    best_info = node
            if want_name:
                nm = fold(getattr(node, "name", "") or "")
                if nm and nm == want_name:
                    return node
            if depth < 12:
                for child in (node.children() or []):
                    queue.append((child, depth + 1))
        except Exception:
            continue
    return best_info if best_score >= 0.45 else None


def _default_win32_pattern_exec(op: str, *, element: Any = None, target_text: str = "", app_name: str = "", text: str = "", direction: str = "down", amount: int = 3) -> BackgroundAct:
    """Invoke live Windows UI Automation patterns cleanly via COM without pointer input."""
    if sys.platform != "win32":
        return BackgroundAct(
            ok=False,
            action=op,
            supported=False,
            needs_drive=True,
            error="Background UIA mode is only available on Windows.",
        )

    info = _find_uia_info(element=element, target_text=target_text, app_name=app_name)
    if info is None:
        return BackgroundAct(
            ok=False,
            action=op,
            supported=False,
            needs_drive=True,
            error="Target control could not be found in the UIA tree.",
        )

    raw = getattr(info, "element", None)
    if raw is None:
        return BackgroundAct(
            ok=False,
            action=op,
            supported=False,
            needs_drive=True,
            error="Control exposes no raw UIA element.",
        )

    try:
        if bool(getattr(raw, "CurrentIsPassword", False)):
            return BackgroundAct(
                ok=False,
                action=op,
                supported=True,
                needs_drive=False,
                error="Password/protected field denied in Background UIA.",
            )
    except Exception:
        pass

    try:
        from comtypes.gen import UIAutomationClient as _UIA
    except Exception as exc:
        return BackgroundAct(
            ok=False,
            action=op,
            supported=False,
            needs_drive=True,
            error=f"UIAutomationClient unavailable ({exc}).",
        )

    if op == "invoke":
        for pat_id, iface, pat_name, fn_name in (
            (_UIA_INVOKE, _UIA.IUIAutomationInvokePattern, "InvokePattern", "Invoke"),
            (_UIA_SELECTION_ITEM, _UIA.IUIAutomationSelectionItemPattern, "SelectionItemPattern", "Select"),
            (_UIA_TOGGLE, _UIA.IUIAutomationTogglePattern, "TogglePattern", "Toggle"),
            (_UIA_EXPAND_COLLAPSE, _UIA.IUIAutomationExpandCollapsePattern, "ExpandCollapsePattern", "Expand"),
        ):
            try:
                pat = raw.GetCurrentPattern(pat_id)
                if pat:
                    typed = pat.QueryInterface(iface)
                    getattr(typed, fn_name)()
                    return BackgroundAct(ok=True, action="invoke", pattern=pat_name, detail=f"UIA {pat_name}.{fn_name}()")
            except Exception:
                continue
        return BackgroundAct(
            ok=False,
            action="invoke",
            supported=False,
            needs_drive=True,
            error="Control supports neither Invoke, SelectionItem, Toggle, nor ExpandCollapse pattern.",
        )

    if op == "set_value":
        try:
            pat = raw.GetCurrentPattern(_UIA_VALUE)
            if pat:
                vp = pat.QueryInterface(_UIA.IUIAutomationValuePattern)
                if getattr(vp, "CurrentIsReadOnly", 0):
                    return BackgroundAct(
                        ok=False,
                        action="set_value",
                        supported=False,
                        needs_drive=True,
                        error="Target UIA ValuePattern is read-only.",
                    )
                vp.SetValue(str(text or ""))
                return BackgroundAct(ok=True, action="set_value", pattern="ValuePattern", detail=f"UIA ValuePattern.SetValue({len(text)} chars)")
        except Exception as exc:
            return BackgroundAct(
                ok=False,
                action="set_value",
                supported=False,
                needs_drive=True,
                error=f"ValuePattern.SetValue failed: {exc}",
            )
        return BackgroundAct(
            ok=False,
            action="set_value",
            supported=False,
            needs_drive=True,
            error="Target control does not support UIA ValuePattern.",
        )

    if op == "scroll":
        try:
            pat = raw.GetCurrentPattern(_UIA_SCROLL)
            if pat:
                sp = pat.QueryInterface(_UIA.IUIAutomationScrollPattern)
                no_amt = _UIA.ScrollAmount_NoAmount
                small_dec = _UIA.ScrollAmount_SmallDecrement
                small_inc = _UIA.ScrollAmount_SmallIncrement
                h_amt, v_amt = no_amt, no_amt
                if direction == "down":
                    v_amt = small_inc
                elif direction == "up":
                    v_amt = small_dec
                elif direction == "right":
                    h_amt = small_inc
                elif direction == "left":
                    h_amt = small_dec
                for _ in range(max(1, min(10, int(amount)))):
                    sp.Scroll(h_amt, v_amt)
                return BackgroundAct(ok=True, action="scroll", pattern="ScrollPattern", detail=f"UIA ScrollPattern ({direction} x{amount})")
        except Exception as exc:
            return BackgroundAct(
                ok=False,
                action="scroll",
                supported=False,
                needs_drive=True,
                error=f"ScrollPattern failed: {exc}",
            )
        return BackgroundAct(
            ok=False,
            action="scroll",
            supported=False,
            needs_drive=True,
            error="Target control does not support UIA ScrollPattern.",
        )

    return BackgroundAct(
        ok=False,
        action=op,
        supported=False,
        needs_drive=True,
        error=f"Action '{op}' requires Drive mode (no background UIA equivalent).",
    )


class BackgroundUiaDriver:
    """Pointer-free Windows UIA executor with explicit fallback signal (`needs_drive`)."""

    def __init__(self, pattern_exec: Callable[..., BackgroundAct] | None = None):
        self._exec = pattern_exec or _default_win32_pattern_exec

    def execute(
        self,
        action: str,
        cmd: dict[str, Any],
        *,
        element: Any = None,
    ) -> BackgroundAct:
        act = str(action or "").strip().lower()
        target_text = str(cmd.get("target_text") or cmd.get("label") or "").strip()
        app_name = str(cmd.get("app_name") or "").strip()

        if element is not None and bool(getattr(element, "protected", False)):
            return BackgroundAct(
                ok=False,
                action=act,
                supported=True,
                needs_drive=False,
                error="Password/protected field blocked from Background UIA.",
            )

        if act in ("click", "double_click"):
            return self._exec("invoke", element=element, target_text=target_text, app_name=app_name)
        if act == "type":
            return self._exec("set_value", element=element, target_text=target_text, app_name=app_name, text=str(cmd.get("text") or ""))
        if act == "scroll":
            return self._exec(
                "scroll",
                element=element,
                target_text=target_text,
                app_name=app_name,
                direction=str(cmd.get("direction") or "down"),
                amount=int(cmd.get("amount") or 3),
            )
        if act == "open":
            # Opening an app via OS launcher does not move user pointer
            from actions.open_app import open_app
            res = open_app({"app_name": str(cmd.get("target") or "")})
            ok = "status=failed" not in str(res)
            return BackgroundAct(ok=ok, action="open", supported=True, needs_drive=not ok, detail=str(res), error="" if ok else str(res))

        return BackgroundAct(
            ok=False,
            action=act,
            supported=False,
            needs_drive=True,
            error=f"'{act}' cannot run in pointer-free Background mode.",
        )
