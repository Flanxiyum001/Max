from __future__ import annotations

import array
import math
import struct

import pytest

from max_core.voice.wake import RATE, Segmenter, match_wake, to_mono16k, wake_enabled


@pytest.mark.parametrize(
    ("heard", "woke", "rest"),
    [
        ("Max.", True, ""),
        ("Hey Max!", True, ""),
        ("Max, wake up.", True, ""),
        ("Okay Max, open YouTube in Chrome.", True, "open YouTube in Chrome"),
        ("Max open YouTube", True, "open YouTube"),
        ("Macs, what's the time?", True, "what's the time?"),
        ("Max please.", True, ""),
        ("Maximum effort today.", False, ""),
        ("I told Max about it.", False, ""),
        ("", False, ""),
    ],
)
def test_match_wake(heard: str, woke: bool, rest: str) -> None:
    assert match_wake(heard) == (woke, rest)


def _tone(seconds: float, amp: int) -> bytes:
    n = int(seconds * RATE)
    return array.array(
        "h", (int(amp * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(n))
    ).tobytes()


def _quiet(seconds: float) -> bytes:
    return bytes(int(seconds * RATE) * 2)


def test_segmenter_cuts_on_silence_and_ignores_blips() -> None:
    seg = Segmenter(end_silence_s=0.5)
    assert seg.feed(_quiet(1.0)) == []
    assert seg.feed(_tone(0.06, 8000) + _quiet(1.0)) == []  # too short: a click
    out = seg.feed(_tone(1.0, 8000) + _quiet(0.6))
    assert len(out) == 1 and 1.0 <= len(out[0]) / 2 / RATE <= 2.0
    out = seg.feed(_tone(0.7, 8000)[:3001])  # odd chunk sizes are buffered
    out += seg.feed(_tone(0.7, 8000)[3001:] + _quiet(0.6))
    assert len(out) == 1


def test_segmenter_caps_long_speech() -> None:
    seg = Segmenter(max_s=2.0)
    assert len(seg.feed(_tone(5.0, 8000))) == 2


def test_to_mono16k_converts_rate_channels_and_float() -> None:
    stereo48 = array.array("h", [1000, 3000] * 4800).tobytes()  # 0.1 s
    mono = array.array("h", to_mono16k(stereo48, 48_000, 2))
    assert len(mono) == 1600 and set(mono) == {2000}
    floats = struct.pack("<4f", 0.5, -0.5, 1.5, 0.0)
    assert list(array.array("h", to_mono16k(floats, RATE, 1, "float32"))) == [
        16383,
        -16383,
        32767,
        0,
    ]


def test_wake_enabled() -> None:
    assert wake_enabled({}) and not wake_enabled({"MAX_WAKE_WORD": "off"})


def _load_wake_listener(monkeypatch: pytest.MonkeyPatch) -> type:
    try:
        from max_core.native_desktop.wake_listener import WakeListener

        return WakeListener
    except ModuleNotFoundError:
        import sys
        import types

        class _FakeSignalInstance:
            def __init__(self) -> None:
                self._callbacks: list[object] = []

            def connect(self, cb: object) -> None:
                self._callbacks.append(cb)

            def emit(self, *args: object) -> None:
                for cb in self._callbacks:
                    cb(*args)  # type: ignore[operator]

        class _FakeSignal:
            def __init__(self, *_: object) -> None:
                self._name = ""

            def __set_name__(self, owner: object, name: str) -> None:
                self._name = f"__sig_{name}"

            def __get__(self, obj: object, owner: object = None) -> _FakeSignalInstance:
                if obj is None:
                    return self  # type: ignore[return-value]
                inst = getattr(obj, self._name, None)
                if inst is None:
                    inst = _FakeSignalInstance()
                    setattr(obj, self._name, inst)
                return inst

        class _FakeQObject:
            def __init__(self, parent: object = None) -> None:
                self.parent = parent

        class _FakeQTimer:
            def __init__(self, parent: object = None) -> None:
                self.timeout = _FakeSignalInstance()

            def setInterval(self, ms: int) -> None:  # noqa: N802
                pass

            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

        qt_core = types.ModuleType("PySide6.QtCore")
        qt_core.QObject = _FakeQObject  # type: ignore[attr-defined]
        qt_core.QTimer = _FakeQTimer  # type: ignore[attr-defined]
        qt_core.Signal = _FakeSignal  # type: ignore[attr-defined]
        pyside6 = types.ModuleType("PySide6")
        pyside6.QtCore = qt_core  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "PySide6", pyside6)
        monkeypatch.setitem(sys.modules, "PySide6.QtCore", qt_core)
        sys.modules.pop("max_core.native_desktop.wake_listener", None)
        from max_core.native_desktop.wake_listener import WakeListener

        return WakeListener


def test_wake_listener_single_pass_same_breath_command(monkeypatch: pytest.MonkeyPatch) -> None:
    WakeListener = _load_wake_listener(monkeypatch)  # noqa: N806

    class _RecordingTranscriber:
        def __init__(self, reply: str) -> None:
            self.reply = reply
            self.calls: list[bytes] = []

        def transcribe(self, pcm: bytes, *, hint: str = "Max") -> str:
            del hint
            self.calls.append(pcm)
            return self.reply

    # 5 seconds of PCM16 audio (> former 3s WAKE_CHECK_SECONDS) must still be transcribed once.
    long_pcm = bytes(RATE * 2 * 5)
    transcriber = _RecordingTranscriber("Hey Max, open YouTube and play lo-fi beats.")
    listener = WakeListener(transcriber)
    events: list[tuple[str, str]] = []
    listener.heard.connect(lambda kind, text: events.append((kind, text)))

    listener._handle("wake", long_pcm)

    assert len(transcriber.calls) == 1
    assert transcriber.calls[0] is long_pcm
    assert events == [("wake", "open YouTube and play lo-fi beats")]


def test_wake_listener_single_pass_non_wake_and_bare_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    WakeListener = _load_wake_listener(monkeypatch)  # noqa: N806

    class _RecordingTranscriber:
        def __init__(self, reply: str) -> None:
            self.reply = reply
            self.calls = 0

        def transcribe(self, pcm: bytes, *, hint: str = "Max") -> str:
            del pcm, hint
            self.calls += 1
            return self.reply

    long_pcm = bytes(RATE * 2 * 5)

    non_wake = _RecordingTranscriber("Nice weather we are having today.")
    listener = WakeListener(non_wake)
    events: list[tuple[str, str]] = []
    listener.heard.connect(lambda kind, text: events.append((kind, text)))
    listener._handle("wake", long_pcm)
    assert non_wake.calls == 1
    assert events == []

    bare_wake = _RecordingTranscriber("Max.")
    listener = WakeListener(bare_wake)
    events = []
    listener.heard.connect(lambda kind, text: events.append((kind, text)))
    listener._handle("wake", long_pcm)
    assert bare_wake.calls == 1
    assert events == [("wake", "")]
