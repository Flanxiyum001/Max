"""Prepare the Windows source launcher without reinstalling on every start."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

QWEN_KEY = "MAX_LOCAL_TTS"


def _setting(project: Path, key: str, env: dict[str, str] | None = None) -> str | None:
    """A setting from the environment or .env (read without max_core, which may
    not be installed yet)."""
    source = os.environ if env is None else env
    value = source.get(key)
    if value is None:
        try:
            lines = project.joinpath(".env").read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            lines = []
        for line in lines:
            name, sep, raw = line.strip().partition("=")
            if sep and name.strip().removeprefix("export ").strip() == key:
                value = raw.split("#", 1)[0].strip().strip("\"'")
    return value


def wants_qwen_voice(project: Path, env: dict[str, str] | None = None) -> bool:
    return (_setting(project, QWEN_KEY, env) or "").lower() == "qwen"


WAKE_PACKAGE = "faster-whisper==1.2.1"


def wants_wake_word(project: Path, env: dict[str, str] | None = None) -> bool:
    value = (_setting(project, "MAX_WAKE_WORD", env) or "on").strip().lower()
    return value not in {"off", "no", "0", "false"}


def ensure_wake_word(project: Path, marker: Path) -> None:
    """Install the local speech model package for "Max" hands-free listening.

    Optional: a failure only prints a note (once per Python/project version)
    and MAX starts with Space-to-talk.
    """
    if importlib.util.find_spec("faster_whisper") is not None:
        return
    expected = fingerprint(project)
    if read_stamp(marker) == expected:
        return  # already failed on this setup; do not retry on every launch
    print("[MAX] Installing the local speech model for the “Max” wake word...", flush=True)
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", WAKE_PACKAGE], cwd=project, check=False
    )
    if result.returncode:
        print(
            "[MAX] Could not install the wake word package; Space-to-talk still works.",
            flush=True,
        )
        write_stamp(marker, expected)


def fingerprint(project: Path, voice: bool = False) -> str:
    digest = hashlib.sha256()
    if voice:
        digest.update(b"local-voice")
    digest.update(project.joinpath("pyproject.toml").read_bytes())
    digest.update(os.fsencode(project.resolve()))
    digest.update(sys.version.encode("utf-8"))
    return digest.hexdigest()


def read_stamp(stamp: Path) -> str | None:
    try:
        return stamp.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None


def desktop_present(voice: bool = False) -> bool:
    names = ("max_core", "PySide6", "qwen_tts") if voice else ("max_core", "PySide6")
    return all(importlib.util.find_spec(name) is not None for name in names)


def write_stamp(stamp: Path, expected: str) -> None:
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=stamp.parent, prefix=".max-desktop-", delete=False, mode="w", encoding="ascii"
        ) as file:
            temp = Path(file.name)
            file.write(expected + "\n")
        temp.replace(stamp)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def prepare(project: Path, stamp: Path, *, repair: bool = False, voice: bool = False) -> int:
    expected = fingerprint(project, voice)
    if not repair and read_stamp(stamp) == expected and desktop_present(voice):
        return 0
    if voice:
        # Qwen speech is optional: if its packages cannot install on this Python,
        # MAX still starts with the standard voice instead of failing to launch.
        code = _install(project, stamp, expected, repair, ".[desktop,local-voice]")
        if code == 0:
            return 0
        print(
            "[MAX] Could not install the Qwen voice packages; using the standard voice. "
            "See docs/LOCAL_VOICE_PREVIEW.md.",
            flush=True,
        )
        expected = fingerprint(project)
    return _install(project, stamp, expected, repair, ".[desktop]")


def _install(project: Path, stamp: Path, expected: str, repair: bool, target: str) -> int:
    # If an install is interrupted or fails, never leave a current stamp behind.
    stamp.unlink(missing_ok=True)
    print("[MAX] Preparing desktop dependencies in .venv...", flush=True)
    args = [sys.executable, "-m", "pip", "install"]
    if repair:
        args.append("--force-reinstall")
    args.extend(["-e", target])
    result = subprocess.run(args, cwd=project, check=False)
    if result.returncode:
        return result.returncode
    write_stamp(stamp, expected)
    return 0


def main() -> int:
    project = Path(__file__).resolve().parents[1]
    stamp = project / ".venv" / ".max-desktop-installed"
    try:
        code = prepare(
            project,
            stamp,
            repair=os.environ.get("MAX_DESKTOP_REPAIR") == "1",
            voice=wants_qwen_voice(project),
        )
        if code == 0 and wants_wake_word(project):
            ensure_wake_word(project, project / ".venv" / ".max-wake-install-failed")
        return code
    except OSError as exc:
        print(f"[MAX] Desktop setup could not finish: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
