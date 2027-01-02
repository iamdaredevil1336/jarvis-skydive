import copy
import functools
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()


# ── Reading and writing the file ─────────────────────────────────────────────
# Many threads use this file at once: the interface, the conversation loop,
# plugins polling a server, background tasks. Every setter read the file,
# changed one key and rewrote it IN PLACE, which failed two ways:
#
#   * a reader that arrived mid-write saw half a file, parsed nothing, and
#     treated every setting as unset — wake word off, no key, Gemini mode;
#   * a SETTER that arrived mid-write did the same, then wrote its one key into
#     an otherwise empty dict — erasing every other setting for good.
#
# Writes now go to a temporary file that replaces the real one in a single step,
# so a reader sees the old file or the new one and never half of either, and
# setters in this process take turns.
_lock = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: tuple[str, int, int, dict] | None = None


def _write_config(data: dict) -> None:
    global _CONFIG_CACHE
    ensure_config_dir()
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=4), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, CONFIG_FILE)
            with _CONFIG_CACHE_LOCK:
                _CONFIG_CACHE = None
            return
        except PermissionError:
            # Windows: an antivirus scan or a reader can hold the file for a
            # moment. Worth a short wait, never a lost setting.
            if attempt == 19:
                raise
            time.sleep(0.05)


def _read_for_write() -> dict:
    """The current settings, for a setter to change one of them.

    A file that exists but cannot be parsed is set aside as
    api_keys.json.broken-<time> rather than silently replaced by one key — it
    may be a hand edit with a missing comma, and it still holds the user's key."""
    if not CONFIG_FILE.exists():
        return {}
    last = None
    for _ in range(3):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as e:
            last = e
            time.sleep(0.05)
    backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken-{int(time.time())}")
    try:
        os.replace(CONFIG_FILE, backup)
        print(f"[Config] api_keys.json could not be read ({last}) - kept as {backup.name}")
    except Exception:
        pass
    return {}

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def validate_gemini_api_key(key: str, *, allow_empty: bool = False) -> str | None:
    """Return None when *key* looks like a real Gemini API key, else an error message."""
    k = str(key or "").strip()
    if not k:
        return None if allow_empty else "Please enter your Google Gemini API key."
    if _WIN_DRIVE_RE.match(k) or "\\" in k or "/" in k or "://" in k:
        return (
            "That looks like a file path or URL, not a Gemini API key "
            "(copy the key from https://aistudio.google.com/app/apikey)."
        )
    if any(ch.isspace() for ch in k):
        return "Gemini API keys cannot contain spaces or line breaks."
    if len(k) < 15:
        return "That API key looks too short — check that you copied the full key."
    return None


def has_valid_gemini_key(cfg: dict | None = None) -> bool:
    data = cfg if isinstance(cfg, dict) else load_api_keys()
    key = str(data.get("gemini_api_key") or "").strip()
    return validate_gemini_api_key(key, allow_empty=False) is None


def has_local_pipeline(cfg: dict | None = None) -> bool:
    data = cfg if isinstance(cfg, dict) else load_api_keys()
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return False
    if str(providers.get("mode") or "").lower() != "pipeline":
        return False
    pipe = providers.get("pipeline")
    return isinstance(pipe, dict) and bool(str(pipe.get("llm") or "").strip())


@_locked
def save_api_keys(gemini_api_key: str, backup_api_key: str = "") -> None:
    ensure_config_dir()

    data = _read_for_write()

    primary = (gemini_api_key or "").strip()
    backup = (backup_api_key or "").strip()
    err_p = validate_gemini_api_key(primary, allow_empty=True)
    if err_p:
        raise ValueError(err_p)
    err_b = validate_gemini_api_key(backup, allow_empty=True)
    if err_b:
        raise ValueError(f"Backup key invalid: {err_b}")
    data["gemini_api_key"] = primary
    if primary:
        data.pop("local_only", None)     # a key given is a choice to use Gemini again
    if backup and backup != primary:
        existing = [str(k or "").strip() for k in (data.get("gemini_fallback_keys") or []) if str(k or "").strip()]
        merged = [backup] + [k for k in existing if k not in (backup, primary)]
        data["gemini_fallback_keys"] = merged
    _write_config(data)

