"""Offscreen checks for the orb interface (skipped without PySide6)."""

from __future__ import annotations

import pytest


@pytest.fixture
def orb(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    pytest.importorskip("PySide6")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.backend import NativeDesktopCore
    from max_core.native_desktop.orb_ui import OrbWindow

    app = QApplication.instance() or QApplication([])
    window = OrbWindow(NativeDesktopCore.from_env())
    window.show()
    yield app, window
    window.close()
    app.processEvents()


def test_orb_smoke_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PySide6")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from max_core.native_desktop.orb_ui import launch_orb

    assert launch_orb(smoke_test=True) == 0


def test_orb_is_the_whole_ui(orb) -> None:  # type: ignore[no-untyped-def]
    _, window = orb
    from PySide6.QtCore import Qt

    assert window.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert window.orb.state == "idle"
    assert window.input.isHidden() and window.answer.text() == ""


def test_typing_reveals_input_and_escape_clears(orb) -> None:  # type: ignore[no-untyped-def]
    app, window = orb
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    QTest.keyClicks(window, "h")
    assert window.input.isVisible() and window.input.text() == "h"
    QTest.keyClick(window, Qt.Key.Key_Escape)
    assert window.input.text() == "" and window.input.isHidden()


def test_unconfigured_model_fails_honestly(orb, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    app, window = orb
    for key in ("MAX_TRIAL_DESTINATION", "MAX_TRIAL_MODEL", "MAX_TRIAL_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)
    window.input.setText("hello")
    window.send()
    assert window.orb.state == "thinking"
    window._pool.waitForDone()
    for _ in range(50):
        app.processEvents()
    assert window.orb.state == "error"
    assert "No model connected" in window.answer.text()


def test_previous_answer_cannot_hide_new_answer(orb) -> None:  # type: ignore[no-untyped-def]
    _, window = orb
    window._show_answer("first response")
    assert window._hide_timer.isActive()
    window._show_answer(None)
    assert not window._hide_timer.isActive()
    window._show_answer("second response")
    assert window.answer.text() == "second response"
    assert window._hide_timer.isActive()


def test_close_is_deferred_during_active_local_call(orb) -> None:  # type: ignore[no-untyped-def]
    app, window = orb
    window._busy = True
    assert not window.close()  # no blocking call to the worker thread
    assert window.isVisible()
    assert window._close_requested
    window._busy = False
    window._failed("unavailable")
    app.processEvents()
    assert not window.isVisible()
    assert window.core._closed


def test_idle_window_close_releases_local_core(orb) -> None:  # type: ignore[no-untyped-def]
    _, window = orb
    assert not window.core._closed
    assert window.close()
    assert window.core._closed
    assert window.core.engine is None


def test_new_reply_restarts_idle_timer(orb) -> None:  # type: ignore[no-untyped-def]
    _, window = orb
    window._failed("unavailable")
    assert window._state_timer.isActive() and window.orb.state == "error"
    window._state_timer.stop()
    window._idle_after_reply()
    assert window.orb.state == "idle"


def test_model_tool_proposal_is_never_reported_as_executed(orb) -> None:  # type: ignore[no-untyped-def]
    _, window = orb
    from max_core.native_desktop.backend import LocalModelReply

    window._busy = True
    window._done(LocalModelReply("review_required", "I modified the source code", ("shell.run",)))
    assert window.orb.state == "error"
    assert window.answer.text() == (
        "The model proposed tool actions. Nothing was executed; review required."
    )
    assert "modified the source code" not in window.answer.text()


class _FakeSession:
    """Stands in for AssistantSession: asks approval for one tool, then answers."""

    def __init__(self) -> None:
        self.decisions: list[bool] = []
        self.closed = False

    def ask(self, text, *, approve=None, on_step=None):  # type: ignore[no-untyped-def]
        from max_core.tool_loop import LoopResult

        self.decisions.append(approve("apps.open", {"target": "https://example.org"}))
        return LoopResult(answer="opened" if self.decisions[-1] else "not opened")

    def due_reminders(self):  # type: ignore[no-untyped-def]
        return [{"text": "stretch"}]

    def reset(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def _orb_with(monkeypatch: pytest.MonkeyPatch, session: _FakeSession):  # type: ignore[no-untyped-def]
    pytest.importorskip("PySide6")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.backend import NativeDesktopCore
    from max_core.native_desktop.orb_ui import OrbWindow

    app = QApplication.instance() or QApplication([])
    window = OrbWindow(NativeDesktopCore.from_env(), session_factory=lambda: session)
    window.show()
    return app, window


@pytest.mark.parametrize(("key", "allowed"), [("Return", True), ("Escape", False)])
def test_orb_asks_owner_before_effectful_tool(
    monkeypatch: pytest.MonkeyPatch, key: str, allowed: bool
) -> None:
    session = _FakeSession()
    app, window = _orb_with(monkeypatch, session)
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    window.input.setText("open example")
    window.send()
    for _ in range(200):
        app.processEvents()
        if window._pending_approval is not None:
            break
        QTest.qWait(5)
    assert "MAX wants to run apps.open" in window.answer.text()
    QTest.keyClick(window, getattr(Qt.Key, f"Key_{key}"))
    window._pool.waitForDone()
    for _ in range(50):
        app.processEvents()
    assert session.decisions == [allowed]
    assert window.answer.text() == ("opened" if allowed else "not opened")
    window.close()
    assert session.closed


def test_orb_announces_due_reminders(monkeypatch: pytest.MonkeyPatch) -> None:
    app, window = _orb_with(monkeypatch, _FakeSession())
    window._check_reminders()
    assert window.answer.text() == "Reminder: stretch"
    window.close()


class _FakeSTT:
    def __init__(self, remote: bool) -> None:
        self.available = True
        self.requires_remote_upload = remote
        self.endpoint = "https://stt.example.test/v1/audio/transcriptions"


class _FakeVoice:
    """Mimics VoiceController's surface used by the orb."""

    def __init__(self, transcript: str | None = "what time is it", remote: bool = False) -> None:
        self.stt = _FakeSTT(remote)
        self.is_recording = False
        self.is_speaking = False
        self.remote_stt_consent = False
        self.last_error: str | None = None
        self.transcript = transcript
        self.spoken: list[str] = []
        self.interrupted = 0

    def grant_remote_stt_consent(self) -> None:
        self.remote_stt_consent = True

    def start_push_to_talk(self, *, direct_user_gesture: bool = True) -> bool:
        if self.stt.requires_remote_upload and not self.remote_stt_consent:
            self.last_error = "remote_stt_consent_required"
            return False
        self.is_recording = True
        return True

    def stop_push_to_talk_and_transcribe(self) -> str | None:
        self.is_recording = False
        self.remote_stt_consent = False
        if self.transcript is None:
            self.last_error = "empty_audio"
        return self.transcript

    def speak_text(self, text: str) -> bool:
        self.spoken.append(text)
        self.is_speaking = True
        return True

    def interrupt_speech(self) -> None:
        self.interrupted += 1
        self.is_speaking = False

    def revoke_microphone(self) -> None:
        self.is_recording = False


class _EchoSession(_FakeSession):
    def ask(self, text, *, approve=None, on_step=None):  # type: ignore[no-untyped-def]
        from max_core.tool_loop import LoopResult

        self.asked = text
        return LoopResult(answer=f"You asked: {text}")


def _voice_orb(monkeypatch, voice, session=None):  # type: ignore[no-untyped-def]
    pytest.importorskip("PySide6")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.backend import NativeDesktopCore
    from max_core.native_desktop.orb_ui import OrbWindow

    app = QApplication.instance() or QApplication([])
    session = session or _EchoSession()
    window = OrbWindow(
        NativeDesktopCore.from_env(),
        session_factory=lambda: session,
        voice_factory=lambda: voice,
    )
    window.show()
    return app, window, session


def _settle(app, window) -> None:  # type: ignore[no-untyped-def]
    window._pool.waitForDone()
    for _ in range(50):
        app.processEvents()


def test_space_listens_then_answers_aloud(monkeypatch: pytest.MonkeyPatch) -> None:
    voice = _FakeVoice()
    app, window, session = _voice_orb(monkeypatch, voice)
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    QTest.keyClick(window, Qt.Key.Key_Space)
    assert voice.is_recording and window.orb.state == "listening"
    assert window.input.isHidden()  # space did not start typing
    QTest.keyClick(window, Qt.Key.Key_Space)
    _settle(app, window)
    assert session.asked == "what time is it"
    assert window.answer.text() == "You asked: what time is it"
    assert voice.spoken == ["You asked: what time is it."]
    assert window.orb.state == "speaking"
    QTest.keyClick(window, Qt.Key.Key_Escape)  # Esc stops speech
    assert voice.interrupted == 1 and window.orb.state == "idle"
    window.close()


def test_typed_turn_is_not_spoken(monkeypatch: pytest.MonkeyPatch) -> None:
    voice = _FakeVoice()
    app, window, _ = _voice_orb(monkeypatch, voice)
    window.input.setText("hello")
    window.send()
    _settle(app, window)
    assert window.answer.text() == "You asked: hello" and voice.spoken == []
    window.close()


@pytest.mark.parametrize(("key", "records"), [("Return", True), ("Escape", False)])
def test_remote_transcription_needs_consent_each_time(
    monkeypatch: pytest.MonkeyPatch, key: str, records: bool
) -> None:
    voice = _FakeVoice(remote=True)
    app, window, _ = _voice_orb(monkeypatch, voice)
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    QTest.keyClick(window, Qt.Key.Key_Space)
    assert not voice.is_recording
    assert "stt.example.test" in window.answer.text()
    QTest.keyClick(window, getattr(Qt.Key, f"Key_{key}"))
    assert voice.is_recording is records
    if records:
        QTest.keyClick(window, Qt.Key.Key_Space)
        _settle(app, window)
        assert not voice.remote_stt_consent  # consent used up by that one recording
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert not voice.is_recording and "stt.example.test" in window.answer.text()
        QTest.keyClick(window, Qt.Key.Key_Escape)
    window.close()


def test_silence_reports_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    voice = _FakeVoice(transcript=None)
    app, window, session = _voice_orb(monkeypatch, voice)
    window.toggle_listening()
    window.toggle_listening()
    _settle(app, window)
    assert window.orb.state == "error" and window.answer.text() == "I didn't hear anything."
    assert not hasattr(session, "asked")
    window.close()


def test_voice_unavailable_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken():  # type: ignore[no-untyped-def]
        raise RuntimeError("no audio stack")

    app, window, _ = _voice_orb(monkeypatch, None)
    window._voice_factory = broken
    window.toggle_listening()
    assert window.orb.state == "error" and "Voice problem" in window.answer.text()
    window.close()


@pytest.mark.parametrize("finished_before_interrupt", [False, True])
def test_resume_does_not_play_during_recording(
    monkeypatch: pytest.MonkeyPatch, finished_before_interrupt: bool
) -> None:
    voice = _FakeVoice(transcript="continue")
    app, window, session = _voice_orb(monkeypatch, voice)
    try:
        assert window.ensure_voice() is voice
        assert window._speak("First sentence. Second sentence.")
        window._speak_poll.start()
        if finished_before_interrupt:
            voice.is_speaking = False
        window.toggle_listening()
        assert voice.is_recording
        assert not window._speak_poll.isActive()
        window._poll_speaking()
        assert voice.spoken == ["First sentence."]
        window.toggle_listening()
        _settle(app, window)
        expected = "Second sentence." if finished_before_interrupt else "First sentence."
        assert voice.spoken == ["First sentence.", expected]
        assert not hasattr(session, "asked")
    finally:
        window.close()


def test_typed_turn_stops_pending_sentence_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    voice = _FakeVoice()
    app, window, session = _voice_orb(monkeypatch, voice)
    try:
        assert window.ensure_voice() is voice
        assert window._speak("First sentence. Second sentence.")
        window._speak_poll.start()
        voice.is_speaking = False
        window.input.setText("new question")
        window.send()
        assert not window._speak_poll.isActive()
        window._poll_speaking()
        _settle(app, window)
        assert session.asked == "new question"
        assert voice.spoken == ["First sentence."]
        assert not window._speech_cursor.current
    finally:
        window.close()


def test_escape_then_typed_continue_resumes_without_microphone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    voice = _FakeVoice()
    app, window, session = _voice_orb(monkeypatch, voice)
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    try:
        assert window.ensure_voice() is voice
        assert window._speak("First sentence. Second sentence.")
        window._speak_poll.start()
        voice.is_speaking = False
        QTest.keyClick(window, Qt.Key.Key_Escape)

        assert not window._speak_poll.isActive()
        assert "Speech paused" in window.answer.text()
        window.input.setText("please continue")
        window.send()
        assert voice.spoken == ["First sentence.", "Second sentence."]
        assert not voice.is_recording
        assert not hasattr(session, "asked")
        app.processEvents()
    finally:
        window.close()


def test_tv_push_to_talk_uses_owner_path_without_model(
    orb, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, window = orb
    from max_core.native_desktop import orb_ui

    class FakeVoice:
        is_recording = False
        remote_stt_consent = False
        stt = type("LocalSTT", (), {"available": True, "requires_remote_upload": False})()

        def start_push_to_talk(self, *, direct_user_gesture: bool) -> bool:
            assert direct_user_gesture
            self.is_recording = True
            return True

        def stop_push_to_talk_and_transcribe(self) -> str:
            self.is_recording = False
            return "Max, open Netflix on Dad's TV"

    calls = []
    monkeypatch.setattr(window, "ensure_voice", lambda: window._voice)
    monkeypatch.setattr(window, "_pause_speech", lambda: None)
    monkeypatch.setattr(window, "ensure_session", lambda: pytest.fail("TV command invoked a model"))
    monkeypatch.setattr(
        orb_ui,
        "run_command",
        lambda root, command: calls.append(command.action) or "TV fixture sent",
    )
    window._voice = FakeVoice()
    window.toggle_listening(background_tv=True)
    window.toggle_listening(background_tv=True)
    assert window._pool.waitForDone(5000)
    for _ in range(20):
        app.processEvents()
    assert calls == ["netflix"]
    assert window.answer.text() == "TV fixture sent"
    window._voice = None


def test_activity_icons_render_and_follow_tool_steps(orb) -> None:  # type: ignore[no-untyped-def]
    from max_core.activity import ICONS
    from max_core.native_desktop.orb_ui import _icon_pixmap

    assert all(not _icon_pixmap(name).isNull() for name in ICONS)
    _app, window = orb
    window._on_step("code.run", "proposed")
    assert not window.activity_icon.pixmap().isNull()
    window._set_activity(None)
    assert not window.activity.isVisible()


def test_connect_phrase_opens_local_apps_page(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.backend import NativeDesktopCore
    from max_core.native_desktop.companion import DesktopCompanion
    from max_core.native_desktop.orb_ui import OrbWindow

    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    app = QApplication.instance() or QApplication([])
    companion = DesktopCompanion({"MAX_DATA_DIR": str(tmp_path)})
    window = OrbWindow(NativeDesktopCore.from_env(), companion=companion)
    try:
        assert window._open_connections("connect to GitHub") is True
        assert opened and opened[0].startswith(companion.origin + "/api/login/link?token=")
        assert window._open_connections("what's the weather") is False
    finally:
        window.close()
        app.processEvents()


def test_morning_brief_and_reminders_are_announced(orb) -> None:  # type: ignore[no-untyped-def]
    _app, window = orb
    window._brief_running = True
    window._on_brief("Good morning. You have one reminder today.")
    assert window._brief_running is False
    assert "Good morning" in window.answer.text()
    window._announce("Reminder: call the bank")
    assert "call the bank" in window.answer.text()


class _FakeTray:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.hidden = False

    def showMessage(self, title, text, *args):  # type: ignore[no-untyped-def]  # noqa: N802
        self.messages.append((title, text))

    def hide(self) -> None:
        self.hidden = True


def test_close_hides_to_tray_and_reminders_still_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    app, window = _orb_with(monkeypatch, session)
    tray = _FakeTray()
    window.tray = tray  # type: ignore[assignment]
    window.close()
    app.processEvents()
    assert not window.isVisible() and not session.closed  # still running
    assert tray.messages[0][0] == "MAX is still running"
    window._check_reminders()
    assert tray.messages[-1] == ("MAX", "Reminder: stretch")
    window.close()  # a second close does not repeat the tray hint
    assert len(tray.messages) == 2
    window.quit_max()
    app.processEvents()
    assert session.closed and tray.hidden


def test_without_tray_close_still_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    app, window = _orb_with(monkeypatch, session)
    window._check_reminders()  # no tray: must not fail
    window.close()
    assert session.closed


def test_second_launch_hands_over_to_running_max(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop import orb_ui

    app = QApplication.instance() or QApplication([])
    name = "max-orb-test-handover"
    assert orb_ui._hand_over_to_running_max(name) is False  # nothing running yet
    server = QLocalServer()
    QLocalServer.removeServer(name)
    assert server.listen(name)
    seen: list[bool] = []
    server.newConnection.connect(lambda: seen.append(True))
    assert orb_ui._hand_over_to_running_max(name) is True
    for _ in range(50):
        app.processEvents()
        if seen:
            break
    assert seen
    server.close()


def test_connect_request_explains_why_apps_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    app, window = _orb_with(monkeypatch, session)
    window.companion_error = "App connections are off: port 8765 is in use by another program."
    window.input.setText("connect github")
    window.send()
    assert "port 8765" in window.answer.text()
    assert session.decisions == []  # never sent to the model


def test_qwen_settings_in_dotenv_reach_the_voice_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    import os

    app, window = _orb_with(monkeypatch, _FakeSession())
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        f"MAX_LOCAL_TTS=qwen\nMAX_QWEN_MODEL_DIR={tmp_path}\n", encoding="utf-8"
    )
    for key in ("MAX_LOCAL_TTS", "MAX_QWEN_MODEL_DIR", "MAX_LOCAL_NEURAL_VOICE"):
        monkeypatch.delenv(key, raising=False)
    voice = window._default_voice()
    assert os.environ["MAX_LOCAL_TTS"] == "qwen"
    assert os.environ["MAX_QWEN_MODEL_DIR"] == str(tmp_path)
    assert type(voice._tts).__name__ == "LocalNeuralTTS"  # falls back cleanly without weights
    window.close()


def test_orb_announces_finished_background_task(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    session.due_reminders = lambda: []  # type: ignore[method-assign]
    session.finished_tasks = lambda: ["Background task done. Three good options."]  # type: ignore[attr-defined]
    app, window = _orb_with(monkeypatch, session)
    window._check_reminders()
    assert window.answer.text() == "Background task done. Three good options."


class _FakeTranscriber:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[int] = []

    def transcribe(self, pcm: bytes, *, hint: str = "Max") -> str:
        self.calls.append(len(pcm))
        return self.text


def _listener(text: str):  # type: ignore[no-untyped-def]
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.wake_listener import WakeListener

    QApplication.instance() or QApplication([])
    listener = WakeListener(_FakeTranscriber(text))
    events: list[tuple[str, str]] = []
    listener.heard.connect(lambda kind, said: events.append((kind, said)))
    return listener, events


def test_wake_listener_reports_wake_and_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    listener, events = _listener("Hey Max, open YouTube in Chrome.")
    listener._handle("wake", bytes(32000 * 2))
    assert events == [("wake", "open YouTube in Chrome")]
    listener, events = _listener("Nice weather today.")
    listener._handle("wake", bytes(32000))
    assert events == []
    listener, events = _listener("what's on my calendar")
    listener._handle("command", bytes(32000))
    assert events == [("command", "what's on my calendar")]


def test_wake_listener_times_out_and_mutes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    listener, events = _listener("x")

    class _IO:
        def readAll(self):  # type: ignore[no-untyped-def]  # noqa: N802
            from PySide6.QtCore import QByteArray

            return QByteArray(bytes(1600))

    listener._device_io = _IO()
    listener.listen_for_command()
    for _ in range(200):
        listener._tick()
    assert events == [("timeout", "")] and not listener.awaiting_command
    muted = True
    listener._muted = lambda: muted
    listener.listen_for_command()
    for _ in range(400):
        listener._tick()  # muted ticks never time out (MAX is talking)
    assert listener.awaiting_command


def test_orb_answers_wake_and_runs_spoken_command(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    app, window = _orb_with(monkeypatch, session)

    class _Wake:
        enabled = True

        def __init__(self) -> None:
            self.commands = 0

        def listen_for_command(self) -> None:
            self.commands += 1

        def stop(self) -> None:
            pass

    wake = _Wake()
    window._wake = wake
    window._on_wake_event("wake", "")
    assert window.answer.text() == "Yes, boss?" and wake.commands == 1
    window._on_wake_event("command", "")
    assert "didn't catch that" in window.answer.text()
    window.toggle_listening()  # Space starts hands-free capture, no second press
    assert wake.commands == 2 and window.answer.text() == "Listening…"
    window._on_wake_event("wake", "open example")
    for _ in range(400):
        app.processEvents()
        if window._pending_approval is not None:
            break
    assert window._pending_approval is not None  # effectful tools still ask first
    window._answer_approval(True)
    window._pool.waitForDone()
    for _ in range(50):
        app.processEvents()
    assert session.decisions == [True]
    window.close()
