# Mark LVIII Live Progress

- **Current task ID & status:** `P5+` (`COMPLETE`, mouse efficiency & web surfing upgrade) — All phases (`P1`–`P5`) + Skydive mouse/web/surfing enhancements complete and verified offline.
- **Done so far:**
  - Phase 1–5 complete (`40ef62f`..`d72ab65`).
  - `05a0740` & `8f19f67` — Eliminated idle mouse hook lag, debounced Live sync/config reads, unblocked Live tool loop, and bound runtime `SkydiveExecutor`/`BackgroundUiaDriver`/`SkydiveTaskRunner`/`match_instant`.
  - `e68d000` — Fixed Win32 click hold (`DOWN`+25ms+`UP`), always-on `computer_control` clicking, startup news disabled, and Chrome preferred browser.
  - Keyboard, Unicode Typing & Auto-Focus Fix (`committing`) — Routed `computer_control` `_type`, `_smart_type`, `_press`, `_hotkey`, `_clear_field`, and `_clipboard_paste` through tagged `core.screenact` (`KEYEVENTF_UNICODE` + `SKYDIVE_INPUT_TAG` + Skydive takeover guard); added auto-focus to target `app_name`/`title`/`target_text` or topmost non-self window when JARVIS HUD holds focus; fixed `screenact._paste` & extended `_WIN_VK` punctuation keys; kept `Auto` mode untargeted instant typing on Drive instead of blocking in `BackgroundUiaDriver`.
- **Files being edited now:** `none`
- **Next exact step:** User interactive verification on live Windows desktop using `docs/build/MANUAL_TEST_CHECKLIST.md`.
- **Last test command & result:** `python3.14 tests\test_skydive.py` -> `36/36 OK`, `py_compile` (`109` files OK).
- **Open problems & questions for user:** Pending user decision on the 14 historical test episodes in `memory/jarvis_memory.db`.