def load_api_keys() -> dict:
    global _CONFIG_CACHE
    if not CONFIG_FILE.exists():
        with _CONFIG_CACHE_LOCK:
            _CONFIG_CACHE = None
        return {}
    path_key = str(CONFIG_FILE)
    try:
        st = CONFIG_FILE.stat()
        mtime_ns = int(st.st_mtime_ns)
        fsize = int(st.st_size)
        with _CONFIG_CACHE_LOCK:
            if _CONFIG_CACHE is not None and _CONFIG_CACHE[:3] == (path_key, mtime_ns, fsize):
                return copy.deepcopy(_CONFIG_CACHE[3])
    except OSError:
        mtime_ns = -1
        fsize = -1
    for attempt in range(3):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            parsed = data if isinstance(data, dict) else {}
            if mtime_ns >= 0:
                with _CONFIG_CACHE_LOCK:
                    _CONFIG_CACHE = (path_key, mtime_ns, fsize, copy.deepcopy(parsed))
            return parsed
        except Exception as e:
            if attempt == 2:
                # Plain text: an emoji here raised UnicodeEncodeError on a
                # Windows console, turning a failed read into a crash.
                print(f"[Config] Failed to load api_keys.json: {e}")
                return {}
            time.sleep(0.05)
    return {}

def get_gemini_key() -> str | None:
    return load_api_keys().get("gemini_api_key")


def get_gemini_fallback_keys() -> list[str]:
    """Return optional backup Gemini API keys (excluding empty strings and the primary key)."""
    data = load_api_keys()
    primary = str(data.get("gemini_api_key") or "").strip()
    raw = data.get("gemini_fallback_keys") or []
    out: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        k = str(item or "").strip()
        if k and k != primary and k not in out and validate_gemini_api_key(k, allow_empty=False) is None:
            out.append(k)
    return out


@_locked
def save_gemini_fallback_keys(keys: list[str]) -> None:
    ensure_config_dir()
    data = _read_for_write()
    primary = str(data.get("gemini_api_key") or "").strip()
    cleaned: list[str] = []
    for item in keys or []:
        k = str(item or "").strip()
        if k and k != primary and k not in cleaned:
            err = validate_gemini_api_key(k, allow_empty=False)
            if err:
                raise ValueError(err)
            cleaned.append(k)
    data["gemini_fallback_keys"] = cleaned
    _write_config(data)

def is_configured() -> bool:
    return has_valid_gemini_key()


def get_assistant_name() -> str:
    """Return the configured assistant name, or 'JARVIS' if not set."""
    return load_api_keys().get("assistant_name", "JARVIS") or "JARVIS"


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


@_locked
def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data = _read_for_write()
    data["assistant_name"] = assistant_name.strip() or "JARVIS"
    data["user_name"] = user_name.strip()
    _write_config(data)


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


@_locked
def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data = _read_for_write()
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    _write_config(data)


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey Jarvis')."""
    return load_api_keys().get("wake_word_enabled", False)


@_locked
def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["wake_word_enabled"] = bool(enabled)
    _write_config(data)


def get_clap_wake_enabled() -> bool:
    """Whether double-clap wakes JARVIS while sleeping in wake-word/sleep mode."""
    return bool(load_api_keys().get("clap_wake_enabled", True))


def save_clap_wake_enabled(enabled: bool) -> None:
    _save_flag("clap_wake_enabled", bool(enabled))


def get_full_mic_access() -> bool:
    """Whether JARVIS keeps continuous microphone access anytime not manually muted."""
    return bool(load_api_keys().get("full_mic_access", True))


def save_full_mic_access(enabled: bool) -> None:
    _save_flag("full_mic_access", bool(enabled))


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


SKYDIVE_MODES = ("off", "auto", "guide", "background", "act", "dry_run")


def get_skydive_mode() -> str:
    """Skydive real-time desktop overlay & computer-use mode (defaults to Drive `act`)."""
    mode = str(load_api_keys().get("skydive_mode", "act") or "act").strip().lower()
    return mode if mode in SKYDIVE_MODES else "act"


def save_skydive_mode(mode: str) -> None:
    m = str(mode or "act").strip().lower()
    if m not in SKYDIVE_MODES:
        m = "act"
    _save_flag("skydive_mode", m)


def get_skydive_stream_fps() -> float:
    """Max JPEG screen-stream rate sent to Gemini Live when Skydive is active."""
    try:
        fps = float(load_api_keys().get("skydive_stream_fps", 1.0))
    except (TypeError, ValueError):
        fps = 1.0
    return max(0.2, min(2.0, fps))


def get_skydive_barge_in() -> bool:
    """Allow speaking over JARVIS audio in Skydive mode to interrupt immediately."""
    return bool(load_api_keys().get("skydive_barge_in", True))


