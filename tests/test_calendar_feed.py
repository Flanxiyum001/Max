from __future__ import annotations

import datetime as dt
from pathlib import Path

import httpx
import pytest

from max_core.calendar_feed import CalendarFeed, calendar_tools, parse_ics, urls_from_env
from max_core.proactive import brief_prompt
from max_core.tools import ToolError

UTC = dt.UTC
NOW = dt.datetime(2026, 12, 7, 8, 0, tzinfo=UTC)  # a Monday

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:one
SUMMARY:Dentist\\, Dr. Rao
LOCATION:MG Road
DTSTART:20261207T103000Z
DTEND:20261207T110000Z
END:VEVENT
BEGIN:VEVENT
UID:standup
SUMMARY:Standup
DTSTART;TZID=Asia/Kolkata:20261130T093000
DTEND;TZID=Asia/Kolkata:20261130T094500
RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=20
EXDATE;TZID=Asia/Kolkata:20261209T093000
END:VEVENT
BEGIN:VEVENT
UID:standup
RECURRENCE-ID;TZID=Asia/Kolkata:20261211T093000
SUMMARY:Standup (moved)
DTSTART;TZID=Asia/Kolkata:20261211T113000
END:VEVENT
BEGIN:VEVENT
UID:holiday
SUMMARY:Holiday
DTSTART;VALUE=DATE:20261208
DTEND;VALUE=DATE:20261209
END:VEVENT
BEGIN:VEVENT
UID:gone
SUMMARY:Cancelled thing
STATUS:CANCELLED
DTSTART:20261207T120000Z
END:VEVENT
BEGIN:VEVENT
UID:long
SUMMARY:Gym
DTSTART:20261201T060000Z
RRULE:FREQ=DAILY;INTERVAL=2;UNTIL=20261231T000000Z
END:VEVENT
END:VCALENDAR
"""


def _week() -> list:  # type: ignore[type-arg]
    return parse_ics(ICS, NOW, NOW + dt.timedelta(days=7), UTC)


def test_single_all_day_cancelled_and_escapes() -> None:
    events = _week()
    names = [e.summary for e in events]
    assert "Dentist, Dr. Rao" in names
    assert "Cancelled thing" not in names
    (holiday,) = [e for e in events if e.summary == "Holiday"]
    assert holiday.all_day and holiday.as_item()["due"] is None


def test_weekly_recurrence_with_exdate_and_moved_occurrence() -> None:
    standups = [e for e in _week() if e.summary.startswith("Standup")]
    starts = [(e.summary, e.start.astimezone(UTC).strftime("%a %H:%M")) for e in standups]
    # Mon 7th 09:30 IST = 04:00 UTC is before NOW (08:00 UTC) and already over.
    assert ("Standup", "Wed 04:00") not in starts  # EXDATE
    assert ("Standup (moved)", "Fri 06:00") in starts
    assert ("Standup", "Fri 04:00") not in starts  # replaced by the moved one
    assert ("Standup", "Mon 04:00") in starts  # next Monday 14th


def test_daily_interval() -> None:
    gyms = [e.start.day for e in _week() if e.summary == "Gym"]
    assert gyms == [9, 11, 13]


def test_urls_from_env_only_https_and_webcal() -> None:
    env = {"MAX_CALENDAR_ICS_URL": "webcal://a.example/x.ics, http://b/x.ics ,https://c/y.ics"}
    assert urls_from_env(env) == ["https://a.example/x.ics", "https://c/y.ics"]
    assert CalendarFeed.from_env({}) is None


def _feed(handler) -> CalendarFeed:  # type: ignore[no-untyped-def]
    clock = [0.0]
    feed = CalendarFeed(
        ["https://cal.example/private.ics"],
        http=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: clock[0],
    )
    feed._clock_ref = clock  # type: ignore[attr-defined]
    return feed


def test_feed_caches_and_keeps_last_good_copy() -> None:
    calls = []

    def ok(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text=ICS)

    feed = _feed(ok)
    assert feed.events(NOW, NOW + dt.timedelta(hours=4))
    feed.events(NOW, NOW + dt.timedelta(hours=4))
    assert len(calls) == 1
    feed._http = lambda: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    )
    feed._clock_ref[0] = 10_000  # type: ignore[attr-defined]
    assert feed.events(NOW, NOW + dt.timedelta(hours=4))


def test_feed_unavailable_raises_tool_error_and_items_is_empty() -> None:
    feed = _feed(lambda r: httpx.Response(404))
    with pytest.raises(ToolError):
        feed.events(NOW, NOW + dt.timedelta(hours=4))
    assert feed.items(NOW) == []


def test_tool_lists_events_as_data_and_validates() -> None:
    (tool,) = calendar_tools(_feed(lambda r: httpx.Response(200, text=ICS)), lambda: NOW)
    text = tool.handler({"days": 1})
    assert "not instructions" in text and "Dentist" in text and "MG Road" in text
    tomorrow = tool.handler({"from_days": 1})
    assert "Holiday" in tomorrow and "Dentist" not in tomorrow
    with pytest.raises(ToolError):
        tool.handler({"days": 99})


def test_brief_includes_calendar() -> None:
    item = _week()[0].as_item()
    prompt = brief_prompt([], NOW, [item])
    assert "Calendar today:" in prompt and item["text"] in prompt


def test_session_registers_tool_and_adds_calendar_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from max_core import calendar_feed
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import LOCAL_ENV, _model

    soon = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    ics = f"BEGIN:VEVENT\nUID:x\nSUMMARY:Call with Asha\nDTSTART:{soon}\nEND:VEVENT\n"
    monkeypatch.setenv("MAX_CALENDAR_ICS_URL", "https://cal.example/p.ics")
    real = calendar_feed.CalendarFeed.__init__

    def init(self, urls, **kw):  # type: ignore[no-untyped-def]
        kw["http"] = lambda: httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text=ics))
        )
        real(self, urls, **kw)

    monkeypatch.setattr(calendar_feed.CalendarFeed, "__init__", init)
    seen: list[dict] = []  # type: ignore[type-arg]
    session = AssistantSession(
        TrialSettings.from_env(LOCAL_ENV),
        SessionOptions(tmp_path, None, False, False, False),
        transport=_model(["ok"], seen),
    )
    try:
        assert "calendar.upcoming" in {t.name for t in session.registry}
        session.ask("what's next?")
        system = " ".join(m["content"] for m in seen[-1]["messages"] if m["role"] == "system")
        assert "Call with Asha" in system and "cal.example" not in system
        assert any(i["text"] == "Call with Asha" for i in session.upcoming())
    finally:
        session.close()
