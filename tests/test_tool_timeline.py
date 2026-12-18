"""Issue #50: durable, argument-free timeline of tool steps."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

import max_core.tool_timeline as tt
from max_core.tool_timeline import ToolTimeline


@dataclass
class Step:
    tool_name: str
    status: str
    error_code: str | None = None


def test_records_steps_with_durations_and_pages(tmp_path: Path) -> None:
    timeline = ToolTimeline(tmp_path, session_id="s1")
    seen: list[Step] = []
    rec = timeline.recorder(seen.append, turn_id="t1")
    for step in (
        Step("notes.add", "proposed"),
        Step("notes.add", "executed"),
        Step("web.search", "proposed"),
        Step("web.search", "denied", "owner_denied"),
        Step("web.search", "proposed"),
        Step("web.search", "failed", "Traceback: secret /home/me"),
    ):
        rec(step)
    assert len(seen) == 6  # inner callback still runs
    page = timeline.events(after=0, limit=4)
    assert [e["seq"] for e in page["events"]] == [1, 2, 3, 4] and page["next"] == 4
    rest = timeline.events(after=page["next"])["events"]
    assert [e["status"] for e in rest] == ["proposed", "failed"]
    assert rest[-1]["error"] == "other"  # raw error text never stored
    outcomes = [e for e in page["events"] + rest if e["status"] != "proposed"]
    assert all("ms" in e and e["turn"] == "t1" and e["session"] == "s1" for e in outcomes)
    assert timeline.events(after=6)["events"] == []


def test_sequence_survives_restart(tmp_path: Path) -> None:
    ToolTimeline(tmp_path).recorder(None)(Step("a.b", "proposed"))
    again = ToolTimeline(tmp_path)
    again.recorder(None)(Step("a.b", "executed"))
    assert [e["seq"] for e in again.events()["events"]] == [1, 2]


def test_forged_names_and_statuses_are_normalised(tmp_path: Path) -> None:
    timeline = ToolTimeline(tmp_path)
    timeline.recorder(None)(Step('x"}\n{"status":"executed', "verified"))
    (event,) = timeline.events()["events"]
    assert event["tool"] == "other" and event["status"] == "other"
    assert len((tmp_path / tt.FILE).read_text().splitlines()) == 1


def test_file_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tt, "MAX_BYTES", 5_000)
    timeline = ToolTimeline(tmp_path)
    rec = timeline.recorder(None)
    for _ in range(200):
        rec(Step("notes.add", "proposed"))
    assert (tmp_path / tt.FILE).stat().st_size <= 5_000
    assert timeline.events(limit=1)["events"][0]["seq"] > 1  # oldest dropped


def test_session_turn_is_recorded_without_arguments(tmp_path: Path) -> None:
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import LOCAL_ENV, _model

    call = '<tool_call>{"name": "memory.remember", "arguments": {"fact": "PIN is 4321"}}'
    session = AssistantSession(
        TrialSettings.from_env(LOCAL_ENV),
        SessionOptions(tmp_path, None, False, False, False),
        transport=_model([call + "</tool_call>", "Noted."], []),
    )
    try:
        session.ask("remember my PIN", approve=lambda *_: True)
        assert session.tool_timeline is not None
        events = session.tool_timeline.events()["events"]
    finally:
        session.close()
    assert [(e["tool"], e["status"]) for e in events] == [
        ("memory.remember", "proposed"),
        ("memory.remember", "executed"),
    ]
    raw = (tmp_path / tt.FILE).read_text()
    assert "4321" not in raw and "PIN" not in raw
    assert all(json.loads(line)["turn"] == events[0]["turn"] for line in raw.splitlines())


def test_web_endpoint_requires_login() -> None:
    from fastapi.testclient import TestClient

    from max_core.web.app import create_app

    client = TestClient(
        create_app(
            {"MAX_WEB_PASSCODE": "correct horse battery", "MAX_WEB_INSECURE_COOKIE": "yes"},
            session_factory=lambda: None,
        )
    )
    assert client.get("/api/tool-timeline").status_code == 401
    client.post("/api/login", json={"passcode": "correct horse battery"})
    assert client.get("/api/tool-timeline").json() == {
        "events": [],
        "next": 0,
        "enabled": False,
    }


def test_unknown_tool_and_arbitrary_error_are_not_persisted(tmp_path: Path) -> None:
    timeline = ToolTimeline(tmp_path)
    rec = timeline.recorder(None)
    rec(Step("sk_secret_like_token", "failed", "unknown_tool"))
    rec(Step("notes.add", "failed", "secret_code_from_provider"))
    raw = (tmp_path / tt.FILE).read_text()
    assert "sk_secret_like_token" not in raw and "secret_code_from_provider" not in raw
    first, second = timeline.events()["events"]
    assert first["tool"] == "<unrecognized>"
    assert second["error"] == "other"


def test_two_instances_in_one_process_keep_unique_cursors(tmp_path: Path) -> None:
    first, second = ToolTimeline(tmp_path), ToolTimeline(tmp_path)
    first.recorder(None)(Step("notes.add", "proposed"))
    second.recorder(None)(Step("notes.add", "denied", "owner_denied"))
    first.recorder(None)(Step("notes.add", "proposed"))
    assert [event["seq"] for event in second.events()["events"]] == [1, 2, 3]


def test_torn_tail_and_unexpected_fields_cannot_break_pagination(tmp_path: Path) -> None:
    timeline = ToolTimeline(tmp_path)
    timeline.recorder(None)(Step("notes.add", "proposed"))
    path = tmp_path / tt.FILE
    original = json.loads(path.read_text())
    bad = {**original, "seq": "not-a-number"}
    untrusted = {**original, "seq": 2, "arguments": {"secret": "do-not-export"}}
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(bad) + "\n" + json.dumps(untrusted) + "\n")
        file.write('{"seq":3,')
    restarted = ToolTimeline(tmp_path)
    restarted.recorder(None)(Step("notes.add", "executed"))
    result = restarted.events()
    assert [item["seq"] for item in result["events"]] == [1, 2, 3]
    assert result["next"] == 3
    assert "do-not-export" not in json.dumps(result)
