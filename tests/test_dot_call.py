"""The call gate listens for real samples and stops on silence."""

from max_core.native_desktop.dot_call import DotCallGate, HeadsetInterruptGate


def test_speech_followed_by_silence_ends_a_turn() -> None:
    gate = DotCallGate(started=0)
    assert gate.poll(0.09, 2048, 0.13) == "wait"
    assert gate.poll(0.18, 4096, 0.12) == "wait"
    assert gate.poll(0.4, 6144, 0.001) == "wait"
    assert gate.poll(1.0, 8192, 0.001) == "transcribe"


def test_repeated_audio_position_is_not_new_speech() -> None:
    gate = DotCallGate(started=0)
    assert gate.poll(0.09, 2048, 0.13) == "wait"
    assert gate.poll(0.18, 2048, 0.13) == "wait"
    assert gate.poll(12, 2048, 0.13) == "idle"


def test_a_long_utterance_is_bounded() -> None:
    gate = DotCallGate(started=0)
    assert gate.poll(0.09, 2048, 0.13) == "wait"
    assert gate.poll(12, 4096, 0.13) == "transcribe"


def test_headset_interrupt_requires_three_fresh_loud_frames() -> None:
    gate = HeadsetInterruptGate()
    assert not gate.observe(100, 0.03)
    assert not gate.observe(100, 0.08)
    assert not gate.observe(200, 0.03)
    assert not gate.observe(300, 0.03)
    assert gate.observe(400, 0.03)
