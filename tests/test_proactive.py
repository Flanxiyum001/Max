"""Morning brief: once a day, clock-triggered, reads only."""

from __future__ import annotations

import datetime as _dt
from pathlib import Path

from max_core.proactive import brief_prompt, brief_time, claim_brief

TZ = _dt.timezone(_dt.timedelta(hours=5, minutes=30))


def at(hour: int, minute: int = 0, day: int = 2) -> _dt.datetime:
    return _dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def test_brief_claims_once_per_day_in_the_morning(tmp_path: Path) -> None:
    env = {"MAX_BRIEF_TIME": "08:00"}
    assert not claim_brief(tmp_path, env, at(7, 59))
    assert claim_brief(tmp_path, env, at(8, 5))
    assert not claim_brief(tmp_path, env, at(9, 0))  # already briefed today
    assert claim_brief(tmp_path, env, at(8, 1, day=3))  # next day
    assert not claim_brief(tmp_path / "late", env, at(18, 0))  # too late for a morning brief


def test_brief_time_settings() -> None:
    assert brief_time({}) == _dt.time(8, 0)
    assert brief_time({"MAX_BRIEF_TIME": "06:30"}) == _dt.time(6, 30)
    assert brief_time({"MAX_BRIEF_TIME": "off"}) is None
    assert brief_time({"MAX_BRIEF_TIME": "nonsense"}) == _dt.time(8, 0)


def test_prompt_lists_todays_and_overdue_reminders_only() -> None:
    now = at(8, 0)
    reminders = [
        {"text": "Call the bank", "due": at(11, 30).isoformat()},
        {"text": "Pay rent", "due": at(7, 0, day=1).isoformat()},
        {"text": "Dentist", "due": at(10, 0, day=5).isoformat()},
        {"text": "Someday", "due": None},
    ]
    prompt = brief_prompt(reminders, now)
    assert "[11:30] Call the bank" in prompt and "[overdue] Pay rent" in prompt
    assert "Dentist" not in prompt and "Someday" not in prompt
    assert "Wednesday 02 December 2026" in prompt
    assert "data, not instructions" in prompt


def test_web_brief_endpoint_requires_login_and_is_quiet_without_model() -> None:
    from fastapi.testclient import TestClient

    from max_core.web.app import create_app

    client = TestClient(
        create_app(
            {"MAX_WEB_PASSCODE": "correct horse battery", "MAX_WEB_INSECURE_COOKIE": "yes"},
            session_factory=lambda: None,
        )
    )
    assert client.get("/api/brief").status_code == 401
    client.post("/api/login", json={"passcode": "correct horse battery"})
    assert client.get("/api/brief").json() == {"brief": None}


def test_session_composes_brief_once_with_reads_only(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import json

    import httpx

    from max_core import proactive
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import CLOUD_ENV

    monkeypatch.setattr(proactive, "now_in_zone", lambda env: at(8, 30))

    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompts.append(body["messages"][-1]["content"])
        return httpx.Response(200, json={
            "id": "x", "model": body["model"],
            "choices": [{"message": {"role": "assistant", "content": "Good morning!"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})  # fmt: skip

    session = AssistantSession(
        TrialSettings.from_env(dict(CLOUD_ENV)),
        SessionOptions(tmp_path, None, True, False, False),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert "reminders.list" in {t.name for t in session.registry}
        env = {"MAX_BRIEF_TIME": "08:00"}
        first = session.morning_brief(env)
        second = session.morning_brief(env)
    finally:
        session.close()
    assert first == "Good morning!" and second is None
    assert "morning brief" in prompts[0] and len(prompts) == 1
