# Mark LVIII Live Progress

- **Current task ID & status:** `P1.2` (`in_progress`) — Fix `primary_logical_rect()` in `core/skydive.py` (remove broken `monitor_rect(1)` call) and add `monitors_logical()` / `virtual_logical_rect()` with multi-monitor + DPI support.
- **Done so far:**
  - `40ef62f` — `baseline: Mark LVII`
  - `3daf59d` — `AGENTS.md` note
  - `b5ddc16` — `docs/build/` setup
  - `P1.1` (ready to commit) — `tests/test_skydive.py` DB/config isolation verified (`before=14 after=14`).
- **Files being edited now:** `core/skydive.py`, `tests/test_skydive.py`
- **Next exact step:** Replace `primary_logical_rect()` in `core/skydive.py` using `screenview.monitors()`, `virtual_rect()`, `scale_factor()`, and Win32 `EnumDisplayMonitors`, then test multi-monitor + negative origin cases.
- **Last test command & result:** `python3.14 tests\test_skydive.py` -> `10/10 OK` (`0.831s`), real DB unchanged (`14 -> 14`).
- **Open problems & questions for user:** Awaiting approval to remove 14 fake episodes (`id 1..14`) from real `memory/jarvis_memory.db`.
