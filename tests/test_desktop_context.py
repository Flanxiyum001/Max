"""Issue #37: Hyprland adapter, private windows, inert workspace profile."""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import pytest

from max_core.awareness import Awareness, Foreground, hyprland_foreground, private_view
from max_core.workspace_profile import ProfileError, load, parse, preview, workspace_tools

T0 = _dt.datetime(2026, 12, 4, 9, 0, tzinfo=_dt.UTC)


def test_hyprland_reads_class_and_title_with_fixed_argv() -> None:
    calls: list[list[str]] = []

    def run(argv: list[str]) -> str:
        calls.append(argv)
        return json.dumps({"class": "kitty", "title": "nvim ~/code/Max", "pid": 1})

    assert hyprland_foreground(run) == Foreground("kitty", "nvim ~/code/Max")
    assert calls == [["hyprctl", "activewindow", "-j"]]


@pytest.mark.parametrize("raw", [None, "", "not json", "[1,2]", "{}"])
def test_hyprland_bad_output_gives_nothing(raw: str | None) -> None:
    assert hyprland_foreground(lambda _argv: raw) is None


def test_hyprland_inactive_without_compositor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    assert hyprland_foreground() is None


@pytest.mark.parametrize(
    "seen",
    [
        Foreground("KeePassXC", "Passwords.kdbx"),
        Foreground("Bitwarden.exe", "Vault"),
        Foreground("firefox", "Mozilla Firefox Private Browsing"),
        Foreground("msedge", "New tab - [InPrivate] - Microsoft Edge"),
        Foreground("chrome", "HDFC NetBanking - Login"),
    ],
)
def test_private_windows_lose_their_title(seen: Foreground) -> None:
    assert private_view(seen) == Foreground("a private window", "")
    probe_hits = [seen]
    note = Awareness(lambda: probe_hits[0]).context(T0, [])
    assert "a private window" in note and seen.title not in note


def test_ordinary_windows_are_unchanged() -> None:
    seen = Foreground("code", "awareness.py - Max")
    assert private_view(seen) is seen


# --- workspace profile -------------------------------------------------------------


def good(home: Path) -> dict[str, object]:
    (home / "code" / "Max").mkdir(parents=True)
    return {
        "name": "MAX dev",
        "editor": {"app": "code", "folder": "~/code/Max"},
        "terminal": {"folder": str(home / "code" / "Max")},
        "logs": ["code/Max/core.log"],
        "postgres": {"host": "127.0.0.1", "port": 5432, "database": "max"},
    }


def test_preview_describes_without_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    text = preview(parse(good(tmp_path), tmp_path))
    assert "preview only" in text and "Would open code in" in text
    assert "core.log (missing)" in text and "(exists)" in text
    assert "127.0.0.1:5432/max" in text


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"shell": "rm -rf ~"}, "unknown_keys"),
        ({"editor": {"app": "bash -c evil", "folder": "~"}}, "editor_not_allowed"),
        ({"terminal": {"folder": "/etc"}}, "path_outside_home"),
        ({"logs": ["../../etc/shadow"]}, "path_outside_home"),
        ({"logs": ["a"] * 6}, "invalid_logs"),
        ({"postgres": {"host": "db.example.com"}}, "postgres_not_local"),
        ({"postgres": {"database": "max; DROP"}}, "invalid_postgres"),
    ],
)
def test_profile_rejects_anything_outside_the_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, object], code: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    data = {**good(tmp_path), **change}
    with pytest.raises(ProfileError, match=code):
        parse(data, tmp_path)


def test_symlink_escape_is_refused(tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to("/etc")
    with pytest.raises(ProfileError, match="path_outside_home"):
        parse({"logs": ["link/passwd"]}, tmp_path)


def test_tool_is_read_only_and_reports_missing_or_bad_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tool,) = workspace_tools(tmp_path)
    assert tool.name == "workspace.preview" and tool.risk.value == "read_only"
    assert "No workspace profile" in tool.handler({})
    (tmp_path / "workspace.json").write_text("{not json")
    assert "not valid: unreadable_profile" in tool.handler({})
    (tmp_path / "workspace.json").write_text(json.dumps(good(tmp_path)))
    assert "Would open code" in tool.handler({})
    assert load(tmp_path) is not None
