# Mark LVIII Build Plan

Every task from Section 6, split so each subtask touches at most ~3 files / ~200 lines. Complete one subtask at a time, update `docs/build/PROGRESS.md`, run tests, and commit `[ID] short description`. Stop at the end of each phase (`P1`..`P5`), report, and wait for approval.

---

## Phase 1 (`P1`): Fixes and Safety

- [x] **P1.1 — DB isolation & episode audit**
  - Verify `tests/test_skydive.py` isolates `DB_PATH`, `MEMORY_PATH`, and `CONFIG_FILE` to temp dirs across all tests.
  - Report the 14 existing test episodes found in real `memory/jarvis_memory.db` to user and remove only if approved.
- [x] **P1.2 — Fix `primary_logical_rect()` and multi-monitor/DPI geometry**
  - Fix `core/skydive.py:primary_logical_rect()` (stop calling broken `monitor_rect(1)`; use `screenview.monitors()` + `screenview.virtual_rect()` + DPI scaling cleanly, with Win32 `EnumDisplayMonitors` fallback).
  - Add per-monitor + virtual-desktop coordinate tests.
- [x] **P1.3 — Overlay multi-monitor & HiDPI scaling**
  - Update `gui/skydive_overlay.py` (`SkydiveAnnotationOverlay`) to handle negative secondary-monitor origins and per-screen `devicePixelRatio` / `QT_SCALE_FACTOR` accurately across multiple displays.
- [x] **P1.4 — Emergency stop lockout & startup-OFF rules**
  - Ensure `SkydiveController` always boots in `off` (startup-OFF rule; never auto-restore active Skydive across restarts).
  - After `emergency_stop` (`2×Esc` or `Stop`), lock `stopped_locked=True` so no tool call (including `set_mode` or `resume` from non-UI callers) can clear it — only explicit direct user action (`resume_by_user()` / UI button / user hotkey).
- [x] **P1.5 — Stop focusing app before mode/pause checks + Push-to-talk conflict fix**
  - Move mode/pause/lockout verification in `actions/skydive_control.py` *before* `screenact.focus_app(...)` (currently `_resolve_target` focuses before checking mode/pause!).
  - Fix `core/hotkey.py` `PushToTalk` (`Ctrl+Space`) so holding `Ctrl+Shift+Space` (Skydive toggle) does **not** trigger Push-to-Talk.
- [x] **P1.6 — Code-level risk check & confirmation gate**
  - Create `core/skydive_safety.py`: deterministic risk classifier run on every command (blocks `protected`/password fields, flags send/delete/pay/credentials/close-window/quit-app/destructive shell as `confirm_required` regardless of model claims, treats on-screen text strictly as untrusted data).
  - Enhance `gui/window.py` / `core/confirm.py` confirmation banner with visible countdown, exact action preview, Cancel & Confirm, and default-deny on timeout (model cannot confirm).
- [x] **P1.7 — Tagged Win32 takeover & double-Esc hooks**
  - Add Win32 `WH_KEYBOARD_LL` + `WH_MOUSE_LL` listener (plus `OUR_TAG` `dwExtraInfo` tagging on injected `SendInput` events, inspired by FreeFall MIT) in `core/skydive_hooks.py` / `core/hotkey.py` with clean non-Windows fallback.
  - Ensure Drive pauses immediately on user mouse or keyboard input (even mid-action) without AI's own injected events triggering takeover or double-Esc.
- [x] **P1.8 — Live screen-sharing indicator + P1 verification**
  - Add visible UI indicator on floating bar & main HUD showing live screen capture transmission status and active destination/recipient (`Gemini Live` / configured planner).
  - Run full offscreen test suite (fake input/hooks, zero real mouse/keyboard actuation) and report P1 results.

---

## Phase 2 (`P2`): Engine

- [x] **P2.1 — Extended `LineParser` command grammar**
  - Extend `core/skydive.py:LineParser` (or dedicated `core/skydive_parser.py`) to strictly parse all commands: `move`, `click`, `double`, `right`, `drag`, `scroll`, `type`, `press`, `wait`, `open`, `focus`, `point`, `circle`, `arrow`, `highlight`, `note`, `clear`, `say`, `done`. Reject malformed lines cleanly; never guess.
