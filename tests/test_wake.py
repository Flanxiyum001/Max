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
