"""JARVIS Mark LVIII — One-Click Setup Wizard (`JARVIS_Setup.bat` / `python jarvis_setup.py`).

Interactive setup before or after installing packages:
  1. Shows a clickable link to Google AI Studio (`https://aistudio.google.com/app/apikey`).
  2. Prompts for Primary Gemini API Key #1 and an Optional Backup Gemini API Key #2
     for automatic rate-limit/quota failover and better stability.
  3. Saves keys securely into git-ignored `config/api_keys.json` (never logs secrets).
  4. Downloads required dependencies via `setup.py` with live progress output.
"""
from __future__ import annotations

import argparse
import platform
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
GEMINI_API_KEY_URL = "https://aistudio.google.com/app/apikey"


def detected_os_name() -> str:
    sys_low = platform.system().lower()
    if sys_low == "windows":
        return "windows"
    if sys_low == "darwin":
        return "mac"
    return "linux"


def open_api_key_page(url: str = GEMINI_API_KEY_URL) -> bool:
    """Open the official Google Gemini API key console in the user's browser."""
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def save_setup_keys(
    primary_key: str,
    backup_key: str = "",
    *,
    os_system: str | None = None,
    local_only: bool = False,
) -> dict:
    """Persist setup configuration into git-ignored `config/api_keys.json` cleanly."""
    from memory import config_manager

    os_val = (os_system or detected_os_name()).strip().lower()
    k1 = (primary_key or "").strip()
    k2 = (backup_key or "").strip()

    if not local_only:
        err1 = config_manager.validate_gemini_api_key(k1, allow_empty=True)
        if err1:
            raise ValueError(err1)
        err2 = config_manager.validate_gemini_api_key(k2, allow_empty=True)
        if err2:
            raise ValueError(f"Backup Key #2 invalid: {err2}")

    existing = config_manager.load_api_keys()
    had_primary = config_manager.has_valid_gemini_key(existing)

    fields: dict = {"os_system": os_val}
    if local_only:
        fields["local_only"] = True
        if not had_primary:
            fields["gemini_api_key"] = ""
        config_manager.update_config(**fields)
    else:
        fields["local_only"] = False
        config_manager.update_config(**fields)
        if k1:
            config_manager.save_api_keys(k1, k2)
        elif k2:
            # Keep existing primary key and update optional 2nd backup key.
            config_manager.save_gemini_fallback_keys([k2] + config_manager.get_gemini_fallback_keys())

    try:
        from core import gemini as _gemini
        _gemini.api_key(refresh=True)
    except Exception:
        pass

    final_cfg = config_manager.load_api_keys()
    return {
        "ok": True,
        "os_system": os_val,
        "local_only": bool(final_cfg.get("local_only", False)),
        "has_primary": config_manager.has_valid_gemini_key(final_cfg) or had_primary,
        "has_backup": bool(config_manager.get_gemini_fallback_keys()),
    }


def download_required_files(
    *,
    on_output: Callable[[str], None] | None = None,
    script_path: Path | None = None,
) -> tuple[bool, str]:
    """Run `setup.py` (`pip install -r requirements.txt` + Playwright browsers) with live log streaming."""
    log = on_output or print
    setup_script = Path(script_path or (HERE / "setup.py"))
    if not setup_script.is_file():
        return False, f"Missing setup script: {setup_script}"

    log(f"Starting dependency download via {setup_script.name}...")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(setup_script)],
        cwd=str(setup_script.parent),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.rstrip()
        if line:
            log(line)
    rc = proc.wait()
    if rc == 0:
        return True, "All required packages and browser components are installed."
    return False, f"Installer exited with code {rc}."


def _has_saved_primary() -> tuple[bool, bool]:
    try:
        from memory import config_manager
        has_p = config_manager.has_valid_gemini_key()
        has_b = bool(config_manager.get_gemini_fallback_keys())
        return has_p, has_b
    except Exception:
        return False, False


