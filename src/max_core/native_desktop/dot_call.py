"""Local turn detection for the native Dot call, without network or audio retention."""

from dataclasses import dataclass
from typing import Literal

CallDecision = Literal["wait", "transcribe", "idle"]


@dataclass(slots=True)
class DotCallGate:
    """Use fresh audio levels to end an utterance, or stop an idle microphone."""

    started: float
    last_loud: float | None = None
    frames: int = 0
    last_position: int = 0
    max_seconds: float = 12

    def poll(self, now: float, position: int, rms: float) -> CallDecision:
        if position > self.last_position:
            self.last_position = position
            if rms >= 0.016:
                self.frames += 1
                self.last_loud = now
        if self.frames >= 2 and self.last_loud is not None:
            if now - self.last_loud >= 0.8 or now - self.started >= self.max_seconds:
                return "transcribe"
        if now - self.started >= self.max_seconds:
            return "idle"
        return "wait"


@dataclass(slots=True)
class HeadsetInterruptGate:
    """Detect sustained sound on an owner-selected headset, not speaker echo cancellation."""

    position: int = 0
    consecutive: int = 0

    def observe(self, position: int, rms: float) -> bool:
        if position <= self.position:
            self.consecutive = 0
            return False
        self.position = position
        self.consecutive = self.consecutive + 1 if rms >= 0.025 else 0
        return self.consecutive >= 3
