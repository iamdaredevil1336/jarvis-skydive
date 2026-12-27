"""
Local wake-word detection for JARVIS ("Hey Jarvis").

Design goals:
  • ZERO cost when the feature is off — openwakeword is imported ONLY inside
    start()/install helpers, never at module load. If the user never enables
    wake word, none of this touches the app.
  • ZERO latency on the audio path — the microphone callback only ever does a
    cheap, non-blocking queue push (feed()); the actual model inference runs in
    this module's own background thread, so the real-time audio thread and the
    Gemini stream are never slowed.
  • Fully local & offline — audio fed here never leaves the machine; there is no
    network call except the one-time model download the user triggers from the UI.

openwakeword ships small ONNX models (a few MB each) and runs comfortably on a
CPU. The pretrained wake phrase used here is "Hey Jarvis".
"""
from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

# Pretrained openwakeword model that listens for "Hey Jarvis".
WAKE_MODEL = "hey_jarvis"
# Score in [0,1]; above this counts as a detection. Tunable per environment.
DEFAULT_THRESHOLD = 0.5
# Mic frames arrive at 16 kHz int16; this is just the detector's input rate.
SAMPLE_RATE = 16000
_IMPORT_LOCK = threading.Lock()


def is_installed() -> bool:
    """True if the openwakeword package is importable (no model check)."""
    try:
        import importlib.util
        return importlib.util.find_spec("openwakeword") is not None
    except Exception:
        return False


def is_ready() -> bool:
    """True if openwakeword is installed AND its model files are present on disk.

    This is a cheap, DETERMINISTIC file-existence check. It deliberately does NOT
    construct a Model to probe readiness — doing that is slow and, worse, can clash
    with the detector's own Model when it's already running, which intermittently
    returned False and made the UI flicker to 'not downloaded'. Never raises.
    """
    if not is_installed():
        return False
    try:
        import importlib.util
        spec = importlib.util.find_spec("openwakeword")
        if spec is None:
            return False
        locs = list(getattr(spec, "submodule_search_locations", None) or [])
        pkg_dir = Path(locs[0]) if locs else (Path(spec.origin).resolve().parent if spec.origin else None)
        if pkg_dir is None:
            return False
        models_dir = pkg_dir / "resources" / "models"
        if not models_dir.is_dir():
            return False
        has_wake = (any(models_dir.glob(f"{WAKE_MODEL}*.onnx"))
                    or any(models_dir.glob(f"{WAKE_MODEL}*.tflite")))
        has_mel = (any(models_dir.glob("melspectrogram*.onnx"))
                   or any(models_dir.glob("melspectrogram*.tflite")))
        has_emb = (any(models_dir.glob("embedding_model*.onnx"))
                   or any(models_dir.glob("embedding_model*.tflite")))
        return bool(has_wake and has_mel and has_emb)
    except Exception:
        return False


