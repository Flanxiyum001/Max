from __future__ import annotations

import datetime as _dt

from max_core.awareness import Awareness, Foreground, enabled

T0 = _dt.datetime(2026, 12, 4, 9, 0, tzinfo=_dt.UTC)


class Probe:
    def __init__(self) -> None:
        self.now: Foreground | None = Foreground("chrome", "YouTube - Chrome")

    def __call__(self) -> Foreground | None:
        return self.now


def test_enabled_by_default_and_can_be_turned_off() -> None:
    assert enabled({})
    assert not enabled({"MAX_AWARENESS": "off"})


def test_context_names_app_time_and_upcoming_reminders() -> None:
    probe = Probe()
    a = Awareness(probe)
    a.sample(T0)
    later = T0 + _dt.timedelta(minutes=25)
    due = (T0 + _dt.timedelta(hours=1, minutes=30)).isoformat()
    text = a.context(later, [{"id": "1", "text": "standup", "due": due}])
    assert "chrome" in text and "YouTube" in text and "25 min" in text
    assert "10:30 standup" in text
    assert "not instructions" in text


def test_titles_are_redacted_and_bounded() -> None:
    probe = Probe()
    probe.now = Foreground("notepad", "password=hunter2 " + "x" * 500)
    text = Awareness(probe).context(T0, [])
    assert "hunter2" not in text
    assert len(text) < 400


def test_no_probe_data_gives_no_context() -> None:
    probe = Probe()
    probe.now = None
    assert Awareness(probe).context(T0, []) == ""


def test_heads_up_before_reminder_only_once() -> None:
    a = Awareness(Probe())
    item = {"id": "r", "text": "call mom", "due": (T0 + _dt.timedelta(minutes=10)).isoformat()}
    first = a.suggestions(T0, [item])
    assert first == ["Heads up, boss: in 10 minutes - call mom."]
    assert a.suggestions(T0 + _dt.timedelta(minutes=1), [item]) == []


def test_break_after_long_stretch_survives_quick_alt_tab() -> None:
    probe = Probe()
    a = Awareness(probe)
    a.sample(T0)
    a.sample(T0 + _dt.timedelta(minutes=39))
    probe.now = Foreground("explorer", "Files")
    a.sample(T0 + _dt.timedelta(minutes=40))
    probe.now = Foreground("chrome", "Docs")
    a.sample(T0 + _dt.timedelta(minutes=41))
    out = a.suggestions(T0 + _dt.timedelta(minutes=95), [])
    assert any("1h 35m" in s and "stretch" in s for s in out)
    assert a.suggestions(T0 + _dt.timedelta(minutes=100), []) == []


def test_switching_away_for_long_resets_the_stretch() -> None:
    probe = Probe()
    a = Awareness(probe)
    a.sample(T0)
    probe.now = Foreground("code", "max")
    a.sample(T0 + _dt.timedelta(minutes=50))
    probe.now = Foreground("chrome", "x")
    assert a.suggestions(T0 + _dt.timedelta(minutes=100), []) == []


def test_late_night_nudge_once_per_night() -> None:
    a = Awareness(Probe())
    night = T0.replace(hour=2, minute=10)
    assert any("02:10" in s for s in a.suggestions(night, []))
    assert a.suggestions(night + _dt.timedelta(minutes=30), []) == []


