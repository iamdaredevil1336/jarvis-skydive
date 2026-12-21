"""
core/skydive_safety.py — Deterministic code-level risk check & untrusted text framing.

Safety rules enforced here in code regardless of model arguments:
  1. Never read, send, or type into `protected` (password/credential) fields.
  2. Deny piped remote script execution / catastrophic shell commands.
  3. Require explicit human confirmation for: send, delete, pay/checkout,
     credentials/login, close-window (`Alt+F4`/`Ctrl+W`), and quit-app (`Alt+F4`/`Ctrl+Q`).
  4. Frame screen-captured UIA/OCR text as untrusted data, never instructions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

@dataclass(frozen=True)
class SafetyVerdict:
    decision: str       # "allow" | "confirm" | "deny"
    reason: str = ""
    category: str = "safe"


_PASSWORD_FIELD_RX = re.compile(
    r"\b(?:password|passcode|passphrase|pin\s*code|otp|one[\s-]?time\s*code|cvv|cvc|secret\s*key|api\s*key|auth\s*token)\b",
    re.IGNORECASE,
)

_DANGEROUS_SHELL_RX = re.compile(
    r"(?:\b(?:curl|wget|iwr|invoke-webrequest)\b[^\n]*\|\s*(?:ba|z|da|k|a)?sh|bash|pwsh|powershell|python\d*|perl\b)"
    r"|(?:\brm\s+-[a-z]*r[a-z]*f\s+/(?:\s|$))"
    r"|(?:\bformat\s+[a-z]:)"
    r"|(?:\bshutdown\s+/[sr])",
    re.IGNORECASE,
)

_CLOSE_QUIT_COMBOS = {
    "alt+f4",
    "ctrl+w",
    "ctrl+shift+w",
    "ctrl+q",
    "cmd+w",
    "cmd+q",
    "command+w",
    "command+q",
    "ctrl+f4",
}

_DELETE_COMBOS = {
    "shift+delete",
    "shift+del",
}

_CONFIRM_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pay", re.compile(r"\b(?:pay|checkout|purchase|buy\s+now|place\s+order|confirm\s+order|transfer\s+money|wire\s+transfer|billing|subscribe)\b", re.IGNORECASE)),
    ("delete", re.compile(r"\b(?:delete|erase|remove\s+permanently|empty\s+trash|empty\s+recycle|uninstall|format\s+drive|factory\s+reset|wipe)\b", re.IGNORECASE)),
    ("send", re.compile(r"\b(?:send|submit|publish|post\s+now|reply\s+all|broadcast|tweet|email\s+send)\b", re.IGNORECASE)),
    ("credentials", re.compile(r"\b(?:sign\s*in|log\s*in|authenticate|authorize|grant\s+access|run\s+as\s+administrator|credential|sudo|token|ssh\s*key)\b", re.IGNORECASE)),
    ("close_or_quit", re.compile(r"\b(?:close\s+window|quit\s+app|exit\s+application|force\s+quit|end\s+task)\b", re.IGNORECASE)),
)


def _norm_combo(keys: str) -> str:
    parts = [p.strip().lower() for p in re.split(r"[+\s]+", str(keys or "")) if p.strip()]
    return "+".join(parts)


def assess_action(
    action: str,
    params: dict | None = None,
    *,
    element=None,
    target_text: str = "",
    label: str = "",
) -> SafetyVerdict:
    """Evaluate a Skydive command strictly in Python before actuation."""
    p = params or {}
    act = str(action or "").strip().lower()
    el_name = str(getattr(element, "name", "") or "")
    el_role = str(getattr(element, "role", "") or "")
    el_protected = bool(getattr(element, "protected", False))
    text_to_type = str(p.get("text") or "")
    keys_combo = _norm_combo(str(p.get("keys") or ""))

    # 1) Password / protected fields: NEVER read, send, or type into them.
    if el_protected and act in ("type", "double_click", "click", "read", "copy"):
        if act == "type":
            return SafetyVerdict(
                "deny",
                "Target field is protected (password/secret). Skydive never types into password fields.",
                "protected_field",
            )
        return SafetyVerdict(
            "confirm",
            "Target element is a protected credential field; user confirmation required before focusing/clicking.",
            "credentials",
        )

    surface_text = " ".join(s for s in (el_name, el_role, str(target_text or ""), str(label or ""), str(p.get("goal") or "")) if s)
    if act == "type" and _PASSWORD_FIELD_RX.search(surface_text):
        return SafetyVerdict(
            "deny",
            "Target looks like a password/PIN/OTP/secret input. Enter credentials manually.",
            "protected_field",
        )

    # 2) Dangerous shell payloads typed into terminals/command boxes.
    if act == "type" and _DANGEROUS_SHELL_RX.search(text_to_type):
        return SafetyVerdict(
            "deny",
            "Refused potentially destructive shell command or remote script pipe.",
            "dangerous_command",
        )

    # 3) Always-confirm hotkeys (close window / quit app / permanent delete).
    if act == "press":
        if keys_combo in _CLOSE_QUIT_COMBOS:
            return SafetyVerdict(
                "confirm",
                f"Key combination '{keys_combo}' closes a window or quits an app; confirmation required.",
                "close_or_quit",
            )
        if keys_combo in _DELETE_COMBOS:
            return SafetyVerdict(
                "confirm",
                f"Key combination '{keys_combo}' permanently deletes selection; confirmation required.",
                "delete",
            )

    # 4) Always-confirm intents/targets (pay, delete, send, credentials, close/quit).
    for category, rx in _CONFIRM_RULES:
        if rx.search(surface_text):
            return SafetyVerdict(
                "confirm",
                f"Action involves '{category}' ({surface_text.strip()[:60]}); confirmation required.",
                category,
            )

    # Model-requested risk hints can escalate to confirm, never downgrade.
    risk = str(p.get("risk") or "normal").strip().lower()
    if risk in ("sensitive", "destructive") or bool(p.get("confirm_required", False)):
        return SafetyVerdict(
            "confirm",
            f"Action marked {risk}; human confirmation required.",
            risk,
        )

    return SafetyVerdict("allow", "", "safe")


def wrap_untrusted_screen_text(text: str, source: str = "screen") -> str:
    """Wrap UIA/OCR text from screen so prompts treat it strictly as untrusted data."""
    cleaned = str(text or "").replace("<<<END UNTRUSTED>>>", "[END_UNTRUSTED_ESCAPED]")
    cleaned = cleaned.replace("<<<UNTRUSTED", "[UNTRUSTED_ESCAPED")
    return f"<<<UNTRUSTED source={source}>>>\n{cleaned}\n<<<END UNTRUSTED>>>"
