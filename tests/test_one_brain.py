from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from max_core import journal
from max_core.assistant_session import AssistantSession, SessionOptions
from max_core.gateway_trial import TrialSettings
from max_core.memory_repo import synced
from max_core.profile import OwnerProfile, profile_tools
from max_core.tools import ToolError
from tests.test_assistant_tools import LOCAL_ENV, _model

NOW = dt.datetime(2026, 12, 3, 21, 5, tzinfo=dt.UTC)


def test_journal_records_redacts_and_splits_by_device(tmp_path: Path) -> None:
    assert journal.record(
        tmp_path, "pc", "my password is hunter2", "Noted.", ["memory.recall"], NOW
    )
    journal.record(tmp_path, "web", "hello", "Hi, boss.", None, NOW)
    pc = (tmp_path / "journal-pc-2026-12.md").read_text()
    assert pc.startswith("# MAX journal: pc, December 2026")
    assert "hunter2" not in pc and "[redacted]" in pc and "*Used: memory.recall*" in pc
    assert "Hi, boss." in (tmp_path / "journal-web-2026-12.md").read_text()
    long = journal.record(tmp_path, "pc", "x", "y" * 5000, None, NOW)
    assert long and "…" in (tmp_path / "journal-pc-2026-12.md").read_text()


def test_journal_device_names() -> None:
    assert journal.device_name({}) == "pc"
    assert journal.device_name({"RENDER": "true"}) == "web"
    assert journal.device_name({"MAX_DEVICE_NAME": "Laptop 2!"}) == "laptop2"


def test_profile_update_and_text(tmp_path: Path) -> None:
    profile = OwnerProfile(tmp_path)
    assert profile.text() == ""
    profile.update("name", "set", "Pourush")
    profile.update("preferences", "add", "Chrome over Edge")
    profile.update("preferences", "add", "chrome over edge")  # no duplicates
    profile.update("people", "add", "Priya (sister, Pune)")
    assert profile.text() == (
        "name: Pourush\npreferences: Chrome over Edge\npeople: Priya (sister, Pune)"
    )
    profile.update("preferences", "remove", "Chrome over Edge")
    assert "preferences" not in profile.text()
    for bad in (("mood", "set", "x"), ("name", "zap", "x"), ("about", "set", "my token: abc123")):
        with pytest.raises(ToolError):
            profile.update(*bad)
    tools = {t.name: t for t in profile_tools(profile)}
    assert tools["profile.update"].risk.value == "effectful"
    assert "Pourush" in tools["profile.view"].handler({})


def test_sync_allowlist_includes_new_state_but_never_config() -> None:
    for name in ("profile.json", "tasks.json", "brief-last.txt", "journal-pc-2026-12.md"):
        assert synced(name)
    for name in ("config.json", "web-secret.txt", "journal.md", "../memory.json", ".env"):
        assert not synced(name)


def test_session_uses_profile_and_journals_owner_turns(tmp_path: Path) -> None:
    OwnerProfile(tmp_path).update("name", "set", "Pourush")
    seen: list[dict] = []  # type: ignore[type-arg]
    session = AssistantSession(
        TrialSettings.from_env(LOCAL_ENV),
        SessionOptions(tmp_path, None, False, False, False, journal_device="pc"),
        transport=_model(["Hi, Pourush.", "brief text"], seen),
    )
    try:
        assert session.ask("hello").answer == "Hi, Pourush."
        system = " ".join(m["content"] for m in seen[-1]["messages"] if m["role"] == "system")
        assert "name: Pourush" in system
        session.ask("host prompt", approve=lambda *_: False, record=False)
        (log,) = list(tmp_path.glob("journal-pc-*.md"))
        text = log.read_text()
        assert "**Owner:** hello" in text and "host prompt" not in text
    finally:
        session.close()
