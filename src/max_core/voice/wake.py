"""Hands-free "Max" wake word: pure logic plus a local transcriber.

Audio never leaves the PC. A simple energy detector cuts the microphone stream
into utterances at pauses; only short utterances are transcribed locally (with
faster-whisper) to look for the wake word. After "Max", the next utterance is
the command, ended automatically by silence.
"""

from __future__ import annotations

import array
import io
import math
import re
import threading
from collections import deque
from collections.abc import Mapping
from typing import Any

RATE = 16_000
FRAME = 480  # 30 ms at 16 kHz
_BYTES_PER_FRAME = FRAME * 2

# How Whisper tends to hear "Max". Kept tight to avoid false wakes.
_NAME = r"(?:max|maxx|macs|mac's|maks|mags)"
_WAKE = re.compile(
    r"^\W*(?:(?:hey|hi|hello|ok|okay|yo|oi|wake up)[\s,]+)?" + _NAME + r"\b"
    r"(?:[\s,.!?-]+(?:wake up|are you there|you there))?[\s,.!?-]*(?P<rest>.*)$",
    re.I | re.S,
)
_FILLER_ONLY = re.compile(r"^\W*(?:please|now|uh|um)?\W*$", re.I)


def match_wake(transcript: str) -> tuple[bool, str]:
    """(True, command) when the utterance starts with the wake word."""
    match = _WAKE.match(transcript or "")
    if not match:
        return False, ""
    rest = match.group("rest").strip()
    if _FILLER_ONLY.match(rest):
        rest = ""
    return True, rest.rstrip(" .")


def wake_enabled(env: Mapping[str, str]) -> bool:
    return env.get("MAX_WAKE_WORD", "on").strip().lower() not in {"off", "no", "0", "false"}


def _rms(frame: bytes) -> float:
    samples = array.array("h", frame)
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


class Segmenter:
    """Cuts 16 kHz mono PCM16 into utterances using an adaptive energy gate."""

    def __init__(
        self,
        *,
        min_rms: float = 350.0,
        ratio: float = 3.0,
        end_silence_s: float = 0.8,
        max_s: float = 15.0,
        min_s: float = 0.25,
        pre_roll_s: float = 0.3,
    ) -> None:
        self.min_rms, self.ratio = min_rms, ratio
        self.end_silence = max(1, int(end_silence_s * RATE / FRAME))
        self.max_frames = int(max_s * RATE / FRAME)
        self.min_frames = max(1, int(min_s * RATE / FRAME))
        self._pre: deque[bytes] = deque(maxlen=max(1, int(pre_roll_s * RATE / FRAME)))
        self._noise = min_rms / ratio
        self._pending = b""
        self._speech: list[bytes] = []
        self._voiced = 0
        self._silent = 0

    @property
    def in_speech(self) -> bool:
        return bool(self._speech)

    def set_end_silence(self, seconds: float) -> None:
        self.end_silence = max(1, int(seconds * RATE / FRAME))

    def reset(self) -> None:
        self._pending, self._speech, self._voiced, self._silent = b"", [], 0, 0
        self._pre.clear()

    def feed(self, pcm: bytes) -> list[bytes]:
        done: list[bytes] = []
        data = self._pending + pcm
        usable = len(data) - len(data) % _BYTES_PER_FRAME
        self._pending = data[usable:]
        for start in range(0, usable, _BYTES_PER_FRAME):
            frame = data[start : start + _BYTES_PER_FRAME]
            level = _rms(frame)
            loud = level > max(self.min_rms, self._noise * self.ratio)
            if not self._speech:
                if loud:
                    self._speech = [*self._pre, frame]
                    self._voiced, self._silent = 1, 0
                else:
                    # Track background noise slowly so a fan or TV raises the gate.
                    self._noise = 0.95 * self._noise + 0.05 * level
                    self._pre.append(frame)
                continue
            self._speech.append(frame)
            if loud:
                self._voiced += 1
                self._silent = 0
            else:
                self._silent += 1
            if self._silent >= self.end_silence or len(self._speech) >= self.max_frames:
                if self._voiced >= self.min_frames:
                    done.append(b"".join(self._speech))
                self._speech, self._voiced, self._silent = [], 0, 0
                self._pre.clear()
        return done


def to_mono16k(pcm: bytes, rate: int, channels: int, sample_format: str = "int16") -> bytes:
    """Convert captured audio (int16 or float32, any rate/channels) to 16 kHz mono int16."""
    if sample_format == "float32":
        floats = array.array("f", pcm[: len(pcm) - len(pcm) % 4])
        samples = array.array("h", (max(-32768, min(32767, int(f * 32767))) for f in floats))
    else:
        samples = array.array("h", pcm[: len(pcm) - len(pcm) % 2])
    if channels > 1:
        samples = array.array(
            "h",
            (
                sum(samples[i : i + channels]) // channels
                for i in range(0, len(samples) - channels + 1, channels)
            ),
        )
    if rate != RATE and samples:
        step = rate / RATE
        count = int(len(samples) / step)
        samples = array.array("h", (samples[int(i * step)] for i in range(count)))
    return samples.tobytes()


def _wav(pcm: bytes) -> bytes:
    import wave

    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(pcm)
    return out.getvalue()


class LocalTranscriber:
    """faster-whisper on the CPU. The model downloads once, then works offline."""

    def __init__(self, model: str = "base.en") -> None:
        self.model_name = model
        self._model: object | None = None
        self._lock = threading.Lock()

    @staticmethod
    def installed() -> bool:
        import importlib.util

        return importlib.util.find_spec("faster_whisper") is not None

    def transcribe(self, pcm: bytes, *, hint: str = "Max") -> str:
        import importlib

        whisper: Any = importlib.import_module("faster_whisper")  # optional: .[wake]

        with self._lock:
            if self._model is None:
                self._model = whisper.WhisperModel(
                    self.model_name, device="cpu", compute_type="int8"
                )
            model: object = self._model
            segments, _ = model.transcribe(  # type: ignore[attr-defined]
                io.BytesIO(_wav(pcm)),
                language="en",
                beam_size=1,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt=hint,
            )
            return " ".join(seg.text.strip() for seg in segments).strip()


__all__ = [
    "FRAME",
    "RATE",
    "LocalTranscriber",
    "Segmenter",
    "match_wake",
    "to_mono16k",
    "wake_enabled",
]
