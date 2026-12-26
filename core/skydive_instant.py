"""Deterministic fast-path command matcher for Mark LVIII Skydive (P2.3).

Matches simple, unambiguous voice/text commands straight into executor
command dicts, skipping the LLM planner while still routing every command
through `SkydiveExecutor` and `core/skydive_safety.py`.
"""
from __future__ import annotations

import platform
import re
from typing import Any

from core.search_pipeline import (
    SEARCH_SITE_ALIASES as _SEARCH_SITE_ALIASES,
    SITE_URLS as _SITE_URLS,
    build_search_url as _build_search_url,
)

_QUESTION_PREFIXES = (
    "how ",
    "what ",
    "where ",
    "why ",
    "can you show",
    "show me how",
    "explain ",
    "tell me ",
)

_COMPOUND_RE = re.compile(r"\b(?:and\s+then|then|after\s+that)\b|[,;]\s+(?:and\s+)?", re.I)

_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "ctrl": "ctrl",
    "command": "cmd",
    "cmd": "cmd",
    "super": "win",
    "windows": "win",
    "win": "win",
    "option": "alt",
    "alt": "alt",
    "shift": "shift",
    "return": "enter",
    "enter": "enter",
    "escape": "esc",
    "esc": "esc",
    "spacebar": "space",
    "space": "space",
    "tab": "tab",
    "backspace": "backspace",
    "delete": "delete",
    "del": "delete",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "page_up": "pageup",
    "pagedown": "pagedown",
    "page_down": "pagedown",
    "plus": "equal",
    "minus": "minus",
}


def _mod_key(os_name: str | None) -> str:
    sys_name = (os_name or platform.system()).strip().lower()
    return "cmd" if sys_name.startswith(("darwin", "mac")) else "ctrl"


def _normalize_keys(raw: str) -> str:
    tokens = [t for t in re.split(r"[\s+\-]+", raw.strip().lower()) if t]
    if not tokens or len(tokens) > 4:
        return ""
    mapped: list[str] = []
    for tok in tokens:
        if tok in _KEY_ALIASES:
            mapped.append(_KEY_ALIASES[tok])
        elif re.fullmatch(r"[a-z0-9]|f(?:[1-9]|1[0-2])", tok):
            mapped.append(tok)
        else:
            return ""
    return "+".join(mapped)


def _strip_matching_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


_BARE_DOMAIN_RE = re.compile(
    r"^(?:localhost(?::\d+)?|(?:[a-z0-9-]+\.)+[a-z]{2,15}(?::\d+)?)(?:[/?#]\S*)?$",
    re.I,
)
_NON_WEB_FILE_EXTS = frozenset({
    "exe", "msi", "bat", "cmd", "ps1", "vbs", "lnk", "py", "pyw", "js", "ts",
    "txt", "md", "log", "pdf", "doc", "docx", "xls", "xlsx", "csv", "json",
    "xml", "yaml", "yml", "png", "jpg", "jpeg", "gif", "webp", "svg", "ico",
    "mp3", "wav", "mp4", "mkv", "avi", "zip", "rar", "7z", "tar", "gz", "db",
})


_KNOWN_APP_DOTTED_NAMES = frozenset({
    "paint.net", "battle.net", "qbittorrent.exe", "notepad.exe",
})
_KNOWN_FOLDER_NAMES = frozenset({
    "downloads", "documents", "desktop", "pictures", "videos", "music",
})


def normalize_web_target(target: str) -> str | None:
    """Return a normalized http(s) URL if `target` is a URL or bare domain, else None."""
    clean = _strip_matching_quotes(str(target or "").strip())
    if not clean or " " in clean:
        return None
    low = clean.lower()
    if low.startswith(("http://", "https://")):
        return clean
    if low.startswith("www.") and len(clean) > 4:
        return f"https://{clean}"
    if low in _KNOWN_APP_DOTTED_NAMES:
        return None
    if _BARE_DOMAIN_RE.match(clean):
        host = clean.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0]
        tld = host.rsplit(".", 1)[-1].lower()
        if tld in _NON_WEB_FILE_EXTS and not low.startswith("www."):
            return None
        return ("http://" if host.lower() == "localhost" else "https://") + clean
    return None


def _resolve_web_url(target: str) -> str | None:
    clean = _strip_matching_quotes(str(target or "").strip())
    if not clean:
        return None
    low = clean.lower()
    if low in _SITE_URLS:
        return _SITE_URLS[low]
    return normalize_web_target(clean)


