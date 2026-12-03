from __future__ import annotations

import datetime as dt

import pytest

from max_core.assistant_tools import AssistantStore, next_occurrence, parse_due
from max_core.tools import ToolError

TZ = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime(2026, 12, 3, 10, 0, tzinfo=TZ)  # a Thursday


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5:30pm", dt.datetime(2026, 12, 3, 17, 30, tzinfo=TZ)),
        ("9am", dt.datetime(2026, 12, 4, 9, 0, tzinfo=TZ)),  # passed today -> tomorrow
        ("tomorrow 9am", dt.datetime(2026, 12, 4, 9, 0, tzinfo=TZ)),
        ("today at 18:30", dt.datetime(2026, 12, 3, 18, 30, tzinfo=TZ)),
        ("tonight", dt.datetime(2026, 12, 3, 20, 0, tzinfo=TZ)),
        ("friday 14:00", dt.datetime(2026, 12, 4, 14, 0, tzinfo=TZ)),
        ("next monday", dt.datetime(2026, 12, 7, 9, 0, tzinfo=TZ)),
        ("thursday 9am", dt.datetime(2026, 12, 10, 9, 0, tzinfo=TZ)),  # passed -> next week
        ("12am", dt.datetime(2026, 12, 4, 0, 0, tzinfo=TZ)),
        ("in 20 minutes", NOW + dt.timedelta(minutes=20)),
        ("2026-12-25 08:00", dt.datetime(2026, 12, 25, 8, 0, tzinfo=TZ)),
    ],
)
def test_parse_due(raw: str, expected: dt.datetime) -> None:
    assert parse_due(raw, NOW) == expected


@pytest.mark.parametrize("raw", ["5", "13pm", "25:00", "someday", "today 9:75"])
def test_parse_due_rejects(raw: str) -> None:
    with pytest.raises(ToolError):
        parse_due(raw, NOW)


def test_next_occurrence() -> None:
    fri = dt.datetime(2026, 12, 4, 9, 0, tzinfo=TZ)
    assert next_occurrence(fri, "daily", fri).day == 5
    assert next_occurrence(fri, "weekdays", fri).day == 7
    assert next_occurrence(fri, "weekly", fri).day == 11
    jan31 = dt.datetime(2027, 1, 31, 9, 0, tzinfo=TZ)
    assert next_occurrence(jan31, "monthly", jan31) == dt.datetime(2027, 2, 28, 9, 0, tzinfo=TZ)
    # several missed days catch up to the first future one, not a burst
    assert next_occurrence(fri, "daily", fri + dt.timedelta(days=3, hours=1)).day == 8


def test_repeating_reminder_fires_each_time(tmp_path) -> None:
    store = AssistantStore(tmp_path)
    item = store.add_reminder("stand-up", NOW, "weekdays")
    assert [i["id"] for i in store.pop_due(NOW)] == [item["id"]]
    assert store.pop_due(NOW) == []
    (left,) = store.reminders()
    assert left["due"].startswith("2026-12-04T10:00") and not left["notified"]
    assert len(store.pop_due(NOW + dt.timedelta(days=1))) == 1


def test_repeat_validation(tmp_path) -> None:
    store = AssistantStore(tmp_path)
    with pytest.raises(ToolError):
        store.add_reminder("x", NOW, "hourly")
    with pytest.raises(ToolError):
        store.add_reminder("x", None, "daily")


def test_snooze(tmp_path) -> None:
    store = AssistantStore(tmp_path)
    item = store.add_reminder("call", NOW)
    store.pop_due(NOW)
    store.snooze(item["id"], 15, now=NOW)
    assert store.pop_due(NOW + dt.timedelta(minutes=14)) == []
    assert len(store.pop_due(NOW + dt.timedelta(minutes=15))) == 1
    with pytest.raises(ToolError):
        store.snooze(item["id"], 0, now=NOW)
