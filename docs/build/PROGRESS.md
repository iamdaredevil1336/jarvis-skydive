# Mark LVIII Live Progress

- **Current task ID & status:** `P1.3` (`in_progress`) — Update `gui/skydive_overlay.py` (`SkydiveAnnotationOverlay`) to support multi-monitor virtual desktop geometry (negative secondary-monitor origins) and per-screen DPI scaling.
- **Done so far:**
  - `40ef62f` — `baseline: Mark LVII`
  - `3daf59d` — `AGENTS.md` note
  - `b5ddc16` — `docs/build/` setup
  - `c214320` — `[P1.1] isolate SkydiveActionToolTests DB and config to temp dir`
  - `P1.2` (committing) — fixed `primary_logical_rect()`, added `monitors_logical()` & `virtual_logical_rect()`.
- **Files being edited now:** `gui/skydive_overlay.py`, `tests/test_skydive.py`
- **Next exact step:** Update `SkydiveAnnotationOverlay._sync_geometry`, `_to_widget_rect`, `_dirty_rect`, and `paintEvent` to use `virtual_logical_rect()` and test negative secondary-display coordinates + DPI scaling.
- **Last test command & result:** `python3.14 tests\test_skydive.py` -> `11/11 OK` (`0.998s`).
- **Open problems & questions for user:** Awaiting approval to remove 14 fake episodes (`id 1..14`) from real `memory/jarvis_memory.db`.