def match_instant(utterance: str, *, os_name: str | None = None) -> list[dict[str, Any]] | None:
    """Return executor command dicts if `utterance` is an unambiguous instant command.

    Returns ``None`` when the planner LLM should handle the request (questions,
    multi-step clauses, screen-dependent UI targeting, etc.).
    """
    raw = str(utterance or "").strip()
    if not raw:
        return None

    low = raw.lower().rstrip(".!?").strip()
    if not low or raw.endswith("?") or any(low.startswith(p) for p in _QUESTION_PREFIXES):
        return None

    # Do not fast-path typed payloads prematurely if user said "type hello, then world",
    # except avoid matching compound multi-step commands on non-type verbs.
    is_type_cmd = bool(re.match(r"^(?:type|write|enter)\s+", low))
    if not is_type_cmd and _COMPOUND_RE.search(low):
        return None

    mod = _mod_key(os_name)
    is_mac = mod == "cmd"

    # 1. Clear annotations
    if low in {"clear", "clear all", "clear highlights", "clear annotations", "hide highlights"}:
        return [{"action": "clear_highlights"}]

    # 2. Scrolling / paging
    if low in {"page down", "pagedown", "next page"}:
        return [{"action": "press", "keys": "pagedown", "label": "page down", "intent": "act"}]
    if low in {"page up", "pageup", "previous page", "prev page"}:
        return [{"action": "press", "keys": "pageup", "label": "page up", "intent": "act"}]

    m_scroll = re.fullmatch(
        r"scroll\s+(up|down|left|right)(?:\s+(?:(\d+)|(a|one|half|two|three)\s+(pages?|lines?|times?)|a\s+little|a\s+bit|a\s+lot))?",
        low,
    )
    if m_scroll:
        direction = m_scroll.group(1)
        num_s = m_scroll.group(2)
        word_qty = (m_scroll.group(3) or "").lower()
        unit = (m_scroll.group(4) or "").lower()
        amount = 4
        if num_s:
            n = max(1, min(30, int(num_s)))
            amount = min(30, n * 10) if unit.startswith("page") else n
        elif word_qty:
            mult = {"a": 1, "one": 1, "half": 1, "two": 2, "three": 3}.get(word_qty, 1)
            if word_qty == "half" and unit.startswith("page"):
                amount = 6
            elif unit.startswith("page"):
                amount = min(30, mult * 10)
            else:
                amount = max(1, mult * 3)
        elif low.endswith("a little") or low.endswith("a bit"):
            amount = 2
        elif low.endswith("a lot"):
            amount = 10
        return [{"action": "scroll", "direction": direction, "amount": amount, "label": f"scroll {direction}", "intent": "act"}]

    # 3. Tabs, zoom, navigation, clipboard
    simple_keys: dict[str, tuple[str, str]] = {
        "next tab": ("ctrl+tab", "next tab"),
        "switch tab": ("ctrl+tab", "next tab"),
        "tab right": ("ctrl+tab", "next tab"),
        "previous tab": ("ctrl+shift+tab", "previous tab"),
        "prev tab": ("ctrl+shift+tab", "previous tab"),
        "last tab": ("ctrl+shift+tab", "previous tab"),
        "tab left": ("ctrl+shift+tab", "previous tab"),
        "new tab": (f"{mod}+t", "new tab"),
        "open a new tab": (f"{mod}+t", "new tab"),
        "open new tab": (f"{mod}+t", "new tab"),
        "close tab": (f"{mod}+w", "close tab"),
        "close this tab": (f"{mod}+w", "close tab"),
        "zoom in": (f"{mod}+equal", "zoom in"),
        "zoom out": (f"{mod}+minus", "zoom out"),
        "reset zoom": (f"{mod}+0", "reset zoom"),
        "zoom reset": (f"{mod}+0", "reset zoom"),
        "go back": ("cmd+left" if is_mac else "alt+left", "go back"),
        "navigate back": ("cmd+left" if is_mac else "alt+left", "go back"),
        "go forward": ("cmd+right" if is_mac else "alt+right", "go forward"),
        "navigate forward": ("cmd+right" if is_mac else "alt+right", "go forward"),
        "refresh": (f"{mod}+r", "refresh"),
        "reload page": (f"{mod}+r", "refresh"),
        "find in page": (f"{mod}+f", "find in page"),
        "search page": (f"{mod}+f", "find in page"),
        "copy": (f"{mod}+c", "copy"),
        "copy that": (f"{mod}+c", "copy"),
        "paste": (f"{mod}+v", "paste"),
        "paste that": (f"{mod}+v", "paste"),
        "undo": (f"{mod}+z", "undo"),
        "undo that": (f"{mod}+z", "undo"),
        "redo": ("cmd+shift+z" if is_mac else "ctrl+y", "redo"),
        "select all": (f"{mod}+a", "select all"),
        "address bar": (f"{mod}+l", "address bar"),
        "focus address bar": (f"{mod}+l", "address bar"),
        "url bar": (f"{mod}+l", "address bar"),
        "reopen tab": (f"{mod}+shift+t", "reopen closed tab"),
        "reopen closed tab": (f"{mod}+shift+t", "reopen closed tab"),
        "scroll to top": ("home", "scroll to top"),
        "top of page": ("home", "scroll to top"),
        "scroll to bottom": ("end", "scroll to bottom"),
        "bottom of page": ("end", "scroll to bottom"),
    }
    if low in simple_keys:
        keys, label = simple_keys[low]
        return [{"action": "press", "keys": keys, "label": label, "intent": "act"}]

    # 3b. Direct web search ("search in yt for lofi", "yt search cats", "google python", "search for ...")
    _site_pat = r"(?:yt|you\s*tube|youtube|google|github|wikipedia|wiki|reddit|amazon|bing|duckduckgo|ddg)"
    m_site_search = re.fullmatch(
        rf"(?:search|find|look\s+up)\s+(?:(?:on|in)\s+)?({_site_pat})\s+(?:for\s+)?(.{{1,140}})",
        raw,
        flags=re.I,
    )
    if not m_site_search:
        m_site_search = re.fullmatch(
            rf"({_site_pat})\s+search\s+(?:for\s+)?(.{{1,140}})",
            raw,
            flags=re.I,
        )
    if not m_site_search:
        m_site_search = re.fullmatch(
            rf"(?:search|find|look\s+up)\s+(.{{1,140}}?)\s+(?:on|in)\s+({_site_pat})",
            raw,
            flags=re.I,
        )
        if m_site_search:
            q_txt = _strip_matching_quotes(m_site_search.group(1).strip())
            site_name = _SEARCH_SITE_ALIASES.get(m_site_search.group(2).strip().lower(), "google")
            if q_txt and not _COMPOUND_RE.search(q_txt):
                return [{"action": "open", "target": _build_search_url(q_txt, site_name), "label": f"search {site_name}: {q_txt}", "intent": "act"}]
    else:
        site_name = _SEARCH_SITE_ALIASES.get(m_site_search.group(1).strip().lower(), "google")
        q_txt = _strip_matching_quotes(m_site_search.group(2).strip())
        if q_txt and not _COMPOUND_RE.search(q_txt):
            return [{"action": "open", "target": _build_search_url(q_txt, site_name), "label": f"search {site_name}: {q_txt}", "intent": "act"}]

    m_web_search = re.fullmatch(
        r"(?:google|search\s+(?:the\s+)?(?:web|internet|online|google)?\s*for|search\s+for|web\s+search(?:\s+for)?|look\s+up)\s+(.{1,140})",
        raw,
        flags=re.I,
    )
    if m_web_search:
        q_txt = _strip_matching_quotes(m_web_search.group(1).strip())
        if q_txt and not _COMPOUND_RE.search(q_txt) and q_txt.lower() not in {"this page", "page", "in page"}:
            return [{"action": "open", "target": _build_search_url(q_txt, "google"), "label": f"search web: {q_txt}", "intent": "act"}]

    # 3c. Explicit web navigation ("go to youtube.com", "visit github", "open website reddit.com")
    m_nav = re.fullmatch(
        r"(?:go\s+to|visit|navigate\s+to|browse\s+to|open\s+(?:the\s+)?(?:website|site|url))\s+(.{1,140})",
        raw,
        flags=re.I,
    )
    if m_nav:
        site_target = m_nav.group(1).strip().rstrip(".!?").strip()
        web_url = _resolve_web_url(site_target)
        if web_url:
            return [{"action": "open", "target": web_url, "label": f"open {site_target}", "intent": "act"}]

    # 4. Open / launch app, folder, or URL
    m_open = re.fullmatch(r"(?:open|launch|start)\s+(.{1,140})", raw, flags=re.I)
    if m_open:
        target = _strip_matching_quotes(m_open.group(1).strip().rstrip(".!?").strip())
        web_url = _resolve_web_url(target)
        if web_url:
            return [{"action": "open", "target": web_url, "label": f"open {target}", "intent": "act"}]
        folder_norm = re.sub(r"^(?:my|the)\s+", "", target.lower()).strip()
        folder_norm = re.sub(r"\s+folder$", "", folder_norm).strip()
        if folder_norm in _KNOWN_FOLDER_NAMES and not re.search(r"\b(?:subfolder|directory|inside|under|and|then)\b", target, flags=re.I):
            return [{"action": "open", "target": folder_norm, "label": f"open {folder_norm}", "intent": "act"}]
        # Leave compound tasks and subfolder requests to the planner / full assistant.
        if (
            target
            and not re.search(r"\b(?:and|then|to\s+\w+|for\s+me|subfolder|directory|inside|under)\b", target, flags=re.I)
            and not re.search(r"\bfolder\b", target, flags=re.I)
        ):
            return [{"action": "open", "target": target, "label": f"open {target}", "intent": "act"}]

    # 5. Focus / switch to app
    m_focus = re.fullmatch(r"(?:focus|switch\s+to|bring\s+up)\s+(.{1,60})", raw, flags=re.I)
    if m_focus:
        app = m_focus.group(1).strip().rstrip(".!?").strip()
        if app and not re.search(r"\b(?:and|then)\b", app, flags=re.I):
            return [{"action": "focus_app", "app_name": app, "label": f"focus {app}", "intent": "act"}]

    # 6. Type literal text (preserve casing & punctuation inside payload)
    m_type = re.match(r"^(type|write|enter)\s+(.+)$", raw, flags=re.I | re.S)
    if m_type:
        verb = m_type.group(1).lower()
        arg_raw = m_type.group(2).strip()
        is_quoted = (
            len(arg_raw) >= 2
            and arg_raw[0] == arg_raw[-1]
            and arg_raw[0] in ("'", '"')
        )
        payload = _strip_matching_quotes(arg_raw)
        if payload:
            if not is_quoted:
                if re.match(r"^(?:into|in\s+(?:the\s+|this\s+|that\s+|a\s+)?|on\s+(?:the\s+)?|to\s+|about\s+|me\s+)", payload, flags=re.I):
                    return None
                if re.search(
                    r"\b(?:a|an|the|some)\s+(?:java|python|c\+\+|c#|js|javascript|typescript|html|css|sql|bash|powershell|code|program|script|function|class|algorithm|email|message|letter|essay|poem|story|report|summary|paragraph|article|blog|post|reply|response)\b",
                    payload,
                    flags=re.I,
                ):
                    return None
                if verb == "write" and re.match(r"^(?:code|me\s+a|some\s+)", payload, flags=re.I):
                    return None
                if re.search(r"\b(?:and|then)\s+(?:press|hit|click|tap|submit|send|open|close|scroll|search)\b", payload, flags=re.I):
                    return None
            return [{"action": "type", "text": payload, "label": "type text", "intent": "act"}]

    # 7. Press shortcut keys
    m_press = re.fullmatch(r"(?:press|hit)\s+([a-z0-9+\-\s]{1,40})", low)
    if m_press:
        keys = _normalize_keys(m_press.group(1))
        if keys:
            return [{"action": "press", "keys": keys, "label": f"press {keys}", "intent": "act"}]

    # 8. Wait N seconds
    m_wait = re.fullmatch(r"(?:wait|pause)\s+(\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds|ms)?", low)
    if m_wait:
        val = float(m_wait.group(1))
        ms = int(val if low.endswith("ms") else val * 1000.0)
        ms = max(100, min(10000, ms))
        return [{"action": "wait", "ms": ms}]

    # 9. Multilingual Hinglish / Hindi / phonetic ASR fast-path (adapted cleanly from jiwa)
    hi = _match_hinglish_instant(raw, is_mac=is_mac)
    if hi is not None:
        return hi

    return None


