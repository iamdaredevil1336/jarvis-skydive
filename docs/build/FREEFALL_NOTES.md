# FreeFall (MIT) Engineering Notes for Mark LVIII

Source studied: `https://github.com/walidboulanouar/freefall` (MIT License).
Reference files inspected: `src/freefall/commands.py`, `src/freefall/instant.py`, `src/freefall/capture/gate.py`, `src/freefall/capture/displays_win.py`, `src/freefall/act/executor.py`, `src/freefall/act/interrupt_win.py`, `src/freefall/act/windows.py`, `src/freefall/safety/acting.py`, `src/freefall/safety/gate.py`, `src/freefall/draw.py`, `src/freefall/brain/prompt.py`.

## Key Architecture & Patterns to Reuse

1. **Tagged Injection + Low-Level Windows Input Hooks (`act/interrupt_win.py`, `act/windows.py`)**
   - Install listen-only `WH_KEYBOARD_LL` (13) and `WH_MOUSE_LL` (14) hooks on a dedicated Win32 message-loop thread (`PeekMessageW` -> `GetMessageW`, stopped via `PostThreadMessageW(..., WM_QUIT, 0, 0)`), always calling `CallNextHookEx`.
   - Tag every injected `SendInput` `KEYBDINPUT` and `MOUSEINPUT` event with a sentinel `OUR_TAG` in `dwExtraInfo`.
   - Hook callbacks check `int(info.dwExtraInfo) == OUR_TAG`: AI's own injected events are ignored for both human-takeover detection AND double-Esc emergency stop, while **any** untagged user mouse move/click/wheel or keypress immediately triggers human takeover in Drive mode (even mid-action) or detects physical double-`Esc`.

2. **Streaming Line-Command Grammar (`commands.py`, `draw.py`)**
   - One command per newline; execute each complete line immediately during model streaming while the rest of the reply streams.
   - Verbs: `move`, `click`, `double`, `right`, `drag`, `scroll`, `type`, `press`, `wait`, `open`, `focus`, `point`, `circle`, `arrow`, `highlight`, `note`, `clear`, `say`, `done`.
   - Support element references (`#N` tied to the current turn's accessibility table) and reject malformed lines or out-of-bounds coordinates strictly instead of guessing.

3. **Pre-Model Instant Matcher (`instant.py`)**
   - Deterministic English grammar runs *before* any vision/planner LLM call for trivial commands (`scroll up|down [N]`, `next|previous tab`, `open <app>`, `type <text>`, common navigation shortcuts).
   - Skips model round-trip latency (~0 ms), **never** skips the safety gate or executor queue.

4. **Single Cancellable Executor Queue (`act/executor.py`)**
   - Expand commands into fine-grained `OSEvent` primitives (`mouse_move`, `mouse_down`, `mouse_up`, `key_down`, `key_up`, `sleep`).
   - Check `killswitch.stopped` between every sub-step and sleep slice; guarantee `release_all()` (`HeldState`) on cancellation, stop, or exception so no key or mouse button ever remains stuck down.

5. **Code-Level Safety Gate (`safety/gate.py`, `safety/acting.py`)**
   - Runs deterministically on every parsed command regardless of model claims:
     - Hard-deny dangerous shell strings (e.g. `curl|wget ... | sh/powershell`).
     - Mandatory confirmation (`confirm`) for send, delete, pay, submit, credentials/passwords, close-window (`Alt+F4`/`Ctrl+W`), quit-app (`Alt+F4`/`Cmd+Q`).
     - Never read or type into `protected` password fields.
     - Single-active-agent process lock (`msvcrt.locking` on Windows) prevents competing input agents.

6. **Windows Multi-Monitor & Change Gate (`capture/displays_win.py`, `capture/gate.py`)**
   - Enable DPI awareness (`_win32.ensure_dpi_aware`) and enumerate all displays via `EnumDisplayMonitors` + `GetMonitorInfoW`, preserving negative `(left, top)` origins for displays positioned left/above primary and matching `mss` rectangles.
   - `ChangeGate`: cheap downsampled grayscale MAD (`threshold`) + `heartbeat_s` + frame capture timestamp (`captured_at`) so stale commands planned against an outdated screen are dropped.

7. **Overlay Annotations (`draw.py`)**
   - Support `point`, `circle`, `arrow`, `highlight` (box), `note` (card/label), `step` badges, `clear`, per-annotation close/erase `@id`, and color selection.
   - Enforce safe drawing rules (never mimic system prompts/icons or ask for secrets on the overlay).
