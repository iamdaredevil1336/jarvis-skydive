<div align="center">

# ⚙️ JARVIS — Mark LVIII (Skydive Edition)

**Real-Time Voice, Vision & Windows Computer-Use Copilot**

[![Python 3.11–3.14](https://img.shields.io/badge/Python-3.11%20|%203.12%20|%203.13%20|%203.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Platforms](https://img.shields.io/badge/OS-Windows%20|%20macOS%20|%20Linux-0078D4?style=flat-square)](#-requirements--platform-support)
[![Engine](https://img.shields.io/badge/AI-Gemini%20Live%20+%20Local%20Stack-00D4FF?style=flat-square)](#-quick-start)
[![License: CC BY-NC 4.0](https://img.shields.io/badge/License-CC%20BY--NC%204.0-lightgrey?style=flat-square)](LICENSE)

*Talk naturally or type — JARVIS sees your screen, operates apps with UI Automation + OCR + mouse/keyboard control, plays 3200+ Elo chess, and lets you take over in a millisecond.*

[Quick Start](#-quick-start) · [Hotkeys & Voice](#-controls--hotkeys) · [Skydive Modes](#-skydive-modes--safety) · [Capabilities](#-core-capabilities) · [Architecture](#-project-architecture) · [Privacy](#-privacy--tests)

</div>

---

## ⚡ Quick Start

### Option A — 1-Click Guided Setup *(Recommended)*

```bash
git clone https://github.com/iamdaredevil1336/jarvis-skydive.git
cd jarvis-skydive
```

- **Windows:** Double-click **`JARVIS_Setup.bat`**
- **macOS / Linux / Terminal:** Run `python jarvis_setup.py` *(or `python jarvis_setup.py --cli` for terminal prompts)*

The wizard gives you:
1. 🔗 A **clickable Google AI Studio link** ([aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey)) to grab a free Gemini key.
2. 🔑 **Primary Gemini API Key + Optional 2nd Backup Key** *(recommended — automatically fails over on `429` quota limits).*
3. 📦 Automatic installation of OS-specific dependencies & Playwright browsers (`setup.py`).

Launch JARVIS:
- **Windows:** Double-click **`JARVIS.bat`** *(auto-selects Python 3.11–3.14 with installed packages, bypassing the Windows Store stub)*
- **CLI / macOS / Linux:**
```bash
py main.py             # Windows (or python3 main.py on macOS / Linux)
```

### Option B — Manual CLI or 100% Local Mode

```bash
python setup.py        # Installs deps for your OS only (skips wrong-OS libs) + Playwright
python main.py         # Prompts safely -> config/api_keys.json (git-ignored)
```

> 🏠 **No Gemini key?** Click **Local Models Only** during setup (or open **⚙ → ENGINE & PROVIDERS** inside JARVIS) to run locally via **Ollama / LM Studio / llama.cpp** + **faster-whisper** STT + **Piper** TTS.

---

## 🎮 Controls & Hotkeys

| Input / Shortcut | Action |
| :--- | :--- |
| **`Ctrl + Shift + Space`** | Toggle the top-center **Skydive** bar *(mode, active target, transcript, mute, pause, stop)* |
| **`Ctrl + D`** | Switch smoothly between **Voice** and **Text** inside the same Live session |
| **`Ctrl + Space`** | **Push-to-Talk** *(system-wide on Windows; window-scoped on macOS/Linux)* |
| **`Esc × 2`** *(within 1s)* or **`STOP`** | **Emergency Stop** — halts planner + executor queue, releases held keys/cursor, requires direct user resume |
| **👏 Double-Clap** | **Clap-to-Wake** *(zero-download NumPy detector; ignores music, speech & single taps)* |
| **Voice Confirmation** | Say **`"Confirm"` / `"Yes"` / `"Send it"`** or **`"Cancel"` / `"No"`** to approve or block risky/message actions hands-free |

---

## 🪂 Skydive Modes & Safety

Always boots **OFF** on launch. Pick how hands-on JARVIS should be per task:

| Mode | Color | What It Does | OS Pointer / Keys |
| :--- | :---: | :--- | :--- |
| **Auto** | ⚡ | Routes `"how do I…"` to **Guide**, previews to **Dry-run**, tasks to **Background / Drive** | Adaptive |
| **Guide** | 🔵 Cyan | Draws click-through boxes, arrows, rings & notes with per-mark `×` close buttons | **Never touches mouse or keyboard** |
| **Dry-run** | 🟡 Amber | Streams numbered action previews onto screen and panel | **Zero OS input sent** |
| **Background** | ⚙️ UIA | Drives controls via Windows UI Automation (`Invoke`, `Value`, `Scroll`); asks before switching to Drive | Pointer stays free |
| **Drive** | 🟢 Green | Animates a dual AI cursor (`UIA → OCR → Coords`), scrolls with diff verification; **pauses instantly** if you move your mouse or press a key | Real OS input *(yields to user)* |

**Built-in Code Guardrails** *(enforced in code, never by prompt trust)*:
- 🔐 **Password & Auth Protection:** Password fields are blocked from screen reads and typed input (`ValuePattern` & `SendInput`).
- 🛡️ **Untrusted Screen Boundary:** Web/DOM/screen text is wrapped as untrusted data (`<<<UNTRUSTED>>>`) so page instructions cannot hijack actions.
- ✅ **Human-Only Risk Gate:** Sends (`WhatsApp`/`Telegram`/`Gmail`), deletes, payments, power commands, and closing apps require **your** voice or UI confirmation.

---

## 🚀 Core Capabilities

| Area | Highlights |
| :--- | :--- |
| **🎙️ Voice & Audio** | **Gemini Live** (with **2-key quota failover** & measured model ladder) · **Adaptive Room-Noise VAD** & **Tail Echo Guard** *(won't answer itself)* · Per-device mic/speaker tester · Optional **OpenWakeWord** (`"Hey Jarvis"`) + **Clap-to-Start** |
| **🖥️ Computer & Browser** | Dedicated adapters for **Chrome, YouTube, WhatsApp, File Explorer, VS Code, Notepad** · Normal Chrome works untouched until you say *"turn on remote debugging"* (`chrome://inspect/#remote-debugging`) · Precision tab close & window focus · **Command** vs **Continuous Dictation** modes |
| **♟️ Chess Copilot** | **3200+ Elo** assistance via Stockfish NNUE (`stockfish.online` / local engine) + Transposition-Table Alpha-Beta + custom piece-art move-delta tracker that reads board changes reliably |
| **🤖 Background Agents & Routines** | Multi-minute **checkpointed tasks** (`agents/*.md`) · **Deep Research** that checks exact quotes against saved pages in code · Unified **Routines & Quiet Hours** *(briefings, check-ins, schedules by voice)* |
| **🛰️ HUD & Providers** | Software-rendered **3D Reactor Core** (~5.4 ms/frame, no GPU needed) or **Holographic Face** with live lip-sync · **Phone QR Dashboard** · Live hue theming · Pluggable **STT / LLM / TTS** (`Ollama`, `OpenAI`, `Groq`, `DeepSeek`, `OpenRouter`, `ElevenLabs`, ~50-language offline `Piper`) |
| **🎬 Utilities** | Inline HUD video playback, multi-mode web search (Gemini Grounded + DuckDuckGo), clipboard quick actions, undo stack for file/setting changes, per-click screenshot audit logs |

---

## 📋 Requirements & Platform Support

| Requirement | Details |
| :--- | :--- |
| **OS** | **Windows 10/11** *(full Skydive UIA, global hooks, dual-cursor overlay)* · **macOS** · **Linux (X11)** |
| **macOS Permissions** | Enable **Accessibility** and **Screen Recording** under *System Settings → Privacy & Security* for clicks/vision |
| **Linux Note** | Full desktop control works on **X11**. On **Wayland**, OS sandboxing blocks synthetic input & screen capture *(voice, web, files & launching apps still work)* |
| **Python & Hardware** | **Python 3.11 – 3.14** · Microphone & speakers · **No GPU required** *(HUD avatar, video & local Whisper/Piper run on CPU)* |
| **API Key** | Free **Google Gemini API key** *(optional Backup Key #2 supported)*, or **zero keys** using local models |

---

## 🗂️ Project Architecture

| Path | Role |
| :--- | :--- |
| `JARVIS.bat` · `JARVIS_Setup.bat` · `jarvis_setup.py` · `setup.py` | Double-click Windows launchers, GUI/CLI 2-key setup wizard, OS-aware package installer |
| `main.py` · `ui.py` | Live session coordinator, audio/wake/confirmation pipeline, `JarvisUI` bridge |
| `gui/` | PyQt6 Command HUD, 3D reactor, holographic face, `SkydiveAnnotationOverlay` & dual AI cursor |
| `core/` | Skydive engine (`skydive*.py`), UIA/OCR perception, DPI-safe `screenact`, `chess_engine`, `confirm`, `echo`, `wake_word`, `tasks/`, `routines/` |
| `actions/` | Bundled computer-control tools *(strictly Qt-free)* — `desktop_fast_tools`, `browser_control`, `chess_assistant`, `skydive_control`, `send_message`, `dictation_control`, etc. |
| `plugins/` | Drop-in `.py` skills *(WhatsApp, Telegram, Gmail, Calendar, Home Assistant, Obsidian, 3D Printer, etc.)* |
| `providers/` | Optional on-demand STT/LLM/TTS engines (`Ollama`, `OpenAI`-compatible, `Whisper`, `Piper`, `ElevenLabs`) |
| `agents/` · `dashboard/` · `memory/` | Markdown background agents, Phone QR FastAPI dashboard, SQLite/JSON memory & config manager |
| `tests/` · `docs/build/` | Offline test suites and [Manual Test Checklist](docs/build/MANUAL_TEST_CHECKLIST.md) |

<details>
<summary><b>📂 Expand Full File Tree</b></summary>

```text
Mark-LVIII/
├── JARVIS.bat                    # Windows 1-click launcher (picks verified Python & starts main.py)
├── JARVIS_Setup.bat              # Windows 1-click setup launcher
├── jarvis_setup.py               # GUI + CLI setup wizard (AI Studio link, 2 Gemini keys, installer)
├── setup.py                      # OS-aware pip + Playwright installer
├── main.py                       # Core loop: Gemini Live, audio I/O, clap/wake, voice confirm, tool dispatch
├── ui.py                         # JarvisUI window wrapper & plugin compatibility exports
├── AGENTS.md                     # Developer workspace rules
├── requirements.txt              # Python package list
├── gui/                          # PyQt6 HUD, 3D reactor, face renderer, overlays & Skydive floating bar/cursor
├── core/                         # Skydive planner/executor/safety/hooks, screenview, screenact, perception,
│   │                             # chess_engine, confirm, echo, wake_word, hotkey, outcome, tasks/, routines/
│   └── face_model.obj            # MediaPipe canonical 468-vertex face mesh (Apache-2.0)
├── actions/                      # Auto-discovered tool handlers (browser_control, chess_assistant, desktop_fast_tools, …)
├── plugins/                      # Optional single-file skills (delete a file to disable it)
├── providers/                    # Optional local & hosted engines (0.16 ms skip when unused)
├── agents/                       # Markdown background agents (general.md, researcher.md)
├── dashboard/                    # FastAPI + QR-paired mobile control UI
├── memory/                       # SQLite episodic memory + config_manager.py
├── tests/                        # test_skydive.py (56 unit tests) & test_stage_a_real_clicks.py
├── docs/build/                   # Build logs, architectural decisions & MANUAL_TEST_CHECKLIST.md
└── config/                       # App icon (runtime api_keys.json & certs/ are git-ignored)
```

</details>

---

## 🔒 Privacy & Tests

Everything personal stays on your disk — no telemetry, no JARVIS server, no bundled credentials.

| File *(git-ignored)* | Purpose |
| :--- | :--- |
| `config/api_keys.json` | Your Primary & optional 2nd Gemini key + provider settings *(plaintext — treat like a password)* |
| `config/certs/` | Local self-signed TLS certs for the phone dashboard |
| `memory/long_term.json`, `routines.json`, `tasks/`, `*.db` | Stored preferences, SQLite memory, checkpoints & task logs |

*(If a key is ever exposed publicly, revoke it immediately at [aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey).)*

**Run Verification Suites** *(offline — mocks OS input & model APIs)*:
```bash
python -m unittest tests/test_skydive.py    # 56 Skydive, setup, chess, UIA, confirmation & UI tests
python -m providers._tests                  # 105 local/provider pipeline checks
```

---

## ⚠️ License & Credits

- **License:** Personal and non-commercial use only — **[Creative Commons BY-NC 4.0](LICENSE)**.
- **3D Face Mesh:** `core/face_model.obj` from [MediaPipe](https://github.com/google-ai-edge/mediapipe) *(Apache License 2.0)*.
- **Base Architecture:** Built upon [FatihMakes](https://www.youtube.com/@FatihMakes) ([Instagram](https://www.instagram.com/fatihmakes)) Mark LVII architecture.