_ASR_TARGET_FIXES = {
    "krom": "chrome",
    "you tube": "youtube",
    "g mail": "gmail",
    "ji mel": "gmail",
    "ji mail": "gmail",
    "jimel": "gmail",
    "क्रोम": "chrome",
    "यूट्यूब": "youtube",
    "नोटपैड": "notepad",
    "कैलकुलेटर": "calculator",
    "सेटिंग्स": "settings",
    "डाउनलोड्स": "downloads",
    "ક્રોમ": "chrome",
    "યુટ્યુબ": "youtube",
    "યૂટ્યૂબ": "youtube",
    "નોટપેડ": "notepad",
    "કેલ્ક્યુલેટર": "calculator",
    "સેટિંગ્સ": "settings",
    "ડાઉનલોડ્સ": "downloads",
}


def _match_hinglish_instant(raw: str, *, is_mac: bool = False) -> list[dict[str, Any]] | None:
    text = raw.strip().rstrip("।.!?").strip()
    if not text or len(text) > 160:
        return None
    low = text.lower()
    if not re.search(
        r"[\u0900-\u097F\u0A80-\u0AFF]|\b(?:karo|kholo|khol|band|neeche|niche|upar|oopar|aadha|thoda|thora|zyada|jyada|naye)\b",
        low,
    ):
        return None
    if re.search(r"\b(?:and|aur|phir|fir|then)\b", low):
        return None
    # Close current browser tab in Hindi / Hinglish / Gujarati
    if re.fullmatch(r"(?:ye|yeh|is|this|current|आ|ये|यह|इस|આ)\s*(?:wala\s+|वाला\s+|વાળો\s+)?(?:tab|टैब|ટેબ|ટૅબ)\s*(?:band\s*karo|band\s*kar\s*do|close\s*karo|बंद\s*करो|બંધ\s*કરો)", low):
        mod = "cmd" if is_mac else "ctrl"
        return [{"action": "press", "keys": f"{mod}+w", "label": "close tab", "intent": "act"}]

    # Hinglish / Hindi / Gujarati scroll
    norm = low
    for src, rep in (
        ("स्क्रॉल", "scroll"), ("स्क्रोल", "scroll"), ("સ્ક્રોલ", "scroll"),
        ("नीचे", "down"), ("डाउन", "down"), ("નીચે", "down"), ("neeche", "down"), ("niche", "down"),
        ("ऊपर", "up"), ("उपर", "up"), ("ઉપર", "up"), ("upar", "up"), ("oopar", "up"),
        ("आधा", "half"), ("અડધું", "half"), ("aadha", "half"), ("adha", "half"),
        ("पेज", "page"), ("स्क्रीन", "page"), ("પેજ", "page"), ("સ્ક્રીન", "page"),
        ("थोड़ा", "small"), ("थोड़ा", "small"), ("થોડું", "small"), ("thoda sa", "small"), ("thoda", "small"), ("thora", "small"),
        ("ज्यादा", "large"), ("ज़्यादा", "large"), ("વધારે", "large"), ("zyada", "large"), ("jyada", "large"),
    ):
        norm = norm.replace(src, rep)
    if ("down" in norm or "up" in norm) and ("scroll" in norm or "page" in norm or norm.endswith(("karo", "kar do", "करो", "कर दो", "કરો"))):
        direction = "up" if "up" in norm and "down" not in norm else "down"
        amount = 6 if "half page" in norm else (2 if "small" in norm else (10 if "large" in norm else 4))
        return [{"action": "scroll", "direction": direction, "amount": amount, "label": f"scroll {direction}", "intent": "act"}]

    # Hinglish / Hindi / Gujarati open
    m_open_hi = re.fullmatch(
        r"(?:naye\s+tab\s+(?:mein|me)\s+|नए\s+टैब\s+में\s+|નવા\s+ટેબમાં\s+)?(.{2,80}?)\s+(?:ko\s+|को\s+|ને\s+)?(?:kholo|khol\s+(?:do|de|karo)|open\s+karo|खोलो|खोल\s+(?:दो|दे)|ખોલો)",
        low,
    )
    if m_open_hi:
        tgt = _strip_matching_quotes(m_open_hi.group(1).strip())
        tgt = _ASR_TARGET_FIXES.get(tgt, tgt)
        if tgt and not re.search(r"\b(?:and|then|aur|phir|fir)\b", tgt):
            url = _resolve_web_url(tgt)
            if url:
                return [{"action": "open", "target": url, "label": f"open {tgt}", "intent": "act"}]
            return [{"action": "open", "target": tgt, "label": f"open {tgt}", "intent": "act"}]
    return None
