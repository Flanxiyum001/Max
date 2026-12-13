"""Optional graphical smoke validation when PySide6 is installed."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_qt_native_window_builds_offscreen_without_a_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PySide6")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from max_core.native_desktop.qt_ui import launch

    assert launch(smoke_test=True) == 0


def test_qt_native_window_enables_tasks_with_local_sqlite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression: default SQLite must not be treated as missing PostgreSQL."""
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.backend import NativeDesktopCore
    from max_core.native_desktop.qt_ui import MaxWindow

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    core = NativeDesktopCore(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'window.sqlite3').as_posix()}"
    )
    window = MaxWindow(core)
    try:
        first = core.snapshot()
        assert first.storage_status == "Local SQLite ready"
        window._show_snapshot(first)
        assert window.queue_button.isEnabled()
        task = core.create_task("SQLite task visible in native Qt")
        window._show_snapshot(core.snapshot())
        assert window.stat_tasks.text() == "1"
        assert window.task_list.count() == 1
        assert task["id"] == window.task_list.item(0).data(Qt.ItemDataRole.UserRole)
    finally:
        window.close()


def _window(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    pytest.importorskip("PySide6")
    monkeypatch.delenv("MAX_DATABASE_URL", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from max_core.native_desktop.backend import NativeDesktopCore
    from max_core.native_desktop.qt_ui import MaxWindow

    app = QApplication.instance() or QApplication([])
    return app, MaxWindow(NativeDesktopCore.from_env())


def test_title_bar_island_is_idle_and_never_claims_listening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, window = _window(monkeypatch)
    from PySide6.QtCore import Qt

    from max_core.native_desktop.title_bar import IslandState

    island = window.title_bar.island
    assert window.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert island.state == IslandState.IDLE and not island.wave.active
    window.toggle_quiet()
    assert island.state == IslandState.QUIET
    window.toggle_quiet()
    assert island.state == IslandState.IDLE
    island.set_state(IslandState.LISTENING)  # only an audio source may do this
    assert island.label.text() == "LISTENING" and island.wave.active
    window.close()
    app.processEvents()


def test_title_bar_back_forward_history(monkeypatch: pytest.MonkeyPatch) -> None:
    app, window = _window(monkeypatch)
    bar = window.title_bar
    assert not bar.back_button.isEnabled() and not bar.forward_button.isEnabled()
    window.switch(1)
    window.switch(3)
    window.go_back()
    assert window.stack.currentIndex() == 1 and bar.forward_button.isEnabled()
    window.go_back()
    assert window.stack.currentIndex() == 0 and not bar.back_button.isEnabled()
    window.go_forward()
    assert window.stack.currentIndex() == 1
    window.switch(2)  # new branch drops forward history
    assert not bar.forward_button.isEnabled()
    bar.inbox.emit()
    assert window.stack.currentIndex() == 2
    window.close()
    app.processEvents()


def test_system_frame_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_NATIVE_SYSTEM_FRAME", "yes")
    app, window = _window(monkeypatch)
    from PySide6.QtCore import Qt

    assert not window.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert window.title_bar.close_button.isHidden()
    window.close()
    app.processEvents()


def test_dot_tab_loads_and_stays_separate_from_overview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, window = _window(monkeypatch)
    from max_core.native_desktop.dot_chat import DotConversation

    def no_chat():
        raise AssertionError("opening the tab must not call the provider")

    window._dot = DotConversation(no_chat, tmp_path / "dot.sqlite3")
    try:
        window.chat_transcript.setPlainText("Overview-only text")
        window.nav[-1].click()
        assert window.stack.currentIndex() == 4
        assert window.command_footer.isHidden()
        assert window._pool.waitForDone(5000)
        app.processEvents()
        assert window.dot_status.text() == "Ready"
        assert not window.dot_transcript.toPlainText()
        window.go_back()
        assert not window.command_footer.isHidden()
        assert window.chat_transcript.toPlainText() == "Overview-only text"
    finally:
        window.close()
        app.processEvents()


def test_dot_call_blocks_remote_stt_and_ends_on_navigation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    app, window = _window(monkeypatch)
    from max_core.native_desktop.dot_chat import DotConversation

    def no_chat():
        raise AssertionError("starting the call must not contact the chat provider")

    window._dot = DotConversation(no_chat, tmp_path / "dot.sqlite3")
    controller = window._voice

    class FakeVoice:
        stt = SimpleNamespace(available=True, requires_remote_upload=True)

        def __init__(self):
            self.position = 0
            self.kept_ms = None
            self.recorder = SimpleNamespace(
                recent_level=self.recent_level, keep_recent_audio=self.keep_recent_audio
            )

        def recent_level(self):
            self.position += 100
            return self.position, 0.04

        def keep_recent_audio(self, milliseconds):
            self.kept_ms = milliseconds

        def start_local_call_monitor(self, *, owner_started_call):
            assert owner_started_call
            self.is_recording = True
            return True

        def interrupt_speech(self):
            self.is_speaking = False

        def speak_text(self, _reply):
            self.is_speaking = True
            return True

        is_recording = False
        is_speaking = False
        started = 0

        def start_push_to_talk(self, *, direct_user_gesture: bool) -> bool:
            assert direct_user_gesture
            self.started += 1
            self.is_recording = True
            return True

        def capabilities(self):
            return SimpleNamespace(tts_available=True)

        def revoke_microphone(self):
            self.is_recording = False

        def orb_view(self, *, quiet_mode):
            return controller.orb_view(quiet_mode=quiet_mode)

    fake = FakeVoice()
    try:
        window.show()
        window.switch(4)
        assert window._pool.waitForDone(5000)
        app.processEvents()
        window._voice = fake
        window.dot_call_button.click()
        assert fake.started == 0
        assert "local speech recognition" in window.dot_status.text()
        fake.stt.requires_remote_upload = False
        window.dot_call_button.click()
        assert fake.started == 1 and fake.is_recording
        assert window.dot_call_button.text() == "Hang Up"
        window.switch(0)
        assert not fake.is_recording and not window._dot_call_timer.isActive()

        window.switch(4)
        assert window._pool.waitForDone(5000)
        app.processEvents()
        window.dot_call_button.click()
        assert fake.started == 2
        window._set_dot_busy(True)  # simulate a transcription already in flight
        window.dot_call_button.click()
        window._done(-1, "dot_call_stt", "must not submit after hang-up")
        assert not window._dot_call_active and not window._dot_busy
        assert all(work.action != "dot_call_reply" for work in window._running.values())

        window.dot_headset.setChecked(True)
        window.dot_call_button.click()
        fake.is_recording = False  # first utterance already transcribed
        window._dot_call_gate = None
        reply = SimpleNamespace(saved=True, result=SimpleNamespace(ok=True, reply="A long answer"))
        window._done(-1, "dot_call_reply", (reply, ()))
        assert fake.is_speaking and fake.is_recording
        for _ in range(3):
            window._poll_dot_call()
        assert not fake.is_speaking and fake.is_recording
        assert fake.kept_ms == 550
        assert window._dot_call_gate is not None
        window.dot_call_button.click()
        assert not fake.is_recording
    finally:
        window._voice = controller
        window.close()
        app.processEvents()
