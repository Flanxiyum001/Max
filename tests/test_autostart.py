from __future__ import annotations

from max_core.native_desktop import autostart


class _Key:
    def __init__(self) -> None:
        self.value: str | None = None

    def get(self) -> str | None:
        return self.value

    def set(self, command: str) -> None:
        self.value = command

    def delete(self) -> None:
        self.value = None


class _Broken(_Key):
    def set(self, command: str) -> None:
        raise PermissionError


def test_toggle_writes_and_removes_run_value() -> None:
    key = _Key()
    assert not autostart.is_enabled(key)
    assert autostart.set_enabled(True, key, executable=r"C:\Py\python.exe")
    assert autostart.is_enabled(key)
    assert key.value is not None and "-m max_core.native_desktop --background" in key.value
    assert '"--home=' in key.value
    assert autostart.set_enabled(False, key)
    assert not autostart.is_enabled(key)


def test_prefers_pythonw_to_avoid_a_console(tmp_path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / "python.exe").write_text("")
    (tmp_path / "pythonw.exe").write_text("")
    cmd = autostart.startup_command(str(tmp_path / "python.exe"))
    assert cmd.startswith(f'"{tmp_path / "pythonw.exe"}"')
    other = autostart.startup_command(str(tmp_path / "py3"))
    assert "py3" in other


def test_failure_is_reported_not_raised() -> None:
    assert autostart.set_enabled(True, _Broken()) is False


def test_unsupported_platform_does_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(autostart.sys, "platform", "linux")
    assert autostart.set_enabled(True) is False
    assert autostart.is_enabled() is False


def test_home_flag_switches_folder(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import os
    import sys

    from max_core.native_desktop import __main__ as entry

    start = os.getcwd()
    try:
        monkeypatch.setattr(sys, "argv", ["x", f"--home={tmp_path / 'missing'}"])
        assert entry.main() == 2
        monkeypatch.setattr(sys, "argv", ["x", f"--home={tmp_path}", "--bogus"])
        assert entry.main() == 2  # still validates the remaining flags
        assert os.path.samefile(os.getcwd(), tmp_path)
    finally:
        os.chdir(start)
