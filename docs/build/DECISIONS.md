# Design Decisions (Mark LVIII)

- Work in sibling repo `Mark-LVIII` with `.gitignore` excluding `config/api_keys.json`, `config/certs/`, `config/whatsapp_web/`, `memory/*.json`, and `memory/*.db` — preserves Mark LVII clean baseline and protects secrets/personal data.
- Keep `main.py`, `ui.py`, and `gui/window.py` edits strictly thin (hooks, signals, lifecycle wiring) while modularizing new Skydive subsystems under `core/skydive/` or focused modules so monoliths do not bloat.
- Voice/TTS stays on Gemini Live (`main.py`); desktop task planning uses a configurable fast vision model (checked against Gemini docs) streaming one command per line via extended `LineParser`.
- All screen actuation flows through one cancellable queue (`core/skydive_executor` / `core/skydive.py`) protected by a mandatory code-level safety gate (`confirm.request`, protected-field block, human input takeover, double-Esc / Stop lockout).
- Tests must use isolated temporary SQLite/config directories and fake input/model harnesses; never drive real mouse/keyboard during automated tests or without explicit permission.
