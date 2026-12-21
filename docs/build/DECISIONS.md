# Design Decisions (Mark LVIII)

- Work in sibling repo `Mark-LVIII` with `.gitignore` excluding `config/api_keys.json`, `config/certs/`, `config/whatsapp_web/`, `memory/*.json`, and `memory/*.db` — preserves Mark LVII clean baseline and protects secrets/personal data.
- Keep `main.py`, `ui.py`, and `gui/window.py` edits strictly thin (hooks, signals, lifecycle wiring) while modularizing new Skydive subsystems under `core/skydive/` or focused modules so monoliths do not bloat.
- Voice/TTS stays on Gemini Live (`main.py`); desktop task planning uses a configurable fast vision model (checked against Gemini docs) streaming one command per line via extended `LineParser`.
- All screen actuation flows through one cancellable queue (`core/skydive_executor` / `core/skydive.py`) protected by a mandatory code-level safety gate (`confirm.request`, protected-field block, human input takeover, double-Esc / Stop lockout).
- Tests must use isolated temporary SQLite/config directories and fake input/model harnesses; never drive real mouse/keyboard during automated tests or without explicit permission.
- `P1.2/P1.3`: Replace broken `monitor_rect(1)` with `screenview.monitors()`, `virtual_rect()`, `scale_factor()`, and Win32 `EnumDisplayMonitors`; overlay uses virtual desktop mapping so negative secondary-display coordinates and mixed DPI scale accurately.
- `P1.4`: Enforce startup-OFF in `SkydiveController` and a `stopped_locked` latch on `emergency_stop`/`Stop` that only `by_user=True` UI/hotkey handlers can clear.
- `P1.6`: Deterministic `core/skydive_safety.py` gate runs before actuation regardless of model claims, blocks `protected` password reads/typing, wraps screen text in `<<<UNTRUSTED>>>`, and `ConfirmBanner` auto-cancels after 90s.
- `P1.7`: `core/skydive_hooks.py` adapts FreeFall MIT `WH_KEYBOARD_LL`/`WH_MOUSE_LL` + `SKYDIVE_INPUT_TAG` (`dwExtraInfo`) so AI's own `SendInput` never triggers takeover or double-Esc while physical user input pauses Drive immediately.
