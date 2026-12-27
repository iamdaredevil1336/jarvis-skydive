"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It is a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module hands the UI a banner with CONFIRM / CANCEL and returns
         IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — the user presses CONFIRM, the UI calls `resolve()`,
         which runs the stored callable off the Qt thread.

    Nothing blocks. The model keeps talking while the banner is up, so this
    costs no latency at all; in fact it is cheaper than the old gate, which
    burned two tool round trips (reject, then re-call) on every shutdown.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things. Anything that can be reversed should be
    done at once and pushed onto core/undo.py instead — undo is faster than a
    question, and an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Callable, Optional

# A pending confirmation is abandoned after this long. Chosen to outlast a
# normal "hang on, let me look at the screen" pause without leaving a live
# shutdown button sitting on the HUD for the rest of the day.
TIMEOUT_SECONDS = 90.0
# Ignore affirmative voice tokens arriving immediately after the banner is raised
# so words from the triggering command or TTS bleed cannot self-confirm.
MIN_VOICE_SETTLE_S = 0.65

_REFUSE_PHRASES = frozenset({
    "no", "nope", "nah", "negative", "cancel", "cancel it", "cancel that",
    "stop", "stop it", "abort", "dont", "don't", "do not",
    "dont send", "don't send", "do not send", "dont send it", "don't send it",
    "never mind", "nevermind", "reject", "decline", "skip", "skip it",
    "wait no", "no thanks", "no thank you",
    "nahi", "na", "mat", "mat bhejo", "ruko", "band karo",
    "hayir", "iptal",
})

_REFUSE_TOKENS = frozenset({
    "no", "nope", "nah", "cancel", "stop", "abort", "dont", "don't",
    "reject", "decline", "nevermind", "nahi", "mat", "ruko", "iptal",
})

_AFFIRM_PHRASES = frozenset({
    "yes", "yeah", "yep", "yup", "affirmative", "confirm", "confirmed",
    "confirm it", "allow", "allow it", "approve", "approved", "proceed",
    "send", "send it", "send now", "yes send", "yes send it", "yes confirm",
    "yes allow", "yes proceed", "yes do it", "go ahead", "do it",
    "ok", "okay", "sure", "haan", "han", "haan bhejo", "bhej do",
    "haan bhej do", "theek hai", "thik hai", "kar do", "evet", "onayla",
})


@dataclass
class _Pending:
    key:     str
    title:   str
    detail:  str
    run:     Callable[[], str]
    at:      float
    restore_hwnd: int = 0


_queue: list[_Pending] = []
_lock = threading.Lock()

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None


def bind(show, hide, log=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def _prune_expired_locked(now: float) -> None:
    while _queue and (now - _queue[0].at > TIMEOUT_SECONDS):
        exp = _queue.pop(0)
        _log(f"SYS: Confirmation expired — {exp.title}")


def _capture_restore_hwnd() -> int:
    try:
        from core import screenact
        if hasattr(screenact, "capture_non_self_foreground_hwnd"):
            return int(screenact.capture_non_self_foreground_hwnd() or 0)
    except Exception:
        pass
    return 0


def _restore_target_hwnd(hwnd: int) -> None:
    try:
        from core import screenact
        if screenact._self_has_keyboard() and hasattr(screenact, "restore_non_self_hwnd"):
            screenact.restore_non_self_hwnd(hwnd)
    except Exception:
        pass


def request(key: str, title: str, detail: str, run: Callable[[], str]) -> str:
    """Park an irreversible action behind the on-screen gate.

    Returns the sentence the tool should hand back to the model — phrased as an
    instruction so the assistant asks the user out loud in their own language,
    rather than reading an English string verbatim."""
    if _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    restore_hwnd = _capture_restore_hwnd()
    item = _Pending(
        key=key,
        title=title,
        detail=detail,
        run=run,
        at=time.monotonic(),
        restore_hwnd=restore_hwnd,
    )
    with _lock:
        _prune_expired_locked(item.at)
        # Replace same-key retry if it wasn't answered yet; otherwise queue cleanly
        _queue[:] = [p for p in _queue if p.key != key]
        _queue.append(item)
        show_now = _queue[0]

    try:
        _show_cb(show_now.title, show_now.detail)
    except Exception as e:
        with _lock:
            _queue[:] = [p for p in _queue if p is not item]
            nxt = _queue[0] if _queue else None
        if nxt is not None:
            try:
                _show_cb(nxt.title, nxt.detail)
            except Exception:
                pass
        return f"Could not ask for confirmation: {e}. Nothing was done."

    _log(f"SYS: Awaiting confirmation — {title}")
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        f"Ask ONE short question in the user's own language (e.g., whether to go ahead) "
        f"so they can reply by voice ('Confirm' / 'Yes' / 'Send it' or 'Cancel' / 'No') "
        f"or click the HUD banner. Do not claim it is done."
    )


