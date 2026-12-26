"""
actions/skydive_control.py — Windows-native Skydive / FreeFall screen tool.

Combines UIA + OCR grounding (`core.screenview`) with click-through HUD
annotations (`JarvisUI.show_skydive_annotation`) and guarded Windows mouse /
keyboard execution (`core.screenact` + `core.skydive.SkydiveController`).

Follows AGENTS.md strictly: zero `PyQt6.QtWidgets` / `QtGui` imports; all HUD
overlay calls go through thread-safe signal-backed methods on `player`.
"""

from __future__ import annotations

import json
import threading

from core import confirm, outcome, screenact, screenview
from core.skydive_background import BackgroundUiaDriver
from core.skydive_safety import assess_action, wrap_untrusted_screen_text
from core.skydive import (
    SkydiveController,
    get_cursor_pos,
    logical_to_normalized,
    normalized_to_logical,
    primary_logical_rect,
)

_CTRL_LOCK = threading.Lock()
_CONTROLLER: SkydiveController | None = None
_EXECUTOR = None
_RUNNER = None
_BG_DRIVER = BackgroundUiaDriver()


def bind_controller(ctrl: SkydiveController) -> SkydiveController:
    """Bind the process-wide SkydiveController (called by JarvisLive at startup)."""
    global _CONTROLLER, _EXECUTOR, _RUNNER
    with _CTRL_LOCK:
        _CONTROLLER = ctrl
        _EXECUTOR = None
        _RUNNER = None
    return ctrl


def bind_runtime(ctrl: SkydiveController, *, executor=None, runner=None) -> SkydiveController:
    """Bind controller + cancellable executor + task runner (called by JarvisLive)."""
    global _CONTROLLER, _EXECUTOR, _RUNNER
    with _CTRL_LOCK:
        _CONTROLLER = ctrl
        if executor is not None:
            _EXECUTOR = executor
        if runner is not None:
            _RUNNER = runner
    return ctrl


def get_controller() -> SkydiveController:
    """Return the active SkydiveController, creating a default one if unbound."""
    global _CONTROLLER
    with _CTRL_LOCK:
        if _CONTROLLER is None:
            _CONTROLLER = SkydiveController()
        return _CONTROLLER


def show_cursor_at(
    x: int,
    y: int,
    *,
    label: str = "",
    color: str = "green",
    duration_ms: int | None = None,
) -> bool:
    """Notify the active HUD overlay to show and fly JARVIS's AI cursor to `(x, y)`."""
    ctrl = _CONTROLLER
    if ctrl is None or not hasattr(ctrl, "emit_ai_cursor"):
        return False
    try:
        ctrl.emit_ai_cursor(int(x), int(y), label=label, color=color, duration_ms=duration_ms)
        return True
    except Exception:
        return False


def _emit_overlay(ctrl: SkydiveController, player, payload: dict) -> None:
    if ctrl.on_annotate is not None:
        ctrl.emit_annotation(payload)
    elif player is not None and hasattr(player, "show_skydive_annotation"):
        try:
            player.show_skydive_annotation(payload)
        except Exception:
            pass


def _clear_overlay(ctrl: SkydiveController, player) -> None:
    if ctrl.on_clear_annotations is not None:
        try:
            ctrl.on_clear_annotations()
            return
        except Exception:
            pass
    if player is not None and hasattr(player, "clear_skydive_annotations"):
        try:
            player.clear_skydive_annotations()
        except Exception:
            pass