def _run_tk_gui() -> int:
    import tkinter as tk
    from tkinter import messagebox, ttk

    has_p, has_b = _has_saved_primary()

    root = tk.Tk()
    root.title("JARVIS Mark LVIII — Setup Wizard")
    root.geometry("680x620")
    root.minsize(600, 560)
    root.configure(bg="#071019")

    # Apply app icon if available
    ico_path = HERE / "config" / "jarvis.ico"
    if ico_path.is_file() and platform.system() == "Windows":
        try:
            root.iconbitmap(str(ico_path))
        except Exception:
            pass

    bg = "#071019"
    card_bg = "#0c1824"
    fg_main = "#e6f4ff"
    fg_dim = "#8ba6be"
    accent = "#00d4ff"
    green = "#22c55e"
    amber = "#f59e0b"
    entry_bg = "#050c12"

    header = tk.Frame(root, bg=bg)
    header.pack(fill="x", padx=22, pady=(16, 8))
    tk.Label(
        header,
        text="JARVIS MARK LVIII — SETUP",
        font=("Segoe UI", 16, "bold"),
        fg=accent,
        bg=bg,
    ).pack(anchor="w")
    tk.Label(
        header,
        text="Configure up to 2 Gemini API keys (2nd key is optional for automatic quota failover) and install required files.",
        font=("Segoe UI", 9),
        fg=fg_dim,
        bg=bg,
        wraplength=630,
        justify="left",
    ).pack(anchor="w", pady=(2, 0))

    # Clickable Google Gemini API Key link banner
    link_card = tk.Frame(root, bg=card_bg, highlightbackground=accent, highlightthickness=1, padx=12, pady=10)
    link_card.pack(fill="x", padx=22, pady=(4, 10))
    tk.Label(
        link_card,
        text="Step 1 · Get your free Google Gemini API Key:",
        font=("Segoe UI", 9, "bold"),
        fg=fg_main,
        bg=card_bg,
    ).pack(anchor="w")
    link_lbl = tk.Label(
        link_card,
        text=f"Open Google AI Studio  →  {GEMINI_API_KEY_URL}",
        font=("Segoe UI", 10, "bold underline"),
        fg=accent,
        bg=card_bg,
        cursor="hand2",
    )
    link_lbl.pack(anchor="w", pady=(3, 0))
    link_lbl.bind("<Button-1>", lambda _e: open_api_key_page())

    # Key entry card
    keys_card = tk.Frame(root, bg=card_bg, highlightbackground="#1c3348", highlightthickness=1, padx=14, pady=12)
    keys_card.pack(fill="x", padx=22, pady=(0, 10))

    def _add_key_row(parent_frame, title_txt: str, hint_txt: str, existing_note: str):
        tk.Label(parent_frame, text=title_txt, font=("Segoe UI", 9, "bold"), fg=fg_main, bg=card_bg).pack(anchor="w")
        tk.Label(parent_frame, text=hint_txt, font=("Segoe UI", 8), fg=fg_dim, bg=card_bg).pack(anchor="w", pady=(0, 3))
        row = tk.Frame(parent_frame, bg=card_bg)
        row.pack(fill="x", pady=(0, 8))
        var = tk.StringVar()
        ent = tk.Entry(
            row,
            textvariable=var,
            show="*",
            font=("Consolas", 10),
            bg=entry_bg,
            fg=fg_main,
            insertbackground=accent,
            relief="flat",
            highlightbackground="#25445f",
            highlightthickness=1,
        )
        ent.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))

        shown = {"v": False}

        def _toggle_eye():
            shown["v"] = not shown["v"]
            ent.configure(show="" if shown["v"] else "*")
            eye_btn.configure(text="Hide" if shown["v"] else "Show")

        def _paste():
            try:
                var.set(root.clipboard_get().strip())
            except Exception:
                pass

        eye_btn = tk.Button(
            row, text="Show", command=_toggle_eye, font=("Segoe UI", 8, "bold"),
            bg="#122436", fg=fg_dim, activebackground="#1b3550", activeforeground=fg_main,
            relief="flat", padx=10, cursor="hand2",
        )
        eye_btn.pack(side="left", padx=(0, 4), ipady=4)
        paste_btn = tk.Button(
            row, text="Paste", command=_paste, font=("Segoe UI", 8, "bold"),
            bg="#122436", fg=accent, activebackground="#1b3550", activeforeground=fg_main,
            relief="flat", padx=10, cursor="hand2",
        )
        paste_btn.pack(side="left", ipady=4)
        if existing_note:
            tk.Label(parent_frame, text=existing_note, font=("Segoe UI", 8), fg=green, bg=card_bg).pack(anchor="w", pady=(0, 4))
        return var, ent

    key1_var, key1_ent = _add_key_row(
        keys_card,
        "Gemini API Key #1 (Primary)",
        "Required for Gemini Live voice, Skydive planning & screen vision (saved only on your PC in config/api_keys.json).",
        "Saved primary key detected on this PC — leave blank to keep existing, or enter a new key." if has_p else "",
    )
    key2_var, key2_ent = _add_key_row(
        keys_card,
        "Gemini API Key #2 (Optional — Recommended for Better Working)",
        "Optional second Gemini API key: JARVIS automatically fails over here if Key #1 hits rate limits / quota.",
        "Saved backup key already configured — leave blank to keep it, or replace it." if has_b else "",
    )

    local_only_var = tk.BooleanVar(value=False)
    local_chk = tk.Checkbutton(
        keys_card,
        text="Use Local Models Only (skip Gemini API keys — configure Ollama/Whisper inside Settings)",
        variable=local_only_var,
        font=("Segoe UI", 8),
        fg=amber,
        bg=card_bg,
        selectcolor=entry_bg,
        activebackground=card_bg,
        activeforeground=amber,
    )
    local_chk.pack(anchor="w", pady=(2, 0))

    # Action buttons + progress
    btn_row = tk.Frame(root, bg=bg)
    btn_row.pack(fill="x", padx=22, pady=(0, 8))

    status_var = tk.StringVar(value="Ready to save keys and install required packages.")
    pbar = ttk.Progressbar(root, mode="indeterminate")

    log_box = tk.Text(
        root,
        height=10,
        font=("Consolas", 8),
        bg=entry_bg,
        fg="#bfe6ff",
        relief="flat",
        highlightbackground="#1c3348",
        highlightthickness=1,
        state="disabled",
    )

    def _append_log(msg: str) -> None:
        def _do():
            log_box.configure(state="normal")
            log_box.insert("end", msg + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(0, _do)

    launch_btn = tk.Button(
        btn_row,
        text="Launch JARVIS",
        font=("Segoe UI", 10, "bold"),
        bg="#123026",
        fg=green,
        relief="flat",
        padx=14,
        state="disabled",
        cursor="hand2",
        command=lambda: (subprocess.Popen([sys.executable, str(HERE / "main.py")], cwd=str(HERE)), root.destroy()),
    )

    def _start_setup() -> None:
        from memory import config_manager

        k1 = key1_var.get().strip()
        k2 = key2_var.get().strip()
        local_only = bool(local_only_var.get())
        if not local_only and not k1 and not has_p:
            messagebox.showwarning(
                "Gemini API Key Needed",
                "Please enter Gemini API Key #1 (or tick 'Use Local Models Only').\n"
                "Click the Google AI Studio link above to create a free key.",
            )
            key1_ent.focus_set()
            return

        if not local_only:
            err1 = config_manager.validate_gemini_api_key(k1, allow_empty=has_p)
            if err1:
                messagebox.showwarning("Invalid Primary Gemini Key", err1)
                key1_ent.focus_set()
                return
            err2 = config_manager.validate_gemini_api_key(k2, allow_empty=True)
            if err2:
                messagebox.showwarning("Invalid Backup Gemini Key #2", err2)
                key2_ent.focus_set()
                return

        try:
            res = save_setup_keys(k1, k2, local_only=local_only)
        except Exception as exc:
            messagebox.showwarning("Invalid API Key", str(exc))
            key1_ent.focus_set()
            return
        install_btn.configure(state="disabled", text="Downloading Required Files...")
        status_var.set("Installing Python dependencies & Playwright browsers (this may take a few minutes)...")
        pbar.start(12)
        _append_log(
            f"[Config] Saved settings cleanly to config/api_keys.json "
            f"(primary={'set' if res['has_primary'] else 'none'}, "
            f"backup_key_2={'set' if res['has_backup'] else 'optional/none'})."
        )

        def _worker():
            ok, msg = download_required_files(on_output=_append_log)
            def _finish():
                pbar.stop()
                if ok:
                    status_var.set("Setup complete! Click 'Launch JARVIS' to start.")
                    install_btn.configure(state="normal", text="Re-run Setup / Update")
                    launch_btn.configure(state="normal", bg="#166534", fg="#ffffff")
                    _append_log("[DONE] Setup finished cleanly.")
                else:
                    status_var.set(f"Setup hit an error: {msg}")
                    install_btn.configure(state="normal", text="Retry Download")
                    _append_log(f"[ERR] {msg}")
            root.after(0, _finish)

        threading.Thread(target=_worker, daemon=True, name="jarvis-setup-worker").start()

    install_btn = tk.Button(
        btn_row,
        text="Save Keys & Download Required Files",
        font=("Segoe UI", 10, "bold"),
        bg=accent,
        fg="#031018",
        activebackground="#38e2ff",
        relief="flat",
        padx=16,
        cursor="hand2",
        command=_start_setup,
    )
    install_btn.pack(side="left", ipady=7)
    launch_btn.pack(side="right", ipady=7)

    tk.Label(root, textvariable=status_var, font=("Segoe UI", 9, "bold"), fg=accent, bg=bg).pack(anchor="w", padx=22, pady=(0, 4))
    pbar.pack(fill="x", padx=22, pady=(0, 6))
    log_box.pack(fill="both", expand=True, padx=22, pady=(0, 16))

    root.mainloop()
    return 0


def _run_cli() -> int:
    from memory import config_manager

    print("=== JARVIS Mark LVIII Setup ===")
    print(f"Get your free Google Gemini API key here:\n  {GEMINI_API_KEY_URL}\n")
    if input("Open Google AI Studio in your browser now? [y/N]: ").strip().lower() in ("y", "yes"):
        open_api_key_page()

    has_p, has_b = _has_saved_primary()
    local_only = False
    while True:
        hint1 = " (leave blank to keep existing)" if has_p else " (or leave blank for local-only mode)"
        k1 = input(f"Enter Gemini API Key #1 [Primary]{hint1}: ").strip()
        if not k1 and not has_p:
            local_only = input("Continue without Gemini key in Local Models Only mode? [y/N]: ").strip().lower() in ("y", "yes")
            if not local_only:
                print("Setup cancelled — a primary key or local-only mode is required.")
                return 1
            break
        err1 = config_manager.validate_gemini_api_key(k1, allow_empty=has_p)
        if not err1:
            break
        print(f"[!] {err1}")

    k2 = ""
    if not local_only:
        hint2 = " (optional, keeps existing if blank)" if has_b else " (optional — press Enter to skip)"
        while True:
            k2 = input(f"Enter Gemini API Key #2 [Backup/Better Working]{hint2}: ").strip()
            err2 = config_manager.validate_gemini_api_key(k2, allow_empty=True)
            if not err2:
                break
            print(f"[!] {err2}")

    res = save_setup_keys(k1, k2, local_only=local_only)
    print(f"Saved config/api_keys.json (primary={res['has_primary']}, backup={res['has_backup']}, os={res['os_system']}).")
    ok, msg = download_required_files()
    print(msg)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS Mark LVIII interactive setup wizard.")
    parser.add_argument("--cli", action="store_true", help="Run interactive terminal setup instead of GUI.")
    args = parser.parse_args(argv)

    if not args.cli:
        try:
            return _run_tk_gui()
        except Exception as exc:
            print(f"[Setup] GUI unavailable ({exc}) — switching to terminal setup.")
    return _run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
