# mypy: ignore-errors
"""Always-on microphone for the "Max" wake word (Qt side).

Captures the default microphone with QAudioSource, cuts it into utterances at
pauses, and transcribes them locally on a worker thread. Emits:

* ``heard("wake", command)``: "Max" was heard; ``command`` is any words said
  after it in the same breath ("Max, open YouTube" -> "open YouTube").
* ``heard("command", text)``: the utterance after a wake or Space.
* ``heard("timeout", "")``: no command followed a wake.

Audio is never written to disk or sent anywhere.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from max_core.voice.wake import RATE, LocalTranscriber, Segmenter, match_wake, to_mono16k

log = logging.getLogger(__name__)

WAKE_CHECK_SECONDS = 3.0  # only the start of an utterance is checked for "Max"
COMMAND_WAIT_SECONDS = 8.0


class WakeListener(QObject):
    heard = Signal(str, str)

    def __init__(
        self,
        transcriber: Any,
        *,
        muted: Callable[[], bool] = lambda: False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._transcriber = transcriber
        self._muted = muted
        self._segmenter = Segmenter()
        self._mode = "wake"
        self._wait_ticks = 0
        self._source: Any = None
        self._device_io: Any = None
        self._format: tuple[int, int, str] = (RATE, 1, "int16")
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        self._jobs: queue.SimpleQueue[tuple[str, bytes] | None] = queue.SimpleQueue()
        self._worker: threading.Thread | None = None
        self.enabled = False

    # --- control -------------------------------------------------------------
    def start(self) -> bool:
        if self.enabled:
            return True
        try:
            if not self._open_microphone():
                return False
        except Exception:
            log.warning("wake word: microphone unavailable", exc_info=True)
            return False
        self._worker = threading.Thread(target=self._work, name="max-wake", daemon=True)
        self._worker.start()
        self._timer.start()
        self.enabled = True
        return True

    def stop(self) -> None:
        self._timer.stop()
        if self._source is not None:
            try:
                self._source.stop()
            except Exception:
                pass
        self._source = self._device_io = None
        if self._worker is not None:
            self._jobs.put(None)
            self._worker = None
        self.enabled = False

    def listen_for_command(self) -> None:
        """Take the next utterance as a command (after a wake, or on Space)."""
        self._mode = "command"
        self._wait_ticks = 0
        self._segmenter.reset()
        self._segmenter.set_end_silence(1.1)

    @property
    def awaiting_command(self) -> bool:
        return self._mode == "command"

    def _back_to_wake(self) -> None:
        self._mode = "wake"
        self._segmenter.set_end_silence(0.8)

    # --- audio -----------------------------------------------------------------
    def _open_microphone(self) -> bool:
        import importlib

        # Loaded lazily: QtMultimedia ships with the full PySide6 desktop install.
        multimedia: Any = importlib.import_module("PySide6.QtMultimedia")
        QAudioFormat = multimedia.QAudioFormat  # noqa: N806
        QAudioSource = multimedia.QAudioSource  # noqa: N806
        QMediaDevices = multimedia.QMediaDevices  # noqa: N806

        device = QMediaDevices.defaultAudioInput()
        if device.isNull():
            return False
        fmt = QAudioFormat()
        fmt.setSampleRate(RATE)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        if not device.isFormatSupported(fmt):
            fmt = device.preferredFormat()
        kind = "float32" if fmt.sampleFormat() == QAudioFormat.SampleFormat.Float else "int16"
        if fmt.sampleFormat() not in (
            QAudioFormat.SampleFormat.Int16,
            QAudioFormat.SampleFormat.Float,
        ):
            return False
        self._format = (fmt.sampleRate(), fmt.channelCount(), kind)
        self._source = QAudioSource(device, fmt, self)
        self._device_io = self._source.start()
        return self._device_io is not None

    def _tick(self) -> None:
        if self._device_io is None:
            return
        raw = bytes(self._device_io.readAll().data())
        if self._muted():
            # MAX is talking or busy: never hear herself, never queue stale speech.
            self._segmenter.reset()
            return
        if self._mode == "command" and not self._segmenter.in_speech:
            self._wait_ticks += 1
            if self._wait_ticks * 0.05 >= COMMAND_WAIT_SECONDS:
                self._back_to_wake()
                self.heard.emit("timeout", "")
                return
        if not raw:
            return
        rate, channels, kind = self._format
        for utterance in self._segmenter.feed(to_mono16k(raw, rate, channels, kind)):
            mode = self._mode
            if mode == "command":
                self._back_to_wake()
            self._jobs.put((mode, utterance))

    # --- transcription (worker thread) -------------------------------------------
    def _work(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            mode, pcm = job
            try:
                self._handle(mode, pcm)
            except Exception:
                log.warning("wake word: transcription failed", exc_info=True)

    def _handle(self, mode: str, pcm: bytes) -> None:
        if mode == "command":
            self.heard.emit("command", self._transcriber.transcribe(pcm, hint="").strip())
            return
        head = pcm[: int(WAKE_CHECK_SECONDS * RATE) * 2]
        woke, rest = match_wake(self._transcriber.transcribe(head))
        if not woke:
            return
        if len(pcm) > len(head):  # they kept talking: read the whole request
            woke, rest = match_wake(self._transcriber.transcribe(pcm))
        self.heard.emit("wake", rest if woke else "")


def make_listener(muted: Callable[[], bool], model: str, parent: QObject) -> WakeListener | None:
    if not LocalTranscriber.installed():
        return None
    return WakeListener(LocalTranscriber(model), muted=muted, parent=parent)


__all__ = ["WakeListener", "make_listener"]
