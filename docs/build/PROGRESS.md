# Mark LVIII Live Progress

- **Current task ID & status:** `Chrome Close Fix + Multi-Process App Closing` (`COMPLETE`).
- **Done so far:**
  - Baseline Phase 1–5 + Stages a–f (`40ef62f`..`6eeaf72`) + Drive-Default & Real Chrome Desktop Engine (`c0b953b`) + YouTube/Dual-Cursor/Live/Dictation-Pill (`17962a6`).
  - `Chrome-Close-Fix`: Fixed `core/appidentity.py` (`own_exes()`/`own_pids()`) so launching Chrome never poisons `_OWN_EXES` and blocks closing `chrome.exe`; updated `actions/computer_control.py` (`_close_app`) to close windowed processes first so multi-process Chrome shuts down cleanly without hanging on helper processes; added `ChromeAdapter.close_desktop()` (`core/app_adapters.py`) and wired `browser_control(action='close'|'close_all')` (`actions/browser_control.py`).
- **Files being edited now:** `none`
- **Next exact step:** Ready for user testing via voice or text (`"open chrome"`, `"search youtube..."`, `"close chrome"`).
- **Last test command & result:** `python3.14 tests\test_skydive.py` -> `43/43 OK`; `core\code_checks.py` -> `0`; live Chrome launch+close test -> `browser_control(close)` closed `1` Chrome window (`WINS_AFTER=0, verified=true`) and `computer_control(close_app)` closed `chrome` (`WINS_AFTER=0, verified=true`).
- **Open problems & questions for user:** None blocking — Chrome works live both without CDP (UIA+OCR+Green Cursor) and with `chrome://inspect/#remote-debugging` enabled.