def save_skydive_barge_in(enabled: bool) -> None:
    _save_flag("skydive_barge_in", bool(enabled))


DEFAULT_SKYDIVE_PLANNER_MODEL = "gemini-3.5-flash-lite"


def get_skydive_planner_model() -> str:
    """Fast vision model id (or ``prov:<id>``) used by Skydive's streaming planner."""
    val = str(load_api_keys().get("skydive_planner_model", DEFAULT_SKYDIVE_PLANNER_MODEL) or "").strip()
    return val or DEFAULT_SKYDIVE_PLANNER_MODEL


def save_skydive_planner_model(model: str) -> None:
    m = str(model or "").strip() or DEFAULT_SKYDIVE_PLANNER_MODEL
    _save_flag("skydive_planner_model", m)


SKYDIVE_SPEEDS = ("deliberate", "balanced", "fast")

SKYDIVE_SPEED_PROFILES: dict[str, dict[str, float | int]] = {
    "deliberate": {
        "cursor_fly_ms": 420,
        "pre_action_delay_s": 0.35,
        "drag_duration_s": 0.75,
        "settle_s": 0.25,
    },
    "balanced": {
        "cursor_fly_ms": 220,
        "pre_action_delay_s": 0.10,
        "drag_duration_s": 0.40,
        "settle_s": 0.10,
    },
    "fast": {
        "cursor_fly_ms": 90,
        "pre_action_delay_s": 0.02,
        "drag_duration_s": 0.18,
        "settle_s": 0.04,
    },
}


def get_skydive_speed() -> str:
    """Action speed preset: 'deliberate', 'balanced' (default), or 'fast'."""
    val = str(load_api_keys().get("skydive_speed", "balanced") or "balanced").strip().lower()
    return val if val in SKYDIVE_SPEEDS else "balanced"


def save_skydive_speed(speed: str) -> None:
    s = str(speed or "balanced").strip().lower()
    if s not in SKYDIVE_SPEEDS:
        s = "balanced"
    _save_flag("skydive_speed", s)


def get_skydive_custom_instructions() -> str:
    """Session-wide user instructions applied to every Skydive & assistant turn."""
    val = str(load_api_keys().get("skydive_custom_instructions", "") or "").strip()
    return val[:2000]


def save_skydive_custom_instructions(instructions: str) -> None:
    clean = str(instructions or "").strip()[:2000]
    _save_flag("skydive_custom_instructions", clean)