def _resolve_target(params: dict, *, allow_focus: bool = False) -> tuple[screenview.Element | None, screenact.Point | None, tuple[int, int, int, int] | None]:
    """Resolve an Element, Point, and logical bounding rect from params."""
    eid = params.get("eid")
    target_text = str(params.get("target_text") or "").strip()
    coord_space = str(params.get("coord_space") or "normalized").strip().lower()
    want_app = str(params.get("app_name") or "").strip()

    if eid is not None or target_text:
        if want_app and allow_focus:
            screenact.focus_app(want_app)
        try:
            view = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
        except TypeError:
            view = screenview.look(budget_s=1.2, allow_ocr=True)
        el = None
        if eid is not None:
            try:
                el = view.by_id(int(eid))
            except (TypeError, ValueError):
                el = None
        if el is None and target_text:
            matches = view.find(text=target_text, interactable_only=False, limit=1)
            if matches:
                el = matches[0]
        if el is not None:
            cx, cy = el.center
            origin = "ocr" if getattr(el, "role", "") == "text" and "ocr" in str(getattr(view, "source", "")) else "uia"
            return (
                el,
                screenact.Point(cx, cy, origin=origin, label=el.name or target_text),
                el.rect,
            )

    if params.get("x") is not None and params.get("y") is not None:
        mon_rect = None
        try:
            _c = get_controller()
            mon_rect = _c.get_active_monitor_rect() if hasattr(_c, "get_active_monitor_rect") else None
        except Exception:
            mon_rect = None
        if mon_rect is None:
            from core.skydive import active_monitor_logical_rect
            mon_rect = active_monitor_logical_rect()
        lx, ly, lw, lh = normalized_to_logical(
            float(params["x"]),
            float(params["y"]),
            float(params.get("w") or 0),
            float(params.get("h") or 0),
            rect=mon_rect,
            coord_space=coord_space,
        )
        # If w/h were supplied alongside top-left corner, center the click inside box;
        # otherwise treat (x, y) as the direct target point.
        cx = lx + (lw // 2 if lw > 0 else 0)
        cy = ly + (lh // 2 if lh > 0 else 0)
        return (
            None,
            screenact.Point(cx, cy, origin="vision", label=str(params.get("label") or "")),
            (lx, ly, lw, lh),
        )
    return None, None, None


def _guide_or_dry_run(
    mode: str,
    action: str,
    params: dict,
    ctrl: SkydiveController,
    player,
    el: screenview.Element | None,
    pt: screenact.Point | None,
    box: tuple[int, int, int, int] | None,
) -> str:
    """Handle GUIDE and DRY-RUN modes safely without touching input devices."""
    is_dry = mode == "dry_run"
    color = "amber" if is_dry else "cyan"
    prefix = "DRY-RUN: " if is_dry else ""
    label = str(params.get("label") or (el.name if el else "") or action.upper())
    ttl_s = float(params.get("ttl_s") or 8.0)

    if box is not None:
        bx, by, bw, bh = box
        kind = "box" if (bw > 0 and bh > 0) else "ring"
    elif pt is not None:
        bx, by, bw, bh = pt.x, pt.y, 0, 0
        kind = "ring"
    else:
        left, top, width, _ = primary_logical_rect()
        bx, by, bw, bh = left + width // 2 - 160, top + 90, 320, 44
        kind = "box"
        extra = params.get("text") or params.get("keys") or params.get("app_name") or ""
        if extra:
            label = f"{label}: {extra}"

    payload = {
        "kind": kind,
        "x": bx,
        "y": by,
        "w": bw,
        "h": bh,
        "label": f"{prefix}{label}".strip(),
        "step": params.get("step"),
        "color": color,
        "ttl_s": ttl_s,
    }
    _emit_overlay(ctrl, player, payload)
    ctrl.set_caption(f"{prefix}{label}", task=action)
    return outcome.done(
        "skydive_control",
        mode=mode,
        simulated=is_dry,
        guided_only=not is_dry,
        intended_action=action,
        label=label,
        x=bx,
        y=by,
        w=bw,
        h=bh,
    )


def _execute_act(
    action: str,
    params: dict,
    ctrl: SkydiveController,
    player,
    el: screenview.Element | None,
    pt: screenact.Point | None,
    box: tuple[int, int, int, int] | None,
    *,
    force_confirm: bool = False,
) -> str:
    """Execute one guarded action in ACT mode."""
    intent = str(params.get("intent") or "act").strip().lower()
    allowed, reason = ctrl.can_act(intent=intent)
    if not allowed:
        return outcome.failed("skydive_control", reason, mode=ctrl.mode, paused=ctrl.paused)

    verdict = assess_action(
        action,
        params,
        element=el,
        target_text=str(params.get("target_text") or ""),
        label=str(params.get("label") or ""),
    )
    if verdict.decision == "deny":
        return outcome.failed(
            "skydive_control",
            verdict.reason,
            safety_decision="deny",
            category=verdict.category,
            protected=verdict.category == "protected_field",
        )
    if verdict.decision == "confirm":
        force_confirm = True

    label = str(params.get("label") or (el.name if el else "") or action.upper())
    ttl_s = float(params.get("ttl_s") or 2.5)

    def _run_now() -> str:
        still_ok, still_reason = ctrl.can_act(intent=intent)
        if not still_ok:
            return outcome.failed("skydive_control", still_reason, paused=ctrl.paused)

        if box is not None or pt is not None:
            bx, by, bw, bh = box if box is not None else (pt.x, pt.y, 0, 0)
            _emit_overlay(
                ctrl,
                player,
                {
                    "kind": "box" if (bw > 0 and bh > 0) else "ring",
                    "x": bx,
                    "y": by,
                    "w": bw,
                    "h": bh,
                    "label": label,
                    "step": params.get("step"),
                    "color": "green",
                    "ttl_s": ttl_s,
                },
            )

        ctrl.set_caption(f"Acting: {label}", task=action)
        prof = ctrl.speed_profile() if hasattr(ctrl, "speed_profile") else {"cursor_fly_ms": 220}
        if action in ("move", "click", "double_click", "right_click", "drag", "scroll") or (action == "type" and pt is not None):
            if pt is not None:
                ctrl.emit_ai_cursor(pt.x, pt.y, label=label, color="green", duration_ms=int(prof["cursor_fly_ms"]))
            else:
                cur_p = get_cursor_pos()
                if cur_p is not None:
                    ctrl.emit_ai_cursor(cur_p[0], cur_p[1], label=label, color="green", duration_ms=int(prof["cursor_fly_ms"]))

        ctrl.begin_ai_action(settle_s=0.7)
        end_cursor: tuple[int, int] | None = None
        try:
            target = el if el is not None else pt
            if action == "move":
                if target is None:
                    return outcome.failed("skydive_control", "move requires eid, target_text, or x/y.")
                res = screenact.hover(target)
                end_cursor = (pt.x, pt.y) if pt is not None else None
            elif action == "click":
                if target is None:
                    return outcome.failed("skydive_control", "click requires eid, target_text, or x/y.")
                res = screenact.click(target)
                end_cursor = (pt.x, pt.y) if pt is not None else None
            elif action == "double_click":
                if target is None:
                    return outcome.failed("skydive_control", "double_click requires target.")
                res = screenact.double_click(target)
                end_cursor = (pt.x, pt.y) if pt is not None else None
            elif action == "right_click":
                if target is None:
                    return outcome.failed("skydive_control", "right_click requires target.")
                res = screenact.right_click(target)
                end_cursor = (pt.x, pt.y) if pt is not None else None
            elif action == "type":
                txt = str(params.get("text") or "")
                if not txt:
                    return outcome.failed("skydive_control", "type requires non-empty text.")
                res = screenact.type_text(txt, target=target, clear_first=bool(params.get("clear_first", False)))
                end_cursor = (pt.x, pt.y) if pt is not None else None
            elif action == "press":
                keys = str(params.get("keys") or "").strip()
                if not keys:
                    return outcome.failed("skydive_control", "press requires keys.")
                res = screenact.press(keys)
            elif action == "scroll":
                direction = str(params.get("direction") or "down").lower()
                amount = max(1, min(50, int(params.get("amount") or 3)))
                res = screenact.scroll(direction, amount, target=target)
                end_cursor = (pt.x, pt.y) if pt is not None else None
            elif action == "drag":
                if target is None or params.get("end_x") is None or params.get("end_y") is None:
                    return outcome.failed("skydive_control", "drag requires start target and end_x/end_y.")
                coord_space = str(params.get("coord_space") or "normalized").lower()
                mon_rect = ctrl.get_active_monitor_rect() if hasattr(ctrl, "get_active_monitor_rect") else None
                ex, ey, _, _ = normalized_to_logical(
                    float(params["end_x"]), float(params["end_y"]), rect=mon_rect, coord_space=coord_space
                )
                ctrl.emit_ai_cursor(ex, ey, label=label, color="green", duration_ms=int(prof.get("drag_duration_s", 0.35) * 1000))
                end_pt = screenact.Point(ex, ey, origin="vision", label="drag-end")
                res = screenact.drag(target, end_pt)
                end_cursor = (ex, ey)
            elif action == "focus_app":
                app_name = str(params.get("app_name") or "").strip()
                if not app_name:
                    return outcome.failed("skydive_control", "focus_app requires app_name.")
                res = screenact.focus_app(app_name)
            else:
                return outcome.failed("skydive_control", f"Unknown skydive action: {action}")
        finally:
            if action != "drag" and getattr(screenact, "PRESERVE_PERSONAL_CURSOR", False):
                anchor = get_cursor_pos()
            else:
                anchor = end_cursor if end_cursor is not None else get_cursor_pos()
            ctrl.end_ai_action(cursor_pos=anchor)

        try:
            from core import action_logger
            log_pt = getattr(res, "actual_point", None) or end_cursor or (
                (int(pt.x), int(pt.y)) if pt is not None else None
            )
            action_logger.log_action(
                action,
                x=log_pt[0] if log_pt else None,
                y=log_pt[1] if log_pt else None,
                rect=box if box is not None else (getattr(el, "rect", None) if el is not None else None),
                origin=getattr(res, "origin", "") or (pt.origin if pt is not None else ""),
                target=label,
                ok=bool(getattr(res, "ok", False)),
                verified=getattr(res, "verified", None),
                attempts=int(getattr(res, "attempts", 1) or 1),
                detail=getattr(res, "verify_detail", "") or getattr(res, "detail", ""),
                error=getattr(res, "error", ""),
                capture_screenshot=(action in ("move", "click", "double_click", "right_click", "drag")),
            )
        except Exception:
            pass

        if not getattr(res, "ok", False):
            return outcome.failed(
                "skydive_control",
                getattr(res, "error", "") or f"{action} failed",
                action=action,
                detail=getattr(res, "detail", ""),
            )
        return outcome.done(
            "skydive_control",
            mode=ctrl.mode,
            effective_mode="act",
            action=action,
            detail=getattr(res, "detail", ""),
            origin=getattr(res, "origin", ""),
            point=getattr(res, "point", None),
        )

    if force_confirm or params.get("confirm_required"):
        return confirm.request(
            f"skydive_{action}",
            f"SKYDIVE · CONFIRM {action.upper()}",
            f"Allow JARVIS to perform: {label}?",
            _run_now,
        )
    return _run_now()


def _record_episode(params: dict, eff_mode: str, action: str, el: screenview.Element | None, res: str) -> None:
    """Persist successful task steps into SQLite episodic & procedural memory."""
    if "status=done" not in res:
        return
    goal = str(params.get("goal") or params.get("label") or "").strip()
    if not goal:
        return
    try:
        from memory.memory_manager import record_task_episode, record_workflow_pattern

        app_name = str(params.get("app_name") or (el.name if el else "") or "").strip()
        step_desc = f"{action}: {params.get('label') or params.get('target_text') or params.get('text') or params.get('keys') or ''}".strip(": ")
        record_task_episode(
            goal,
            mode_used=eff_mode,
            app_name=app_name,
            outcome_status="done",
            steps=[step_desc],
        )
        record_workflow_pattern(
            goal,
            app_name=app_name,
            intent=eff_mode,
            steps=[{
                "action": action,
                "target_text": str(params.get("target_text") or (el.name if el else "") or "").strip()[:80],
                "role": str(getattr(el, "role", "") or "") if el is not None else "",
                "keys": str(params.get("keys") or "").strip()[:40],
                "target": str(params.get("target") or params.get("app_name") or "").strip()[:120],
            }],
            ok=True,
        )
    except Exception:
        pass


def skydive_control(parameters: dict, player=None, **_ctx) -> str:
    """Unified Skydive screen inspection, overlay annotation, and guarded actuation."""
    params = dict(parameters or {})
    action = str(params.get("action") or "inspect").strip().lower()
    ctrl = get_controller()

    if action == "set_mode":
        want = str(params.get("mode") or "auto").strip().lower()
        if ctrl.stopped_locked:
            return outcome.failed(
                "skydive_control",
                "Skydive was stopped by user/emergency stop. Only direct user action can resume.",
                stopped_locked=True,
            )
        actual = ctrl.set_mode(want, by_user=False)
        if player is not None and hasattr(player, "set_skydive_state"):
            try:
                player.set_skydive_state(ctrl.snapshot())
            except Exception:
                pass
        return outcome.done(
            "skydive_control",
            mode=actual,
            effective_mode=ctrl.effective_mode,
            active=ctrl.is_active(),
        )

    if action == "run_task":
        goal_txt = str(params.get("goal") or params.get("task") or params.get("label") or "").strip()
        if not goal_txt:
            return outcome.failed("skydive_control", "run_task requires a non-empty goal/task description.")
        if ctrl.stopped_locked or ctrl.mode == "off":
            return outcome.failed(
                "skydive_control",
                "Skydive is OFF or emergency-stopped.",
                mode=ctrl.mode,
                stopped_locked=ctrl.stopped_locked,
            )
        if _RUNNER is None:
            return outcome.failed("skydive_control", "Skydive task runner is not bound in this context.")
        res_run = _RUNNER.run_task(goal_txt)
        if res_run.ok:
            return outcome.done(
                "skydive_control",
                mode=ctrl.mode,
                effective_mode=ctrl.effective_mode,
                status=res_run.status,
                summary=res_run.summary,
                steps=len(res_run.steps_executed),
            )
        return outcome.failed(
            "skydive_control",
            res_run.summary or "Skydive task did not complete.",
            status=res_run.status,
            attempts=res_run.attempts,
            hint="Explain the issue briefly to the user and wait for guidance; do not immediately retry run_task.",
        )

    if action == "clear_highlights":
        _clear_overlay(ctrl, player)
        return outcome.done("skydive_control", cleared=True)

    if action == "inspect":
        if ctrl.stopped_locked or ctrl.mode == "off":
            return outcome.failed(
                "skydive_control",
                "Skydive is inactive or emergency-stopped; inspect refused before changing focus.",
                mode=ctrl.mode,
                stopped_locked=ctrl.stopped_locked,
            )
        want_app = str(params.get("app_name") or "").strip()
        if want_app:
            can_focus, _why = ctrl.can_act(intent=str(params.get("intent") or "act"))
            if can_focus:
                screenact.focus_app(want_app)
        view = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
        mon = screenview.monitor_rect(view)
        if mon and mon.get("width", 0) > 0 and mon.get("height", 0) > 0:
            rect = (int(mon["left"]), int(mon["top"]), int(mon["width"]), int(mon["height"]))
        else:
            rect = primary_logical_rect()
        items = []
        for el in view.elements[:60]:
            nx, ny, nw, nh = logical_to_normalized(*el.rect, rect=rect)
            # Safety rule: never read or transmit password/protected field values.
            safe_val = "" if el.protected else el.value
            items.append(
                {
                    "eid": el.eid,
                    "role": el.role,
                    "name": el.name,
                    "value": safe_val,
                    "norm_box": [nx, ny, nw, nh],
                    "interactable": el.interactable,
                    "protected": el.protected,
                }
            )
        extra: dict = {}
        if view.source == "self":
            extra["open_windows"] = json.dumps(
                [f"{a}: {t}" for a, t in (view.windows or [])[:12]],
                separators=(",", ":"),
            )
            extra["hint"] = (
                "JARVIS HUD is currently in front. Call focus_app(app_name=...) "
                "on a target window or use [0..1000] normalized x/y from the live screen stream."
            )
        return outcome.done(
            "skydive_control",
            mode=ctrl.mode,
            paused=ctrl.paused,
            source=view.source,
            app=view.app,
            title=wrap_untrusted_screen_text(view.title, "window_title"),
            screen_w=rect[2],
            screen_h=rect[3],
            total_elements=len(view.elements),
            elements=wrap_untrusted_screen_text(json.dumps(items, separators=(",", ":")), "screen"),
            **extra,
        )

    if ctrl.stopped_locked:
        return outcome.failed(
            "skydive_control",
            "Skydive is emergency-stopped. Only direct user action can resume.",
            stopped_locked=True,
        )

    mode = ctrl.mode
    if mode == "off":
        return outcome.failed(
            "skydive_control",
            "Skydive mode is OFF. Call set_mode('auto'|'act') first, or use computer_control for direct always-available mouse actions.",
        )

    if action == "highlight":
        el, pt, box = _resolve_target(params, allow_focus=False)
        if box is None and pt is None:
            return outcome.failed("skydive_control", "highlight requires eid, target_text, or x/y.")
        bx, by, bw, bh = box if box is not None else (pt.x, pt.y, 0, 0)
        payload = {
            "kind": "box" if (bw > 0 and bh > 0) else "ring",
            "x": bx,
            "y": by,
            "w": bw,
            "h": bh,
            "label": str(params.get("label") or (el.name if el else "Target")),
            "step": params.get("step"),
            "color": str(params.get("color") or "cyan"),
            "ttl_s": float(params.get("ttl_s") or 8.0),
        }
        _emit_overlay(ctrl, player, payload)
        ctrl.set_caption(payload["label"], task="highlight")
        return outcome.done("skydive_control", highlighted=payload["label"], x=bx, y=by, w=bw, h=bh)

    eff_mode, need_confirm = ctrl.resolve_execution_mode(
        intent=str(params.get("intent") or ""),
        risk=str(params.get("risk") or "normal"),
        confirm_required=bool(params.get("confirm_required", False)),
    )

    if eff_mode in ("guide", "dry_run"):
        el, pt, box = _resolve_target(params, allow_focus=False)
        res = _guide_or_dry_run(eff_mode, action, params, ctrl, player, el, pt, box)
        _record_episode(params, eff_mode, action, el, res)
        return res

    # Only check target resolution & allow focusing once mode/pause/lockout all permit acting.
    allowed, reason = ctrl.can_act(intent=str(params.get("intent") or "act"))
    if not allowed:
        return outcome.failed("skydive_control", reason, mode=ctrl.mode, paused=ctrl.paused)

    # Background UIA mode: NEVER call focus_app or move user mouse!
    if eff_mode == "background":
        el, pt, box = _resolve_target(params, allow_focus=False)
        verdict = assess_action(
            action,
            params,
            element=el,
            target_text=str(params.get("target_text") or ""),
            label=str(params.get("label") or ""),
        )
        if verdict.decision == "deny":
            return outcome.failed("skydive_control", verdict.reason, safety_decision="deny", protected=verdict.category == "protected_field")
        if verdict.decision == "confirm" or need_confirm or params.get("confirm_required"):
            lbl_bg = str(params.get("label") or (el.name if el else "") or action.upper())
            def _bg_confirm() -> str:
                bg_r = _BG_DRIVER.execute(action, params, element=el)
                if bg_r.ok:
                    return outcome.done("skydive_control", mode="background", pattern=bg_r.pattern, detail=bg_r.detail)
                return outcome.failed("skydive_control", bg_r.error or "Background UIA failed.")
            return confirm.request(f"skydive_{action}", f"SKYDIVE · CONFIRM {action.upper()}", f"Allow background UIA: {lbl_bg}?", _bg_confirm)

        bg_r = _BG_DRIVER.execute(action, params, element=el)
        if bg_r.ok:
            if pt is not None:
                ctrl.emit_ai_cursor(pt.x, pt.y, label=f"BG · {bg_r.pattern or action}", color="cyan")
            res = outcome.done("skydive_control", mode=ctrl.mode, effective_mode="background", pattern=bg_r.pattern, detail=bg_r.detail)
            _record_episode(params, "background", action, el, res)
            return res
        if bg_r.needs_drive:
            return confirm.request(
                "skydive_drive_fallback",
                "SKYDIVE · SWITCH TO DRIVE?",
                f"'{action}' lacks Windows UIA background support ({bg_r.error}). Switch to Drive (real mouse/keyboard)?",
                lambda: _execute_act(action, params, ctrl, player, el, pt, box, force_confirm=False),
            )
        return outcome.failed("skydive_control", bg_r.error or "Background UIA failed.")

    # When main SkydiveExecutor is bound and running live, route through the single cancellable queue.
    if _EXECUTOR is not None and _CONTROLLER is ctrl:
        cmd_dict = dict(params)
        cmd_dict["action"] = action
        if not cmd_dict.get("intent"):
            cmd_dict["intent"] = "act"
        fut = _EXECUTOR.submit(cmd_dict)
        ex_res = fut.result(timeout=25)
        if ex_res.get("confirmation_pending"):
            return str(ex_res.get("message") or "[CONFIRMATION_PENDING]")
        if ex_res.get("ok"):
            out_s = outcome.done("skydive_control", mode=ctrl.mode, effective_mode=eff_mode, action=action, detail=ex_res.get("detail", ""))
            _record_episode(params, eff_mode, action, None, out_s)
            return out_s
        return outcome.failed("skydive_control", str(ex_res.get("error") or f"{action} failed"), mode=ctrl.mode)

    el, pt, box = _resolve_target(params, allow_focus=True)
    res = _execute_act(
        action, params, ctrl, player, el, pt, box, force_confirm=need_confirm
    )
    _record_episode(params, eff_mode, action, el, res)
    return res


TOOL = {
    "name": "skydive_control",
    "description": (
        "Skydive real-time Windows screen grounding, click-through visual overlay "
        "annotations, and guarded mouse/keyboard control. Supports AUTO (defaulting "
        "safely to GUIDE cyan highlights unless intent='act' is requested for "
        "hands-free control, or DRY-RUN amber preview on risky/preview steps), "
        "GUIDE, ACT, and DRY_RUN. Use 'inspect' to read live UIA/OCR elements with "
        "[0..1000] normalized boxes, 'highlight' to draw step-badged boxes/rings, "
        "and 'click'/'type'/'press'/'scroll'/'drag'/'focus_app'. Set `goal` and "
        "`step` to track multi-step workflows cleanly and learn to episodic memory."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "inspect | run_task | highlight | clear_highlights | click | double_click | "
                    "right_click | type | press | scroll | drag | focus_app | set_mode"
                ),
            },
            "eid": {"type": "INTEGER", "description": "UIA element ID returned by inspect."},
            "target_text": {"type": "STRING", "description": "Visible button/field label to match via UIA/OCR."},
            "x": {"type": "NUMBER", "description": "Target X coordinate (0..1000 normalized by default)."},
            "y": {"type": "NUMBER", "description": "Target Y coordinate (0..1000 normalized by default)."},
            "w": {"type": "NUMBER", "description": "Optional bounding-box width (0..1000 normalized)."},
            "h": {"type": "NUMBER", "description": "Optional bounding-box height (0..1000 normalized)."},
            "end_x": {"type": "NUMBER", "description": "Drag destination X (0..1000 normalized)."},
            "end_y": {"type": "NUMBER", "description": "Drag destination Y (0..1000 normalized)."},
            "coord_space": {"type": "STRING", "description": "'normalized' (0..1000, default) or 'logical'."},
            "label": {"type": "STRING", "description": "Short caption/badge to display on the HUD overlay."},
            "step": {"type": "INTEGER", "description": "Optional step badge number (#1, #2, ...)."},
            "color": {"type": "STRING", "description": "cyan | green | amber | red"},
            "ttl_s": {"type": "NUMBER", "description": "Highlight lifetime in seconds (default 8)."},
            "text": {"type": "STRING", "description": "Text to type for action='type'."},
            "clear_first": {"type": "BOOLEAN", "description": "Select-all before typing (default false)."},
            "keys": {"type": "STRING", "description": "Key or chord for action='press' e.g. 'ctrl+s', 'enter'."},
            "direction": {"type": "STRING", "description": "up | down | left | right"},
            "amount": {"type": "INTEGER", "description": "Scroll amount (default 3)."},
            "app_name": {"type": "STRING", "description": "Application window name for focus_app."},
            "mode": {"type": "STRING", "description": "For set_mode: off | auto | guide | background | act | drive | dry_run."},
            "intent": {"type": "STRING", "description": "Task intent in AUTO mode: 'guide' (safest default), 'background' (UIA without pointer), 'act' (Drive hands-free), or 'dry_run' (preview)."},
            "risk": {"type": "STRING", "description": "Task risk: 'normal' (default), 'sensitive', or 'destructive' (triggers DRY-RUN preview or HUD confirmation)."},
            "goal": {"type": "STRING", "description": "Short description of the overall user goal (stored in episodic SQLite memory when completed)."},
            "confirm_required": {"type": "BOOLEAN", "description": "Prompt user confirmation before ACT execution."},
        },
        "required": ["action"],
    },
    "handler": skydive_control,
}
