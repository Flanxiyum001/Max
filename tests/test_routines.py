from __future__ import annotations

import datetime as dt
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from max_core.routines import Routines
from max_core.web.app import create_app


def at(hour: int = 3, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, 14, hour, minute, tzinfo=dt.UTC)


def test_restart_dedup_and_failed_retry(tmp_path: Path) -> None:
    routines = Routines(tmp_path)

    def fail(rule: dict, now: dt.datetime) -> str:  # type: ignore[type-arg]
        raise RuntimeError("secret must not be persisted")

    assert routines.tick(fail, at()) == 1
    row = routines.snapshot()["updates"][0]
    assert row["state"] == "failed" and "secret" not in row["error"]
    assert routines.tick(lambda *_: "ready", at(3, 1)) == 0
    restarted = Routines(tmp_path)
    assert restarted.tick(lambda *_: "ready", at(3, 11)) == 1
    assert restarted.snapshot()["updates"][0]["content"] == "ready"
    assert restarted.tick(lambda *_: "duplicate", at(4)) == 0
    assert restarted.take_update() == "ready"
    assert restarted.take_update() is None
    assert restarted.snapshot()["updates"][0]["content"] == "ready"


def test_legacy_time_configuration_and_saved_preferences(tmp_path: Path) -> None:
    r = Routines(tmp_path, {"MAX_BRIEF_TIME": "8:30"})
    morning = next(x for x in r.snapshot()["routines"] if x["kind"] == "morning")
    assert morning["time"] == "08:30"
    Routines(tmp_path, {"MAX_BRIEF_TIME": "09:30"})
    assert next(x for x in r.snapshot()["routines"] if x["kind"] == "morning")["time"] == "08:30"


def test_concurrent_workers_generate_once(tmp_path: Path) -> None:
    first, second = Routines(tmp_path), Routines(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def generate(rule: dict, now: dt.datetime) -> str:  # type: ignore[type-arg]
        entered.set()
        assert release.wait(5)
        return "one"

    thread = threading.Thread(target=lambda: first.tick(generate, at()))
    thread.start()
    assert entered.wait(5)
    try:
        assert second.tick(lambda *_: "two", at()) == 0
    finally:
        release.set()
        thread.join(5)
    assert second.snapshot()["updates"][0]["content"] == "one"


def test_pause_quiet_window_weekdays_and_retry_budget(tmp_path: Path) -> None:
    r = Routines(tmp_path)
    config = r.snapshot()["settings"]
    r.configure({**config, "paused": True})
    assert r.tick(lambda *_: "never", at()) == 0
    r.configure({**config, "quiet_start": "08:00", "quiet_end": "09:00"})
    assert r.tick(lambda *_: "never", at()) == 0
    r.configure(config)
    for minute in [0, 11, 22]:
        assert r.tick(lambda *_: "", at(3, minute)) == 1
    assert r.tick(lambda *_: "fourth", at(4)) == 0
    assert r.snapshot()["updates"][0]["attempts"] == 3
    assert r.tick(lambda *_: "too late", at(10)) == 0


def test_dst_fold_is_one_local_day(tmp_path: Path) -> None:
    r = Routines(tmp_path, {"MAX_TIMEZONE": "America/New_York", "MAX_BRIEF_TIME": "01:30"})
    r.configure(
        {
            "paused": False,
            "timezone": "America/New_York",
            "quiet_start": "00:00",
            "quiet_end": "00:00",
        }
    )
    assert r.tick(lambda *_: "first", dt.datetime(2026, 11, 1, 5, 30, tzinfo=dt.UTC)) == 1
    assert r.tick(lambda *_: "second", dt.datetime(2026, 11, 1, 6, 30, tzinfo=dt.UTC)) == 0


def test_crash_lease_can_recover_and_stale_result_cannot_overwrite(tmp_path: Path) -> None:
    r = Routines(tmp_path)

    def generate(rule: dict, now: dt.datetime) -> str:  # type: ignore[type-arg]
        assert Routines(tmp_path).tick(lambda *_: "recovered", at(3, 11)) == 1
        return "stale"

    r.tick(generate, at())
    assert r.snapshot()["updates"][0]["content"] == "recovered"


def test_api_auth_validation_goals_and_background_lifecycle(tmp_path: Path) -> None:
    class Session:
        def routine_update(self, rule: dict, now: dt.datetime) -> str:  # type: ignore[type-arg]
            return "Morning update"

    app = create_app(
        {
            "MAX_DATA_DIR": str(tmp_path),
            "MAX_WEB_PASSCODE": "test-passcode",
            "MAX_WEB_INSECURE_COOKIE": "yes",
        },
        session_factory=Session,
    )
    with TestClient(app) as client:
        assert app.state.routine_worker.thread.is_alive()
        assert client.get("/api/routines").status_code == 401
        assert client.post("/api/routines/goals", json={"title": "private"}).status_code == 401
        client.post("/api/login", json={"passcode": "test-passcode"})
        config = client.get("/api/routines").json()["settings"]
        assert (
            client.put(
                "/api/routines/settings", json={**config, "timezone": "No/SuchZone"}
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/routines/settings", json=config, headers={"origin": "https://evil.example"}
            ).status_code
            == 403
        )
        goal = client.post("/api/routines/goals", json={"title": "Ship a project"}).json()["id"]
        client.post(
            "/api/routines/goals",
            json={
                "id": goal,
                "title": "Ship a project",
                "progress": "Tests written",
                "state": "active",
            },
        )
        assert app.state.routine_worker.routines.tick(app.state.routine_worker.generate, at()) == 1
        snap = client.get("/api/routines").json()
        assert snap["goals"][0]["progress"] == "Tests written"
        update = snap["updates"][0]
        assert update["content"] == "Morning update"
        client.post(f"/api/routines/updates/{update['id']}/read")
        assert client.get("/api/routines").json()["updates"][0]["read"] == 1
        assert client.get("/routines").status_code == 200
        assert client.get("/static/routines.js").status_code == 200
    assert not app.state.routine_worker.thread.is_alive()


def test_custom_followup_days_and_goal_deletion(tmp_path: Path) -> None:
    r = Routines(tmp_path, {"MAX_BRIEF_TIME": "off"})
    key = r.save_routine(
        {
            "kind": "follow_up",
            "title": "Project check-in",
            "time": "08:00",
            "days": [1],
            "enabled": True,
            "instruction": "Review my project",
        }
    )
    assert r.tick(lambda *_: "Monday excluded", at()) == 0
    assert r.tick(lambda *_: "Tuesday", at() + dt.timedelta(days=1)) == 1
    goal = r.save_goal("Project", "started", "active")
    r.remove("goals", goal)
    assert not r.snapshot()["goals"]
    r.remove("routines", key)
    assert key not in [item["id"] for item in r.snapshot()["routines"]]


def test_non_morning_routines_deliver_through_take_update(tmp_path: Path) -> None:
    r = Routines(tmp_path, {"MAX_TIMEZONE": "UTC"})
    r.save_routine(
        {
            "id": "morning",
            "kind": "morning",
            "title": "Morning brief",
            "time": "08:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "enabled": False,
        }
    )
    r.save_routine(
        {
            "id": "evening",
            "kind": "evening",
            "title": "Evening check-in",
            "time": "21:00",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "enabled": True,
        }
    )
    r.configure(
        {"paused": False, "timezone": "UTC", "quiet_start": "23:00", "quiet_end": "06:00"}
    )
    assert r.tick(lambda rule, _: f"{rule['kind']}: wrap up", at(21, 5)) == 1
    assert r.take_update() == "evening: wrap up"
    assert r.take_update() is None

