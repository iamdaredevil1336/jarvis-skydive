"""
core/skydive_executor.py — Single cancellable executor queue for Skydive commands.

All desktop commands (from InstantMatcher, StreamingPlanner, or tool calls)
flow sequentially through this single queue so two actions never race over the
pointer or keyboard. Before executing each item:
  1. Verifies controller mode / pause / emergency-stop lockout.
  2. Drops stale commands planned against an outdated screen timestamp.
  3. Re-checks target (UIA -> OCR -> coords) when needed.
  4. Runs deterministic code-level `assess_action()` safety check.
  5. Supports instant `cancel_all()` draining pending jobs, interrupting active
     sleeps/waits, and releasing any held modifier keys/buttons.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable

from core import confirm, outcome, screenact, screenview
from core.appidentity import fold
from core.search_pipeline import open_url_in_chrome
from core.skydive import (
    SkydiveController,
    get_cursor_pos,
    normalized_to_logical,
    primary_logical_rect,
    release_held_modifiers,
)
from core.skydive_background import BackgroundUiaDriver
from core.skydive_instant import normalize_web_target
from core.skydive_safety import assess_action

_OVERLAY_VERBS = frozenset({"point", "circle", "arrow", "highlight", "note", "clear_highlights"})
_DIALOGUE_VERBS = frozenset({"say", "done", "wait"})
_INPUT_VERBS = frozenset(
    {"move", "click", "double_click", "right_click", "drag", "scroll", "type", "press", "open", "focus_app"}
)


@dataclass
class ExecutorJob:
    cmd: dict[str, Any]
    frame_ts: float | None = None
    generation: int = 0
    future: Future = field(default_factory=Future)


class ScreenActDriver:
    """Default real-OS input driver backed by core.screenact & open_app."""

    supports_speed: bool = True

    def move(self, target, *, duration: float | None = None) -> Any:
        return screenact.hover(target, duration=duration)

    def click(self, target, button: str = "left", clicks: int = 1, *, move_duration: float | None = None) -> Any:
        return screenact.click(target, button=button, clicks=clicks, move_duration=move_duration)

    def double_click(self, target, *, move_duration: float | None = None) -> Any:
        return screenact.double_click(target, move_duration=move_duration)

    def right_click(self, target, *, move_duration: float | None = None) -> Any:
        return screenact.right_click(target, move_duration=move_duration)

    def drag(self, start, end, *, duration: float = 0.45, move_duration: float | None = None) -> Any:
        return screenact.drag(start, end, duration=duration, move_duration=move_duration)

    def scroll(self, direction: str, amount: int, target=None, *, move_duration: float | None = None) -> Any:
        return screenact.scroll(direction, amount, target=target, move_duration=move_duration)

    def type_text(self, text: str, target=None, clear_first: bool = False) -> Any:
        return screenact.type_text(text, target=target, clear_first=clear_first)

    def press(self, keys: str) -> Any:
        return screenact.press(keys)

    def focus_app(self, app_name: str) -> Any:
        return screenact.focus_app(app_name)

    def open_target(self, target: str) -> Any:
        clean = str(target or "").strip()
        web_url = normalize_web_target(clean)
        if web_url:
            try:
                opened = open_url_in_chrome(web_url)
                if not opened:
                    from actions.open_app import open_app
                    res = open_app({"app_name": web_url})
                    ok = "status=failed" not in str(res)
                    return screenact.Act(ok=ok, action="open", target=web_url, detail=str(res), error="" if ok else str(res))
                return screenact.Act(ok=True, action="open", target=web_url, detail=f"opened URL in Chrome: {web_url}")
            except Exception as exc:
                return screenact.Act(ok=False, action="open", target=web_url, error=str(exc))

        low = clean.lower().rstrip("\\/")
        known_folders = {"downloads", "documents", "desktop", "pictures", "videos", "music"}
        looks_like_dir = low in known_folders or os.path.isdir(clean) or (
            (":\\" in clean or ":/" in clean or clean.startswith(("\\\\", "~/")))
            and not low.endswith((".exe", ".lnk", ".bat", ".cmd", ".msi"))
        )
        if looks_like_dir:
            try:
                from actions.file_controller import open_folder
                res = open_folder({"folder": clean})
                ok = "status=failed" not in str(res)
                return screenact.Act(ok=ok, action="open", target=clean, detail=str(res), error="" if ok else str(res))
            except Exception:
                pass

        from actions.open_app import open_app

        res = open_app({"app_name": clean})
        ok = "status=failed" not in str(res)
        return screenact.Act(ok=ok, action="open", detail=str(res), error="" if ok else str(res))


class SkydiveExecutor:
    """Single-worker sequential cancellable queue for Skydive actions."""

    def __init__(
        self,
        controller: SkydiveController,
        *,
        driver: Any | None = None,
        background_driver: BackgroundUiaDriver | None = None,
        on_say: Callable[[str], None] | None = None,
        on_done: Callable[[str], None] | None = None,
        on_annotate: Callable[[dict], None] | None = None,
        on_clear: Callable[[], None] | None = None,
        confirm_handler: Callable[[str, str, str, Callable[[], str]], str] | None = None,
        max_frame_age_s: float = 15.0,
    ):
        self.controller = controller
        self.driver = driver or ScreenActDriver()
        self.background_driver = background_driver or BackgroundUiaDriver()
        self.on_say = on_say
        self.on_done = on_done
        self.on_annotate = on_annotate
        self.on_clear = on_clear
        self.confirm_handler = confirm_handler or confirm.request
        self.max_frame_age_s = float(max_frame_age_s)

        self._q: queue.Queue[ExecutorJob | None] = queue.Queue()
        self._lock = threading.RLock()
        self._generation = 0
        self._cancel_event = threading.Event()
        self._latest_frame_ts: float | None = None
        self._stop_worker = False
        self._thread = threading.Thread(target=self._run_loop, name="skydive-executor", daemon=True)
        self._thread.start()

    def note_screen_frame(self, frame_ts: float) -> None:
        with self._lock:
            self._latest_frame_ts = float(frame_ts)

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def pending_count(self) -> int:
        return self._q.qsize()

    def submit(self, cmd: dict[str, Any], *, frame_ts: float | None = None) -> Future:
        """Enqueue one parsed command; returns a Future resolving to a result dict."""
        with self._lock:
            self._cancel_event.clear()
            gen = self._generation
        job = ExecutorJob(cmd=dict(cmd or {}), frame_ts=frame_ts, generation=gen)
        self._q.put(job)
        return job.future

    def cancel_all(self, reason: str = "cancelled") -> int:
        """Cancel active waits and drain all pending commands immediately."""
        release_held_modifiers()
        with self._lock:
            self._generation += 1
            self._cancel_event.set()
        drained = 0
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is not None and not item.future.done():
                item.future.set_result(
                    {"ok": False, "cancelled": True, "reason": reason, "action": item.cmd.get("action", "")}
                )
                drained += 1
        return drained

    def shutdown(self) -> None:
        self._stop_worker = True
        self.cancel_all("shutdown")
        self._q.put(None)
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _is_cancelled(self, gen: int) -> bool:
        with self._lock:
            return self._cancel_event.is_set() or gen != self._generation or self._stop_worker

    def _is_stale(self, frame_ts: float | None) -> tuple[bool, str]:
        if frame_ts is None:
            return False, ""
        now = time.monotonic()
        if (now - frame_ts) > self.max_frame_age_s:
            return True, f"Command dropped: planned from stale frame ({now - frame_ts:.1f}s old)."
        with self._lock:
            latest = self._latest_frame_ts
        if latest is not None and (latest - frame_ts) > 2.5:
            return True, "Command dropped: screen changed significantly since planning."
        return False, ""

    def _run_loop(self) -> None:
        while not self._stop_worker:
            job = self._q.get()
            if job is None:
                break
            if job.future.done():
                continue
            if self._is_cancelled(job.generation):
                job.future.set_result({"ok": False, "cancelled": True, "reason": "cancelled"})
                continue
            t_job0 = time.monotonic()
            try:
                res = self._execute_job(job)
            except Exception as exc:
                res = {"ok": False, "error": str(exc), "action": job.cmd.get("action", "")}
            if isinstance(res, dict):
                res.setdefault("action_ms", round((time.monotonic() - t_job0) * 1000.0, 2))
            if not job.future.done():
                job.future.set_result(res)

    def _execute_job(self, job: ExecutorJob) -> dict[str, Any]:
        cmd = job.cmd
        action = str(cmd.get("action") or "").strip().lower()
        step_desc = str(cmd.get("label") or cmd.get("target") or cmd.get("target_text") or cmd.get("keys") or action).strip()
        if action and hasattr(self.controller, "set_step"):
            try:
                self.controller.set_step(f"{action.upper()}: {step_desc}" if step_desc != action else action.upper())
            except Exception:
                pass

        if self.controller.stopped_locked:
            return {"ok": False, "action": action, "error": "Emergency stop locked; user resume required."}

        stale, stale_msg = self._is_stale(job.frame_ts)
        if stale:
            return {"ok": False, "action": action, "stale": True, "error": stale_msg}

        if action == "say":
            txt = str(cmd.get("text") or "")
            if self.on_say:
                self.on_say(txt)
            return {"ok": True, "action": "say", "text": txt}

        if action == "done":
            summary = str(cmd.get("summary") or "")
            if self.on_done:
                self.on_done(summary)
            return {"ok": True, "action": "done", "summary": summary}

        if action == "wait":
            ms = max(0, min(30000, int(cmd.get("ms") or 0)))
            deadline = time.monotonic() + (ms / 1000.0)
            while time.monotonic() < deadline:
                if self._is_cancelled(job.generation) or self.controller.stopped_locked or self.controller.paused:
                    return {"ok": False, "action": "wait", "cancelled": True, "reason": "interrupted"}
                time.sleep(min(0.025, max(0.0, deadline - time.monotonic())))
            return {"ok": True, "action": "wait", "ms": ms}

        if action == "clear_highlights":
            if self.on_clear:
                self.on_clear()
            elif self.controller.on_clear_annotations:
                self.controller.on_clear_annotations()
            if hasattr(self.controller, "clear_dry_run_plan"):
                self.controller.clear_dry_run_plan()
            return {"ok": True, "action": "clear_highlights"}

        if action in _OVERLAY_VERBS:
            return self._emit_overlay_cmd(cmd)

        if not self.controller.is_active():
            return {"ok": False, "action": action, "error": "Skydive mode is OFF."}

        eff_mode, need_conf = self.controller.resolve_execution_mode(
            intent=str(cmd.get("intent") or ""),
            risk=str(cmd.get("risk") or "normal"),
            confirm_required=bool(cmd.get("confirm_required", False)),
        )

        # In guide or dry_run, convert pointer/input commands to overlay guidance/preview (zero OS input).
        if eff_mode in ("guide", "dry_run"):
            default_col = getattr(self.controller, "guide_color", "cyan")
            color = "amber" if eff_mode == "dry_run" else str(cmd.get("color") or default_col or "cyan")
            prefix = "DRY-RUN: " if eff_mode == "dry_run" else ""
            detail = cmd.get("label") or cmd.get("target") or cmd.get("target_text") or cmd.get("keys") or cmd.get("text") or action.upper()
            lbl = f"{prefix}{detail}".strip()
            step_num = cmd.get("step")
            if eff_mode == "dry_run" and hasattr(self.controller, "append_dry_run_step"):
                auto_idx = self.controller.append_dry_run_step(f"{action.upper()} {detail}".strip())
                if step_num is None:
                    step_num = auto_idx
            if action == "drag" and cmd.get("end_x") is not None and cmd.get("end_y") is not None:
                cs = str(cmd.get("coord_space") or "normalized")
                lx, ly, _, _ = self._resolve_geometry(cmd)
                ex, ey, _, _ = normalized_to_logical(float(cmd["end_x"]), float(cmd["end_y"]), monitor=cmd.get("_monitor"), coord_space=cs)
                if hasattr(self.controller, "emit_ai_cursor"):
                    self.controller.emit_ai_cursor(ex, ey, label=lbl, color=color)
                self._send_overlay({"kind": "arrow", "x": lx, "y": ly, "x2": ex, "y2": ey, "w": 0, "h": 0, "label": lbl, "color": color, "step": step_num})
            else:
                lx, ly, lw, lh = self._resolve_geometry(cmd)
                cx = lx + (lw // 2 if lw > 0 else 0)
                cy = ly + (lh // 2 if lh > 0 else 0)
                if hasattr(self.controller, "emit_ai_cursor"):
                    self.controller.emit_ai_cursor(cx, cy, label=lbl, color=color)
                kind = "note" if action in ("type", "press", "open", "focus_app", "scroll") else ("ring" if (lw <= 0 or lh <= 0) else "box")
                self._send_overlay({"kind": kind, "x": lx, "y": ly, "w": lw, "h": lh, "label": lbl, "color": color, "step": step_num})
            return {"ok": True, "action": action, "mode": eff_mode, "step": step_num, "simulated": eff_mode == "dry_run", "guided_only": eff_mode == "guide"}

        allowed, reason = self.controller.can_act(intent=str(cmd.get("intent") or "act"))
        if not allowed:
            return {"ok": False, "action": action, "error": reason}

        el, pt, target_origin = self._resolve_input_target(cmd)
        verdict = assess_action(
            action,
            cmd,
            element=el,
            target_text=str(cmd.get("target_text") or ""),
            label=str(cmd.get("label") or cmd.get("target") or ""),
        )
        if verdict.decision == "deny":
            return {"ok": False, "action": action, "target_origin": target_origin, "safety_decision": "deny", "error": verdict.reason}

        speed_prof = self.controller.speed_profile() if hasattr(self.controller, "speed_profile") else {"cursor_fly_ms": 220, "pre_action_delay_s": 0.10, "drag_duration_s": 0.40}
        last_meta: dict[str, Any] = {
            "element_role": getattr(el, "role", "") if el is not None else "",
            "element_name": getattr(el, "name", "") if el is not None else "",
        }

        def _perform() -> str:
            if self._is_cancelled(job.generation) or self.controller.stopped_locked or self.controller.paused:
                return outcome.failed("skydive_executor", "Cancelled or paused before input.")
            if hasattr(self.controller, "emit_ai_cursor"):
                if pt is not None:
                    self.controller.emit_ai_cursor(
                        int(pt.x),
                        int(pt.y),
                        label=str(cmd.get("label") or cmd.get("target_text") or action),
                        color="green",
                        duration_ms=int(speed_prof["cursor_fly_ms"]),
                    )
                elif action in ("move", "click", "double_click", "right_click", "drag", "scroll"):
                    cur_p = get_cursor_pos()
                    if cur_p is not None:
                        self.controller.emit_ai_cursor(
                            int(cur_p[0]),
                            int(cur_p[1]),
                            label=str(cmd.get("label") or action),
                            color="green",
                            duration_ms=int(speed_prof["cursor_fly_ms"]),
                        )
            delay_s = float(speed_prof.get("pre_action_delay_s", 0.0) or 0.0)
            if pt is not None and delay_s > 0.01:
                deadline = time.monotonic() + min(1.0, delay_s)
                while time.monotonic() < deadline:
                    if self._is_cancelled(job.generation) or self.controller.stopped_locked or self.controller.paused:
                        return outcome.failed("skydive_executor", "Cancelled during pre-action flight.")
                    time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
            self.controller.begin_ai_action(settle_s=0.6)
            if hasattr(self.controller, "set_telemetry"):
                self.controller.set_telemetry(mouse_activity=action)
            end_pos: tuple[int, int] | None = None
            use_speed = bool(getattr(self.driver, "supports_speed", False))
            move_dur = round(max(0.035, float(speed_prof.get("cursor_fly_ms", 220)) / 1000.0 * 0.5), 3)
            drag_dur = max(0.10, float(speed_prof.get("drag_duration_s", 0.40)))
            try:
                target = el if el is not None else pt
                if action == "move":
                    r = self.driver.move(target, duration=move_dur) if use_speed else self.driver.move(target)
                    end_pos = (pt.x, pt.y) if pt else None
                elif action == "click":
                    r = (
                        self.driver.click(target, button=str(cmd.get("button") or "left"), clicks=1, move_duration=move_dur)
                        if use_speed
                        else self.driver.click(target, button=str(cmd.get("button") or "left"), clicks=1)
                    )
                    end_pos = (pt.x, pt.y) if pt else None
                elif action == "double_click":
                    r = self.driver.double_click(target, move_duration=move_dur) if use_speed else self.driver.double_click(target)
                    end_pos = (pt.x, pt.y) if pt else None
                elif action == "right_click":
                    r = self.driver.right_click(target, move_duration=move_dur) if use_speed else self.driver.right_click(target)
                    end_pos = (pt.x, pt.y) if pt else None
                elif action == "drag":
                    ex, ey, _, _ = normalized_to_logical(
                        float(cmd["end_x"]),
                        float(cmd["end_y"]),
                        monitor=cmd.get("_monitor"),
                        coord_space=str(cmd.get("coord_space") or "normalized"),
                    )
                    if hasattr(self.controller, "emit_ai_cursor"):
                        self.controller.emit_ai_cursor(
                            int(ex),
                            int(ey),
                            label=str(cmd.get("label") or "drag"),
                            color="green",
                            duration_ms=max(120, int(drag_dur * 1000)),
                        )
                    end_pt = screenact.Point(ex, ey, origin="vision", label="drag-end")
                    r = (
                        self.driver.drag(target, end_pt, duration=drag_dur, move_duration=move_dur)
                        if use_speed
                        else self.driver.drag(target, end_pt)
                    )
                    end_pos = (ex, ey)
                elif action == "scroll":
                    r = (
                        self.driver.scroll(str(cmd.get("direction") or "down"), int(cmd.get("amount") or 3), target=target, move_duration=move_dur)
                        if use_speed
                        else self.driver.scroll(str(cmd.get("direction") or "down"), int(cmd.get("amount") or 3), target=target)
                    )
                    end_pos = (pt.x, pt.y) if pt else None
                elif action == "type":
                    r = self.driver.type_text(str(cmd.get("text") or ""), target=target, clear_first=bool(cmd.get("clear_first", False)))
                    end_pos = (pt.x, pt.y) if pt else None
                elif action == "press":
                    r = self.driver.press(str(cmd.get("keys") or ""))
                elif action == "focus_app":
                    r = self.driver.focus_app(str(cmd.get("app_name") or ""))
                elif action == "open":
                    r = self.driver.open_target(str(cmd.get("target") or ""))
                else:
                    return outcome.failed("skydive_executor", f"Unsupported action {action}")
            finally:
                use_cur = get_cursor_pos() if getattr(screenact, "PRESERVE_PERSONAL_CURSOR", False) else (end_pos if end_pos is not None else get_cursor_pos())
                self.controller.end_ai_action(cursor_pos=use_cur)
                if hasattr(self.controller, "set_telemetry"):
                    self.controller.set_telemetry(mouse_activity="idle")

            last_meta["screenact_verified"] = getattr(r, "verified", None)
            last_meta["verify_detail"] = getattr(r, "verify_detail", "") or ""
            last_meta["actual_point"] = getattr(r, "actual_point", None)

            try:
                from core import action_logger
                log_pt = getattr(r, "actual_point", None) or end_pos or (
                    (int(pt.x), int(pt.y)) if pt is not None else None
                )
                action_logger.log_action(
                    action,
                    x=log_pt[0] if log_pt else None,
                    y=log_pt[1] if log_pt else None,
                    rect=getattr(el, "rect", None) if el is not None else None,
                    origin=target_origin or getattr(r, "origin", ""),
                    target=step_desc,
                    ok=bool(getattr(r, "ok", False)),
                    verified=getattr(r, "verified", None),
                    attempts=int(getattr(r, "attempts", 1) or 1),
                    detail=getattr(r, "verify_detail", "") or getattr(r, "detail", ""),
                    error=getattr(r, "error", ""),
                    capture_screenshot=(action in ("move", "click", "double_click", "right_click", "drag")),
                )
            except Exception:
                pass

            if not getattr(r, "ok", False):
                return outcome.failed("skydive_executor", getattr(r, "error", "") or f"{action} failed")
            return outcome.done("skydive_executor", act=action, detail=getattr(r, "detail", ""))

        if verdict.decision == "confirm" or need_conf:
            desc = verdict.reason or f"Allow {action} on {cmd.get('label') or cmd.get('target') or 'target'}?"
            fn_to_confirm = _perform
            if eff_mode == "background":
                def _bg_then_maybe_drive() -> str:
                    bg_res = self.background_driver.execute(action, cmd, element=el)
                    if bg_res.ok:
                        return outcome.done("skydive_background", act=action, pattern=bg_res.pattern, detail=bg_res.detail)
                    return outcome.failed("skydive_background", bg_res.error or "Background UIA action failed.")
                fn_to_confirm = _bg_then_maybe_drive
            pending_msg = self.confirm_handler(f"skydive_{action}", f"SKYDIVE · CONFIRM {action.upper()}", desc, fn_to_confirm)
            return {"ok": True, "action": action, "target_origin": target_origin, "mode": eff_mode, "confirmation_pending": True, "message": pending_msg}

        if eff_mode == "background":
            bg_res = self.background_driver.execute(action, cmd, element=el)
            if bg_res.ok:
                if pt is not None and hasattr(self.controller, "emit_ai_cursor"):
                    self.controller.emit_ai_cursor(
                        int(pt.x),
                        int(pt.y),
                        label=f"BG · {bg_res.pattern or action}",
                        color="cyan",
                        duration_ms=int(speed_prof["cursor_fly_ms"]),
                    )
                return {
                    "ok": True,
                    "action": action,
                    "mode": "background",
                    "target_origin": target_origin,
                    "pattern": bg_res.pattern,
                    "detail": outcome.done("skydive_background", act=action, pattern=bg_res.pattern, detail=bg_res.detail),
                }
            if bg_res.needs_drive:
                drive_desc = (
                    f"'{action}' lacks Windows UIA background support ({bg_res.error}). "
                    "Switch to Drive (real mouse/keyboard) for this step?"
                )
                pending_drive = self.confirm_handler(
                    "skydive_drive_fallback",
                    "SKYDIVE · SWITCH TO DRIVE?",
                    drive_desc,
                    _perform,
                )
                return {
                    "ok": True,
                    "action": action,
                    "mode": "background",
                    "target_origin": target_origin,
                    "needs_drive": True,
                    "confirmation_pending": True,
                    "message": pending_drive,
                }
            return {
                "ok": False,
                "action": action,
                "mode": "background",
                "target_origin": target_origin,
                "error": bg_res.error or "Background UIA action failed.",
            }

        res_str = _perform()
        ok = "status=done" in res_str
        return {
            "ok": ok,
            "action": action,
            "mode": eff_mode,
            "target_origin": target_origin,
            "detail": res_str,
            "screenact_verified": last_meta.get("screenact_verified"),
            "verify_detail": last_meta.get("verify_detail", ""),
            "actual_point": last_meta.get("actual_point"),
            "element_role": last_meta.get("element_role", ""),
            "element_name": last_meta.get("element_name", ""),
        }

    def _resolve_geometry(self, cmd: dict) -> tuple[int, int, int, int]:
        mon = cmd.get("_monitor")
        if cmd.get("x") is not None and cmd.get("y") is not None:
            return normalized_to_logical(
                float(cmd["x"]),
                float(cmd["y"]),
                float(cmd.get("w") or 0),
                float(cmd.get("h") or 0),
                monitor=mon,
                coord_space=str(cmd.get("coord_space") or "normalized"),
            )
        if isinstance(mon, dict) and mon.get("width") and mon.get("height"):
            l, t, w = int(mon.get("left", 0)), int(mon.get("top", 0)), int(mon["width"])
        else:
            l, t, w, _h = primary_logical_rect()
        return l + w // 2 - 140, t + 90, 280, 44

    @staticmethod
    def _match_element(view: Any, eid: int | None, target_text: str) -> Any:
        if view is None:
            return None
        el = None
        if eid is not None:
            cand = view.by_id(int(eid))
            if cand is not None:
                if target_text:
                    want = fold(target_text)
                    have = fold(f"{getattr(cand, 'name', '')} {getattr(cand, 'value', '')}")
                    cname = fold(getattr(cand, "name", "") or "")
                    if want in have or (cname and cname in want):
                        el = cand
                else:
                    el = cand
        if el is None and target_text:
            matches = view.find(text=target_text, limit=1)
            if matches:
                el = matches[0]
        return el

    def _resolve_input_target(self, cmd: dict) -> tuple[Any, Any, str]:
        """Re-check target right before acting using UIA -> OCR -> coordinates fallback."""
        action = str(cmd.get("action") or "").strip().lower()
        eid = cmd.get("eid")
        has_coords = cmd.get("x") is not None and cmd.get("y") is not None
        # Only fall back to `label` for element lookup when neither `eid` nor explicit coords exist,
        # so descriptive labels ("play first video") never override explicit vision coordinates.
        raw_target_text = str(cmd.get("target_text") or "").strip()
        if not raw_target_text and eid is None and not has_coords and action in ("move", "click", "double_click", "right_click", "type"):
            raw_target_text = str(cmd.get("label") or "").strip()
        target_text = raw_target_text

        # 1) Reuse fresh planner view (<0.6s) or do fast UI Automation check (no OCR yet)
        if eid is not None or target_text:
            cached_view = cmd.get("_frame_view")
            cached_ts = float(cmd.get("_frame_ts") or 0.0)
            if cached_view is not None and cached_ts > 0 and (time.monotonic() - cached_ts) < 0.6:
                el = self._match_element(cached_view, eid, target_text)
                if el is not None:
                    cx, cy = el.center
                    origin = "ocr" if getattr(el, "role", "") == "text" and getattr(cached_view, "source", "") == "ocr" else "uia"
                    return el, screenact.Point(cx, cy, origin=origin, label=el.name or target_text), origin

            uia_view = screenview.look(budget_s=1.0, allow_ocr=False)
            el = self._match_element(uia_view, eid, target_text)
            if el is not None:
                cx, cy = el.center
                origin = "ocr" if getattr(el, "role", "") == "text" and getattr(uia_view, "source", "") == "ocr" else "uia"
                return el, screenact.Point(cx, cy, origin=origin, label=el.name or target_text), origin

        # 2) UIA+OCR fusion fallback when UIA could not locate the control
        if eid is not None or target_text:
            try:
                ocr_view = screenview.look(budget_s=1.2, allow_ocr=True, fuse_ocr=True)
            except TypeError:
                ocr_view = screenview.look(budget_s=1.2, allow_ocr=True)
            el = self._match_element(ocr_view, eid, target_text)
            if el is not None:
                cx, cy = el.center
                return el, screenact.Point(cx, cy, origin="ocr", label=el.name or target_text), "ocr"

        # 3) Normalized / logical coordinates fallback
        if has_coords:
            lx, ly, lw, lh = normalized_to_logical(
                float(cmd["x"]),
                float(cmd["y"]),
                float(cmd.get("w") or 0),
                float(cmd.get("h") or 0),
                monitor=cmd.get("_monitor"),
                coord_space=str(cmd.get("coord_space") or "normalized"),
            )
            cx = lx + (lw // 2 if lw > 0 else 0)
            cy = ly + (lh // 2 if lh > 0 else 0)
            return None, screenact.Point(cx, cy, origin="vision", label=str(cmd.get("label") or "")), "coords"
        return None, None, "none"

    def _send_overlay(self, payload: dict) -> None:
        if self.on_annotate:
            self.on_annotate(payload)
        else:
            self.controller.emit_annotation(payload)

    def _emit_overlay_cmd(self, cmd: dict) -> dict[str, Any]:
        action = cmd["action"]
        cs = str(cmd.get("coord_space") or "normalized")
        is_dry = getattr(self.controller, "effective_mode", "") == "dry_run" or getattr(self.controller, "mode", "") == "dry_run"
        default_col = "amber" if is_dry else getattr(self.controller, "guide_color", "cyan")
        color = str(cmd.get("color") or default_col or "cyan")
        raw_lbl = str(cmd.get("label") or cmd.get("text") or "").strip()
        lbl = f"DRY-RUN: {raw_lbl}" if (is_dry and not raw_lbl.startswith("DRY-RUN:")) else raw_lbl
        step_num = cmd.get("step")
        if is_dry and hasattr(self.controller, "append_dry_run_step"):
            auto_idx = self.controller.append_dry_run_step(f"{action.upper()} {raw_lbl}".strip())
            if step_num is None:
                step_num = auto_idx
        if action == "arrow":
            x1, y1, _, _ = normalized_to_logical(float(cmd["x1"]), float(cmd["y1"]), monitor=cmd.get("_monitor"), coord_space=cs)
            x2, y2, _, _ = normalized_to_logical(float(cmd["x2"]), float(cmd["y2"]), monitor=cmd.get("_monitor"), coord_space=cs)
            payload = {"kind": "arrow", "x": x1, "y": y1, "x2": x2, "y2": y2, "w": 0, "h": 0, "label": lbl, "color": color, "step": step_num, "aid": cmd.get("aid")}
        elif action == "circle":
            r = float(cmd.get("r") or 28.0)
            lx, ly, lw, lh = normalized_to_logical(float(cmd.get("x", 500)), float(cmd.get("y", 500)), r * 2, r * 2, monitor=cmd.get("_monitor"), coord_space=cs)
            payload = {"kind": "ring", "x": lx, "y": ly, "w": lw, "h": lh, "label": lbl, "color": color, "step": step_num, "aid": cmd.get("aid")}
        else:
            lx, ly, lw, lh = self._resolve_geometry(cmd)
            kind = "ring" if action == "point" else ("note" if action == "note" else "box")
            payload = {"kind": kind, "x": lx, "y": ly, "w": lw, "h": lh, "label": lbl, "color": color, "step": step_num, "aid": cmd.get("aid")}
        self._send_overlay(payload)
        return {"ok": True, "action": action, "simulated": is_dry, "payload": payload}
