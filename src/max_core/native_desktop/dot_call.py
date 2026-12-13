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

    def poll(self, now: float, position: int, rms: float) -> CallDecision:
        if position > self.last_position:
            self.last_position = position
            if rms >= 0.016:
                self.frames += 1
                self.last_loud = now
        if self.frames >= 2 and self.last_loud is not None:
            if now - self.last_loud >= 0.8 or now - self.started >= 12:
                return "transcribe"
        if now - self.started >= 12:
            return "idle"
        return "wait"
