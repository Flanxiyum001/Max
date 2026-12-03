"""Start MAX with Windows: one value under the current user's Run key.

Only HKCU is touched (no admin rights, nothing machine-wide). The value
starts the orb hidden in the system tray with ``--background``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Protocol

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "MAX"


class RunKey(Protocol):
    def get(self) -> str | None: ...
    def set(self, command: str) -> None: ...
    def delete(self) -> None: ...


class _WinRunKey:
    def __init__(self) -> None:
        import winreg  # type: ignore[import-not-found]

        self._winreg = winreg

    def get(self) -> str | None:
        reg = self._winreg
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _ = reg.QueryValueEx(key, VALUE_NAME)
        except OSError:
            return None
        return value if isinstance(value, str) else None

    def set(self, command: str) -> None:
        reg = self._winreg
        with reg.CreateKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
            reg.SetValueEx(key, VALUE_NAME, 0, reg.REG_SZ, command)

    def delete(self) -> None:
        reg = self._winreg
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
                reg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            pass


def supported() -> bool:
    return sys.platform == "win32"


def _run_key(key: RunKey | None) -> RunKey | None:
    if key is not None:
        return key
    return _WinRunKey() if supported() else None


def startup_command(executable: str | None = None, home: Path | None = None) -> str:
    """pythonw.exe (no console window) when it sits next to the interpreter.

    Windows starts Run entries in an arbitrary folder, so the MAX folder (where
    ``.env`` lives) is passed with ``--home`` and the app switches to it.
    """
    exe = Path(executable or sys.executable)
    quiet = exe.with_name("pythonw.exe")
    if exe.name.lower() == "python.exe" and quiet.exists():
        exe = quiet
    folder = (home or Path.cwd()).resolve()
    return f'"{exe}" -m max_core.native_desktop --background "--home={folder}"'


def is_enabled(key: RunKey | None = None) -> bool:
    key = _run_key(key)
    return key is not None and bool(key.get())


def set_enabled(
    enabled: bool,
    key: RunKey | None = None,
    executable: str | None = None,
    home: Path | None = None,
) -> bool:
    """Turn start-with-Windows on or off. Returns False where it is not supported."""
    key = _run_key(key)
    if key is None:
        return False
    try:
        if enabled:
            key.set(startup_command(executable, home))
        else:
            key.delete()
    except OSError:
        return False
    return True


__all__ = ["RUN_KEY", "VALUE_NAME", "is_enabled", "set_enabled", "startup_command", "supported"]