def resolve(accepted: bool) -> None:
    """Called by the UI when the user presses CONFIRM or CANCEL.

    Runs the stored callable on a worker thread — this is invoked from the Qt
    thread, and shutting the machine down from inside a button handler would
    freeze the interface on its way out."""
    now = time.monotonic()
    with _lock:
        _prune_expired_locked(now)
        p = _queue.pop(0) if _queue else None
        nxt = _queue[0] if _queue else None

    if nxt is not None and _show_cb:
        try:
            _show_cb(nxt.title, nxt.detail)
        except Exception:
            pass
    elif _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if p is None:
        return

    if now - p.at > TIMEOUT_SECONDS:
        _log(f"SYS: Confirmation expired — {p.title}")
        return

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        return

    def _worker():
        try:
            # Clicking CONFIRM on the HUD moves keyboard focus onto JARVIS; restore
            # the original target window before executing confirmed key/type callbacks.
            _restore_target_hwnd(p.restore_hwnd)
            result = p.run() or "Done."
            _log(f"SYS: Confirmed — {p.title}. {result}")
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    now = time.monotonic()
    with _lock:
        _prune_expired_locked(now)
        return _queue[0].title if _queue else ""


def has_pending() -> bool:
    """True when at least one un-expired confirmation is waiting."""
    return bool(pending_title())


def pending_created_at() -> float:
    """Monotonic creation timestamp of the head pending confirmation, or 0.0."""
    now = time.monotonic()
    with _lock:
        _prune_expired_locked(now)
        return float(_queue[0].at) if _queue else 0.0


def parse_voice_confirmation(text: str) -> Optional[bool]:
    """Parse a short spoken confirmation reply.

    Returns:
      - ``False`` for explicit refusal/cancellation (checked BEFORE affirmation).
      - ``True``  for explicit standalone/short confirmation phrases.
      - ``None``  for ambiguous, unrelated, or long conversational sentences.
    """
    norm = unicodedata.normalize("NFKC", text or "").lower()
    norm = re.sub(r"[^\w\s']", " ", norm)
    tokens = [t for t in norm.split() if t]
    if not tokens or len(tokens) > 6:
        return None

    # Strip polite filler words around the head/tail without dropping negatives.
    stripped = list(tokens)
    while len(stripped) >= 2 and stripped[0] in ("hey", "hi", "jarvis", "please"):
        if stripped[0] == "hey" and stripped[1] == "jarvis":
            stripped = stripped[2:]
        else:
            stripped = stripped[1:]
    while len(stripped) >= 2 and stripped[-1] in ("please", "jarvis"):
        stripped = stripped[:-1]
    if not stripped:
        stripped = tokens

    phrase = " ".join(stripped)
    if phrase in _REFUSE_PHRASES or any(tok in _REFUSE_TOKENS for tok in stripped):
        return False
    if phrase in _AFFIRM_PHRASES:
        return True
    return None


def try_resolve_from_voice(
    text: str,
    *,
    allow_yes: bool = True,
    now: float | None = None,
    min_settle_s: float = MIN_VOICE_SETTLE_S,
) -> tuple[bool, bool, str]:
    """Attempt to answer the frontmost pending confirmation from spoken text.

    Returns ``(handled, accepted, title)``. Refusals resolve immediately even
    while TTS is winding down; confirmations require ``allow_yes=True`` and
    that the pending gate has settled for at least ``min_settle_s`` seconds.
    """
    ans = parse_voice_confirmation(text)
    if ans is None:
        return (False, False, "")

    cur_now = float(now) if now is not None else time.monotonic()
    with _lock:
        _prune_expired_locked(cur_now)
        if not _queue:
            return (False, False, "")
        head = _queue[0]
        age = max(0.0, cur_now - head.at)
        if ans is True:
            if not allow_yes or age < max(0.0, float(min_settle_s)):
                return (False, False, "")
        title = head.title

    resolve(ans)
    return (True, ans, title)