def test_session_sends_awareness_and_offers_nudges(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import LOCAL_ENV, _model

    seen: list[dict] = []  # type: ignore[type-arg]
    session = AssistantSession(
        TrialSettings.from_env(LOCAL_ENV),
        SessionOptions(tmp_path, None, False, False, False),
        transport=_model(["Sure."], seen),
    )
    try:
        assert session.awareness is not None
        session.awareness = Awareness(Probe())
        session.ask("what am I looking at?")
        system = " ".join(m["content"] for m in seen[-1]["messages"] if m["role"] == "system")
        assert "YouTube - Chrome" in system
        assert session.suggestions() == []
    finally:
        session.close()


def test_session_awareness_can_be_disabled(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import LOCAL_ENV, _model

    session = AssistantSession(
        TrialSettings.from_env(LOCAL_ENV),
        SessionOptions(tmp_path, None, False, False, False, awareness=False),
        transport=_model([], []),
    )
    try:
        assert session.awareness is None and session.suggestions() == []
    finally:
        session.close()


class _StubCalendar:
    """Stands in for CalendarFeed: one meeting starting in 10 minutes."""

    def __init__(self) -> None:
        self.start = (_dt.datetime.now().astimezone() + _dt.timedelta(minutes=10)).astimezone(
            _dt.timezone(_dt.timedelta(hours=5))
        )

    def items(self, now: _dt.datetime, hours: int = 24) -> list[dict]:  # type: ignore[type-arg]
        start = self.start
        return [{"id": "cal:x", "text": "Design review", "due": start.isoformat()}]


def test_awareness_covers_calendar_meetings(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import LOCAL_ENV, _model

    seen: list[dict] = []  # type: ignore[type-arg]
    session = AssistantSession(
        TrialSettings.from_env(LOCAL_ENV),
        SessionOptions(tmp_path, None, False, False, False),
        transport=_model(["Sure."], seen),
    )
    try:
        session.awareness = Awareness(Probe())
        session.calendar = _StubCalendar()  # type: ignore[assignment]
        session.ask("what's next?")
        system = " ".join(m["content"] for m in seen[-1]["messages"] if m["role"] == "system")
        assert "Design review" in system
        nudges = session.suggestions()
        assert any("Meeting in" in n and "Design review" in n for n in nudges)
        assert session.suggestions() == []  # said once
    finally:
        session.close()


def test_upcoming_meeting_alert_default_20_minutes_and_dedup(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("MAX_MEETING_ALERT_MINUTES", raising=False)
    a = Awareness(lambda: None)
    soon = {
        "id": "cal:evt-1",
        "text": "Design review",
        "due": (T0 + _dt.timedelta(minutes=18)).isoformat(),
        "date": T0.date().isoformat(),
    }
    later = {
        "id": "cal:evt-2",
        "text": "Later sync",
        "due": (T0 + _dt.timedelta(minutes=25)).isoformat(),
        "date": T0.date().isoformat(),
    }
    past = {
        "id": "cal:evt-0",
        "text": "Already started",
        "due": T0.isoformat(),
        "date": T0.date().isoformat(),
    }
    assert a.suggestions(T0, [past, soon, later]) == ["Meeting in 18 minutes: Design review."]
    # Deduplicated: calling again closer to the meeting does not re-alert.
    assert a.suggestions(T0 + _dt.timedelta(minutes=8), [soon]) == []
    # Same UID on a different date is alerted once for that occurrence.
    next_day = T0 + _dt.timedelta(days=1)
    next_occ = {
        "id": "cal:evt-1",
        "text": "Design review",
        "due": (next_day + _dt.timedelta(minutes=12)).isoformat(),
        "date": next_day.date().isoformat(),
    }
    assert a.suggestions(next_day, [next_occ]) == ["Meeting in 12 minutes: Design review."]
    assert a.suggestions(next_day + _dt.timedelta(minutes=2), [next_occ]) == []


def test_meeting_alert_minutes_env_clamped_and_sanitized() -> None:
    from max_core.awareness import meeting_alert_minutes

    assert meeting_alert_minutes({}) == 20
    assert meeting_alert_minutes({"MAX_MEETING_ALERT_MINUTES": "2"}) == 5
    assert meeting_alert_minutes({"MAX_MEETING_ALERT_MINUTES": "120"}) == 60
    assert meeting_alert_minutes({"MAX_MEETING_ALERT_MINUTES": "35"}) == 35
    assert meeting_alert_minutes({"MAX_MEETING_ALERT_MINUTES": "bad"}) == 20

    a = Awareness(Probe(), meeting_alert_minutes=30)
    dirty = {
        "id": "cal:dirty",
        "text": "Sync\nwith\tpassword=hunter2 " + "x" * 200,
        "due": (T0 + _dt.timedelta(minutes=25)).isoformat(),
        "date": T0.date().isoformat(),
    }
    alerts = a.suggestions(T0, [dirty])
    assert len(alerts) == 1
    assert alerts[0].startswith("Meeting in 25 minutes: ")
    assert "hunter2" not in alerts[0]
    assert "\n" not in alerts[0]
    assert len(alerts[0]) <= 120


def test_upcoming_sorts_by_instant_across_offsets() -> None:
    from max_core.assistant_session import _due_sort_key

    later_utc = {"due": "2026-12-04T09:30:00+00:00"}
    earlier_ist = {"due": "2026-12-04T14:45:00+05:30"}  # 09:15 UTC; sorts later as text
    undated = {"due": None}
    items = sorted([undated, later_utc, earlier_ist], key=_due_sort_key)
    assert items == [earlier_ist, later_utc, undated]