HUD_STYLES = ("face", "custom", "core")


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the animated head, a custom face, or the reactor core."""
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


def get_custom_face_path() -> str:
    """Optional user-selected custom face image (.png/.jpg/.webp/.gif) or 3D .obj path."""
    return str(load_api_keys().get("custom_face_path", "") or "").strip()


def save_custom_face_path(path: str) -> None:
    _save_flag("custom_face_path", str(path or "").strip())


def get_ui_scale() -> float:
    """How much larger than designed the whole interface is drawn, or 0 for
    'work it out from the screen'.

    Read once, before the window exists — Qt only takes a scale factor at
    start-up, so a change here applies on the next launch."""
    try:
        v = float(load_api_keys().get("ui_scale", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(v, 3.0) if v >= 0.5 else 0.0


def save_ui_scale(scale: float) -> None:
    _save_flag("ui_scale", float(scale or 0))


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 1150, 700, 3000),
        "prefix_ms":  _int("prefix_ms", 220, 0, 1000),
        # "low"/"default" avoids cutting the user off mid-sentence or interrupting on noise.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "default")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "low")).lower(),
    }


@_locked
def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data = _read_for_write()
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    _write_config(data)


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


@_locked
def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data = _read_for_write()
    data[key] = bool(value) if isinstance(value, bool) else value
    _write_config(data)


def get_brief_enabled() -> bool:
    return bool(load_api_keys().get("morning_brief_enabled", False))


@_locked
def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["morning_brief_enabled"] = bool(enabled)
    _write_config(data)


def get_preferred_browser() -> str:
    val = str(load_api_keys().get("preferred_browser", "chrome") or "").strip().lower()
    return val or "chrome"


@_locked
def save_preferred_browser(browser: str) -> None:
    b = str(browser or "chrome").strip().lower() or "chrome"
    _save_flag("preferred_browser", b)


def get_chrome_cdp_auto_attach() -> bool:
    """Only attach Playwright CDP automatically when explicitly enabled by the user."""
    return bool(load_api_keys().get("chrome_cdp_auto_attach", False))


def save_chrome_cdp_auto_attach(enabled: bool) -> None:
    _save_flag("chrome_cdp_auto_attach", bool(enabled))


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

@_locked
def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data = _read_for_write()
    data.update(fields)
    _write_config(data)


def update_config(**fields) -> None:
    """Set one or more top-level settings, leaving every other one as it is.
    For code outside this file that used to rewrite api_keys.json itself."""
    _patch_config(**fields)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


@_locked
def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data = _read_for_write()
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    _write_config(data)


@_locked
def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    _write_config(data)

# ── Providers: local STT/LLM/TTS and non-Gemini APIs ─────────────────────────
# Stored here rather than in a file of their own, for the same reason plugin
# settings are: one config to back up, one already in .gitignore, one place a
# user knows to look.
#
# The important property is what happens when nobody has configured anything.
# `get_provider_mode()` returns "gemini" on a config that has never heard of
# providers, and every caller checks that BEFORE importing the providers
# package — so an ordinary install never executes a line of it. This is the
# whole basis of the claim that the folder costs nothing when unused.
PROVIDER_MODE_GEMINI = "gemini"      # the conversation runs on the Live API
PROVIDER_MODE_PIPELINE = "pipeline"  # STT -> LLM -> TTS, assembled from providers


def _upgrade_ids(block: dict) -> dict:
    """Give every catalog service its own id and its own stored settings.

    One provider serves Ollama, OpenAI, MiniMax and a dozen more, and they used
    to share ONE block of settings under "openai_compat" — so the fallback and
    ② THINKING could not be two different services, picking one overwrote the
    other's address, and an API key typed for MiniMax was sent to OpenAI after
    a switch. Each service is now "<provider>@<entry>", e.g.
    "openai_compat@minimax", with settings of its own.

    An older config is converted as it is read, not by a migration step: the
    shared block moves to the service its "catalog" key names (its key belonged
    to that service and nothing else), and every reference to it follows.
    Writing the providers block back persists it; until then nothing on disk
    changes."""
    creds = block.get("creds")
    if not isinstance(creds, dict):
        return block
    creds = dict(creds)
    moved: dict = {}
    for pid, cfg in list(creds.items()):
        if "@" in pid or not isinstance(cfg, dict):
            continue
        eid = str(cfg.get("catalog") or "").strip()
        if not eid:
            continue
        new = f"{pid}@{eid}"
        creds.setdefault(new, dict(cfg))
        del creds[pid]
        moved[pid] = new
    if not moved:
        return block
    block = dict(block)
    block["creds"] = creds
    pipe = block.get("pipeline")
    if isinstance(pipe, dict):
        block["pipeline"] = {k: moved.get(v, v) for k, v in pipe.items()}
    for key in ("sidecar", "coding"):
        if block.get(key) in moved:
            block[key] = moved[block[key]]
    return block


def get_providers() -> dict:
    """The whole providers block, or an empty dict."""
    val = load_api_keys().get("providers")
    return _upgrade_ids(dict(val)) if isinstance(val, dict) else {}


def get_provider_mode() -> str:
    """Which engine holds the conversation. Defaults to Gemini Live."""
    mode = str(get_providers().get("mode", "") or "").strip().lower()
    return mode if mode in (PROVIDER_MODE_GEMINI, PROVIDER_MODE_PIPELINE) \
        else PROVIDER_MODE_GEMINI


def get_provider_config(provider_id: str) -> dict:
    """Stored settings for one provider — address, model, key, limits."""
    creds = get_providers().get("creds")
    val = creds.get(provider_id) if isinstance(creds, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_pipeline() -> dict:
    """Which provider fills each slot of the pipeline engine."""
    val = get_providers().get("pipeline")
    return dict(val) if isinstance(val, dict) else {}


def get_sidecar_provider() -> str:
    """The provider id used for one-shot calls when Gemini cannot answer them,
    or '' for none.

    Separate from the conversation on purpose: these are different jobs with
    different failure modes. Gemini's Live quota and its text quota are separate
    pools, and on the free tier it is the text pool that runs out first — which
    kills document reading, screen reasoning and code generation while the
    conversation carries on. Being able to point only those at another model,
    without changing the voice at all, is the cheapest useful thing this whole
    folder does.
    """
    return str(get_providers().get("sidecar", "") or "").strip()


def _read_providers_for_write() -> dict:
    p = _read_for_write().get("providers")
    return _upgrade_ids(dict(p)) if isinstance(p, dict) else {}


@_locked
def _patch_providers(**fields) -> None:
    p = _read_providers_for_write()
    p.update(fields)
    _patch_config(providers=p)


def save_provider_mode(mode: str) -> None:
    mode = (mode or "").strip().lower()
    _patch_providers(mode=mode if mode in (PROVIDER_MODE_GEMINI,
                                           PROVIDER_MODE_PIPELINE)
                     else PROVIDER_MODE_GEMINI)


@_locked
def save_provider_config(provider_id: str, values: dict) -> None:
    """Merge settings for one provider. Only the given keys are touched, so the
    panel can save one field without reading and rewriting the rest."""
    p = _read_providers_for_write()
    creds = p.get("creds")
    if not isinstance(creds, dict):
        creds = {}
    else:
        creds = dict(creds)
    cur = creds.get(provider_id)
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    creds[provider_id] = cur
    p["creds"] = creds
    _patch_config(providers=p)


@_locked
def save_pipeline(stt: str = None, llm: str = None, tts: str = None) -> None:
    """Set one or more pipeline slots. `None` leaves a slot alone; '' clears it."""
    p = _read_providers_for_write()
    pipe = p.get("pipeline")
    pipe = dict(pipe) if isinstance(pipe, dict) else {}
    for slot, value in (("stt", stt), ("llm", llm), ("tts", tts)):
        if value is not None:
            pipe[slot] = str(value).strip()
    p["pipeline"] = pipe
    _patch_config(providers=p)


def save_sidecar_provider(provider_id: str) -> None:
    _patch_providers(sidecar=(provider_id or "").strip())


def get_coding_provider() -> str:
    """The service dev_agent writes code with, or '' to use whatever answers
    background requests.

    Its own setting because coding is the one background job where the model
    matters most and the request is longest — somebody may well want a strong
    coding model there and something cheap and fast for reading the screen."""
    return str(get_providers().get("coding", "") or "").strip()


def save_coding_provider(provider_id: str) -> None:
    _patch_providers(coding=(provider_id or "").strip())


def get_sidecar_first() -> bool:
    """Whether the side-call provider is tried BEFORE Gemini rather than after.

    Off by default: measured in core/gemini.py, the Gemini rungs answer a short
    request in well under a second, and a local model on ordinary hardware does
    not. On means something specific — 'I would rather this stayed on my
    machine, and I accept it being slower' — so it is a choice someone makes,
    never a default they inherit.
    """
    return bool(get_providers().get("sidecar_first", False))


def save_sidecar_first(enabled: bool) -> None:
    _patch_providers(sidecar_first=bool(enabled))


@_locked
def save_providers(mode: str = None, pipeline: dict = None, creds: dict = None,
                   sidecar: str = None, sidecar_first: bool = None,
                   coding: str = None) -> None:
    """Write the whole providers block in ONE file write.

    The settings panel used to call five setters in a row — one per provider's
    credentials, then the mode, then the pipeline, then the two side-call
    keys — and every one of them was a separate read-modify-write of
    api_keys.json. Five reads and five writes of the same file, in sequence,
    while the panel's own APPLY was already triggering a reconnect that makes
    main.py write to it too. Any interleaving loses whichever key was written
    first, and the one people noticed was the mode: set MY OWN SETUP, save,
    reopen, and it says Gemini again.

    `None` leaves a section alone; `creds` is merged per provider so a panel
    that only edited one does not have to send the others.
    """
    ensure_config_dir()
    data = _read_for_write()

    block = data.get("providers")
    block = _upgrade_ids(dict(block)) if isinstance(block, dict) else {}

    if mode is not None:
        m = str(mode).strip().lower()
        block["mode"] = m if m in (PROVIDER_MODE_GEMINI,
                                   PROVIDER_MODE_PIPELINE) else PROVIDER_MODE_GEMINI
    if pipeline is not None:
        current = block.get("pipeline")
        current = dict(current) if isinstance(current, dict) else {}
        current.update({k: str(v or "").strip() for k, v in pipeline.items()})
        block["pipeline"] = current
    if creds is not None:
        store = block.get("creds")
        store = dict(store) if isinstance(store, dict) else {}
        for pid, values in (creds or {}).items():
            one = store.get(pid)
            one = dict(one) if isinstance(one, dict) else {}
            one.update(values or {})
            store[pid] = one
        block["creds"] = store
    if sidecar is not None:
        block["sidecar"] = str(sidecar or "").strip()
    if sidecar_first is not None:
        block["sidecar_first"] = bool(sidecar_first)
    if coding is not None:
        block["coding"] = str(coding or "").strip()

    data["providers"] = block
    _write_config(data)
