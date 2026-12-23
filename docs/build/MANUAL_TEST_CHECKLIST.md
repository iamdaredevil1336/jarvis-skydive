# Mark LVIII — Manual Test Checklist (Windows / macOS / Linux)

Run automated offline checks first before any live desktop check:

```powershell
python3.14 tests\test_skydive.py
python3.14 -m providers._tests
```

---

## 1. Windows Verification (Primary Target)

### Startup & Privacy Indicators
1. Launch `python3.14 main.py`.
2. **Verify Startup-OFF:** Skydive starts `OFF` even if previously left active before exit (`SKYDIVE: OFF` on header chip; top-center bar hidden).
3. Press **`Ctrl+Shift+Space`**:
   - Top-center Skydive floating bar opens (does **not** trigger Push-to-Talk).
   - Mode badge, screen-sharing indicator (`○ SCREEN PRIVATE` vs `● LIVE → ...`), `AUTO / GUIDE / BG / DRIVE / DRY`, `VOICE / TEXT`, `SPD`, `COL`, `CLEAR`, `MIC`, `PAUSE`, `STOP`, current step, and live transcript snippet appear cleanly.

### Guide Mode & Multi-Monitor / DPI Scaling
1. Switch to **Guide** (`Cyan`).
2. Ask *"How do I open Display settings?"*:
   - Overlay highlights targets across primary and any negative-coordinate / DPI-scaled secondary monitor without misaligning or moving your hardware mouse.
   - Each annotation displays a clickable **`×`** dismiss button; clicking `×` closes only that mark while the rest of the desktop remains click-through.
   - Click `COL` to cycle colors (`CYAN → AMBER → GREEN → ...`), and click `CLEAR` (or say *"clear"*) to remove all marks.
   - Verify via screen recording / screenshot that JARVIS's overlay & floating bar do **not** appear in captured frames (`WDA_EXCLUDEFROMCAPTURE` + `own_window_rects`).

### Dry-Run Mode
1. Switch to **Dry-run** (`Amber`).
2. Give a multi-step command (e.g. *"Open Notepad and type hello"*):
   - Amber `DRY-RUN:` highlights/notes render with step numbers `#1, #2...` and hover tooltip on the bar.
   - Confirm Notepad does **not** open and zero mouse/keyboard events occur.

### Background UIA Mode & Drive Fallback
1. Open a standard Windows app (e.g. Windows Settings or File Explorer) and switch to **BG** (`Background`).
2. Ask JARVIS to toggle or click a standard UIA button/tab:
   - Your physical mouse pointer **must not move**.
3. Target an unsupported/custom canvas control:
   - Confirm JARVIS **asks for confirmation** (`SKYDIVE · SWITCH TO DRIVE?`) instead of switching to Drive silently.

### Drive Mode, Safety Gate, Panic & Takeover
1. Switch to **Drive** (`Green`) and test **`SPD`** (`Deliberate` / `Balanced` / `Fast`):
   - Separate animated `AI` cursor flies to each target before acting.
2. Focus a password box (e.g. Windows sign-in / browser password field):
   - Confirm Skydive **refuses** to read or type into it even if asked.
3. Ask to click **Send**, **Delete**, or press `Alt+F4`:
   - Confirm HUD `ConfirmBanner` appears with countdown and auto-cancels if ignored.
4. During Drive execution, move your real mouse or press a key:
   - Confirm Drive **pauses immediately** (AI's own `SendInput` tagged `0x4D4C5638` must not self-pause).
5. Press **`Esc` twice within 1 second** (or click **`STOP`**):
   - Planner stream stops, executor queue drains, modifiers release, and tool `set_mode` calls are rejected until *you* re-enable via UI/hotkey.

### Voice/Text (`Ctrl+D`), Early Execution & Custom Instructions
1. Press **`Ctrl+D`**:
   - Mic mutes, channel flips to **`TEXT`**, quick input field opens, and replies appear in logs without speaker audio while the same Live session stays connected. Press **`Ctrl+D`** again to return to **`VOICE`**.
2. Open ⚙ **CUSTOMISE ASSISTANT**, save Skydive custom instructions (e.g. *"Prefer keyboard shortcuts"*), and verify planner/Live prompts honor them on subsequent turns and after app restart.
3. Check the log for sanitized timing lines (`capture_ms`, `model_ms`, `action_ms`, `app_response_ms`) — verify typed secrets never appear in timing logs.

---

## 2. macOS & Linux Cross-Platform Startup Checks

1. Verify clean startup without crashes:
   ```bash
   python3 main.py
   ```
   Confirm `SkydiveWatcher` falls back cleanly (`window`-scoped hotkey when global Win32 hooks are unavailable) and `ScreenStreamer` / `SkydiveAnnotationOverlay` start without `ctypes.windll` errors.
2. Verify **Guide** and **Dry-run** annotations render on screen and **Background** mode honestly reports that Windows UIA background control is Windows-only (`needs_drive=True` fallback prompt) instead of faking success.
3. Run `python3 tests/test_skydive.py` cleanly on macOS/Linux (temporary DB isolation, fake drivers).