def install_and_download(logger: Callable[[str], None] = print,
                         notify: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """
    One-click setup for the UI button: pip-install openwakeword if missing, then
    download the wake model. Returns (ok, message). Never raises — every failure
    is reported through the returned message and the logger.
    """
    _tell = notify or (lambda _msg: None)
    try:
        if not is_installed():
            logger("Wake word: installing openwakeword (one-time)…")
            _tell("Wake word: installing openwakeword (one-time)…")
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "openwakeword"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
                return False, f"pip install failed: {tail[0][:160]}"
        # Download the pretrained melspectrogram/embedding + wake models.
        logger("Wake word: downloading models…")
        _tell("Wake word: downloading models…")
        try:
            with _IMPORT_LOCK:
                import openwakeword  # noqa: F401
                import openwakeword.utils as _u
            try:
                _u.download_models([WAKE_MODEL])
            except TypeError:
                _u.download_models()   # older signature downloads the default set
        except Exception as e:
            return False, f"model download failed: {e}"

        if not is_ready():
            return False, "installed, but the wake model could not be loaded."
        logger("Wake word: ready.")
        return True, "Wake word installed and ready."
    except Exception as e:
        return False, f"setup error: {e}"


class WakeWordDetector:
    """
    Runs the wake model in a dedicated thread. The mic thread calls feed() with
    raw int16 frames; detections invoke on_detect() (called from this thread —
    the callback must marshal to whatever loop/UI it needs).
    """

    def __init__(self, on_detect: Callable[[], None],
                 threshold: float = DEFAULT_THRESHOLD,
                 logger: Callable[[str], None] = print,
                 notify: Callable[[str], None] | None = None):
        self._on_detect = on_detect
        self._threshold = threshold
        self._logger    = logger
        # See PluginRegistry: `logger` is the console and gets everything,
        # `notify` is the activity log and gets only what the user must act on.
        self._notify    = notify or (lambda _msg: None)
        self._queue: queue.Queue = queue.Queue(maxsize=50)
        self._thread: threading.Thread | None = None
        self._running = False
        self._model = None
        self._ready = False
        self._reset_pending = False

    def start(self) -> bool:
        """Load the model and spawn the inference thread. Returns True on success.
        Safe to call again — a no-op if already running. Never raises."""
        if self._running:
            return True
        try:
            with _IMPORT_LOCK:
                import openwakeword  # noqa: F401
                import openwakeword.utils  # noqa: F401
                from openwakeword.model import Model
            self._model = Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
        except Exception as e:
            self._logger(f"Wake word: could not load model — {e}")
            self._notify("Wake word unavailable — use the WAKE NOW button.")
            self._model = None
            return False
        self._running = True
        self._ready = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="WakeWordThread")
        self._thread.start()
        self._logger("Wake word: listening for 'Hey Jarvis'.")
        return True

    def stop(self) -> None:
        self._running = False
        # unblock the thread if it's waiting on the queue
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        self._model = None
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    def reset(self) -> None:
        """Forget what was heard so far — call it when the assistant goes to sleep.
        Done on the detector's own thread, which is the only one that touches
        the model."""
        self._reset_pending = True

    def _reset_model(self) -> None:
        # The model keeps its recent audio features and scores. Left alone, one
        # "Hey Jarvis" fired a dozen times in a row (measured: 12), and audio
        # from before the assistant woke was still in there when it went back
        # to sleep — so it could wake again on words said minutes earlier.
        try:
            self._model.reset()
        except Exception:
            pass

    def feed(self, frame_int16) -> None:
        """Called from the mic callback (real-time thread). Must stay cheap and
        never block — the frame is copied and dropped if the queue is backed up."""
        if not self._running:
            return
        try:
            # frame_int16 is a numpy int16 array (possibly 2-D mono) — flatten to 1-D
            data = frame_int16[:, 0].copy() if getattr(frame_int16, "ndim", 1) > 1 else frame_int16.copy()
            self._queue.put_nowait(data)
        except queue.Full:
            pass
        except Exception:
            pass

    def _loop(self) -> None:
        import numpy as np
        while self._running:
            try:
                frame = self._queue.get()
                if frame is None or not self._running:
                    break
                if self._reset_pending:
                    self._reset_pending = False
                    self._reset_model()
                scores = self._model.predict(np.asarray(frame, dtype=np.int16))
                score = 0.0
                if isinstance(scores, dict):
                    # match the jarvis model regardless of exact key suffix
                    for k, v in scores.items():
                        if "jarvis" in k.lower():
                            score = max(score, float(v))
                    if score == 0.0 and scores:
                        score = max(float(v) for v in scores.values())
                if score >= self._threshold:
                    # drain any backlog and clear the model, so one utterance is one wake
                    self._drain()
                    self._reset_model()
                    try:
                        self._on_detect()
                    except Exception as e:
                        self._logger(f"Wake word: on_detect error — {e}")
            except Exception as e:
                self._logger(f"Wake word: inference error — {e}")

    def _drain(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except Exception:
            pass


class ClapDetector:
    """Offline pure-NumPy double-clap detector for hands-free waking.

    Designed for real-time 16 kHz mono int16 mic chunks (`CHUNK_SIZE = 1024`).
    Detects two impulsive, broadband high-frequency hand-clap bursts separated
    by `min_gap_s..max_gap_s` seconds while rejecting steady tones, background
    fan noise, music chords, single bumps, and sustained speech.
    """

    def __init__(
        self,
        on_detect: Callable[[], None],
        *,
        sample_rate: int = SAMPLE_RATE,
        min_peak: float = 0.14,
        crest_threshold: float = 2.8,
        ambient_ratio: float = 4.2,
        hf_ratio_min: float = 0.35,
        min_gap_s: float = 0.12,
        max_gap_s: float = 0.85,
        cooldown_s: float = 1.5,
        logger: Callable[[str], None] = print,
    ):
        self._on_detect = on_detect
        self._sample_rate = max(8000, int(sample_rate))
        self._min_peak = float(min_peak)
        self._crest_threshold = float(crest_threshold)
        self._ambient_ratio = float(ambient_ratio)
        self._hf_ratio_min = float(hf_ratio_min)
        self._min_gap_s = float(min_gap_s)
        self._max_gap_s = float(max_gap_s)
        self._cooldown_s = float(cooldown_s)
        self._logger = logger

        self._lock = threading.Lock()
        self._ambient_rms = 0.01
        self._sample_pos = 0
        self._first_clap_t: float | None = None
        self._last_spike_t: float = -10.0
        self._cooldown_until: float = -10.0
        self._sustained_loud = 0

    def reset(self) -> None:
        """Clear pending clap state and reset post-wake cooldown safely."""
        with self._lock:
            self._first_clap_t = None
            self._last_spike_t = -10.0
            self._sustained_loud = 0
            self._cooldown_until = (self._sample_pos / float(self._sample_rate)) + 0.35

    def _analyze_window(self, w) -> bool:
        """Evaluate a 1-D float32 [-1.0, 1.0] block; return True if double-clap completes."""
        import numpy as np

        n = len(w)
        if n < 32:
            return False

        self._sample_pos += n
        t = self._sample_pos / float(self._sample_rate)
        if t < self._cooldown_until:
            return False

        rms = float(np.sqrt(np.mean(w * w)))
        peak = float(np.max(np.abs(w)))
        crest = peak / max(rms, 1e-5)
        diff_rms = float(np.sqrt(np.mean(np.diff(w) ** 2)))
        hf_ratio = diff_rms / max(rms, 1e-5)

        ambient_gate = max(self._min_peak, self._ambient_rms * self._ambient_ratio)
        is_clap = (
            peak >= ambient_gate
            and crest >= self._crest_threshold
            and hf_ratio >= self._hf_ratio_min
        )

        # Invalidate a candidate first clap if loud audio stays sustained across
        # multiple consecutive blocks (speech/music/laughter rather than a crisp clap).
        sustained_gate = max(0.08, self._ambient_rms * 3.0)
        if (not is_clap) and rms >= sustained_gate:
            self._sustained_loud += 1
            if self._sustained_loud >= 2:
                self._first_clap_t = None
        else:
            self._sustained_loud = 0

        if not is_clap:
            alpha = 0.08 if rms > self._ambient_rms else 0.12
            self._ambient_rms = (1.0 - alpha) * self._ambient_rms + alpha * rms
            if self._first_clap_t is not None and (t - self._first_clap_t) > self._max_gap_s:
                self._first_clap_t = None
            return False

        # Refractory window ignores echoes/reverb tails of the same clap.
        if (t - self._last_spike_t) < self._min_gap_s:
            return False
        self._last_spike_t = t

        if self._first_clap_t is None:
            self._first_clap_t = t
            return False

        gap = t - self._first_clap_t
        if self._min_gap_s <= gap <= self._max_gap_s:
            self._first_clap_t = None
            self._cooldown_until = t + self._cooldown_s
            return True

        # Gap was outside window (expired) — treat this clap as the new first clap.
        self._first_clap_t = t
        return False

    def feed(self, frame_int16) -> bool:
        """Process a 16 kHz PCM int16 block; invokes `on_detect` on double-clap."""
        try:
            import numpy as np
            arr = np.asarray(frame_int16)
            if arr.ndim > 1:
                arr = arr[:, 0]
            w_all = arr.astype(np.float32, copy=False) / 32768.0
        except Exception:
            return False

        triggered = False
        # Process large buffers in ~64 ms chunks so sample clock advances cleanly.
        step = max(256, int(round(self._sample_rate * 0.064)))
        with self._lock:
            for start in range(0, len(w_all), step):
                if self._analyze_window(w_all[start : start + step]):
                    triggered = True
                    break

        if triggered:
            try:
                self._logger("Double-clap detected.")
                self._on_detect()
            except Exception as exc:
                self._logger(f"Clap wake: on_detect error — {exc}")
        return triggered