- [x] **P2.2 — Single cancellable executor queue**
  - Build `core/skydive_executor.py`: single async/threaded cancellable queue running parsed commands through the safety gate (`P1.6`), cancelling planner + queue + typing and releasing held keys/buttons on `2×Esc` / `Stop` / user takeover.
- [x] **P2.3 — Instant command matcher**
  - Build `core/skydive_instant.py`: deterministic fast-path matcher (`scroll down/up`, `next/prev tab`, `open <app>`, `type <text>`, etc.) skipping the planner LLM while always going through the safety gate and executor queue.
- [x] **P2.4 — Configurable streaming fast vision planner**
  - Check current Gemini vision/Flash model docs (`core/gemini.py` + config setting in `memory/config_manager.py`).
  - Build `core/skydive_planner.py`: change-gated, timestamped frame buffer (`own_window_rects` excluded), streams one command per line to `LineParser`, drops commands planned from stale frames, and feeds each complete line straight into the executor queue.
- [x] **P2.5 — Step verification & replanning loop**
  - Verify each step on a fresh frame + UIA/OCR re-check just before acting (`UIA -> OCR -> coords` targeting fallback); handle mid-task corrections (`"no, the other one"`), stop and ask user after 2 failed tries, never report unverified success.

---

## Phase 3 (`P3`): Experience

- [x] **P3.1 — Top-center floating panel upgrade**
  - Update `gui/skydive_overlay.py` panel: compact top-center layout showing active mode, current step, live transcript snippet, Stop button, mic mute toggle, and screen-sending indicator.
- [x] **P3.2 — Seamless Voice/Text switching (`Ctrl+D`) & early/interruptible execution**
  - Bind `Ctrl+D` to switch voice/text cleanly within the same session (`gui/window.py`, `ui.py`, `main.py`), output replies spoken or on screen, support mid-task verbal correction/interruption and reversible early execution while user finishes speaking.
- [x] **P3.3 — Separate AI cursor & action speed setting**
  - Add animated AI cursor widget flying to each target on `SkydiveAnnotationOverlay` (`gui/skydive_overlay.py`) and speed setting (`Deliberate`, `Balanced` default, `Fast`) persisted in `memory/config_manager.py`.

---

## Phase 4 (`P4`): Modes

- [x] **P4.1 — Guide annotations upgrade**
  - Marks and notes only (`never input`): add per-mark close (`×`) button on `SkydiveAnnotationOverlay`, `"clear"` command removing all, and selectable annotation colors.
- [ ] **P4.2 — Dry-run mode**
  - Show planned steps (`point`, `highlight`, `note`, step list) cleanly on overlay/panel while guaranteeing zero OS input events sent.
- [ ] **P4.3 — Background UIA mode**
  - Add background Windows UI Automation execution (`InvokePattern`, `ValuePattern`, `SelectionItemPattern` via `pywinauto` without moving user's pointer) in `core/skydive_background.py`; when a target lacks UIA support, prompt user before switching to `Drive`.
- [ ] **P4.4 — Auto routing**
  - Route `"how do I ..."` / explanatory questions automatically to `Guide`, action requests to `Background`/`Drive` per safety & capability rules, with clear mode feedback on panel.

---

## Phase 5 (`P5`): Finish

- [ ] **P5.1 — Session-wide custom instructions**
  - Persist custom Skydive instructions in `memory/config_manager.py`, expose editor in UI settings, and inject cleanly into every session/planner turn.
- [ ] **P5.2 — Structured timing telemetry**
  - Record and surface per-step timing logs (`capture_ms`, `model_ms`, `action_ms`, `app_response_ms`) to panel/logs without leaking sensitive text.
- [ ] **P5.3 — Documentation & manual test checklist**
  - Update `readme.md` and create `docs/build/MANUAL_TEST_CHECKLIST.md` with step-by-step Windows/macOS/Linux checks, then run full offline verification suite.
