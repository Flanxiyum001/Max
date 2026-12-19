"""Durable, bounded personal routines. The scheduler never executes model tools."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

KINDS = {"morning", "evening", "weekly", "follow_up", "meeting"}
DEFAULTS = (
    ("morning", "Morning brief", "08:00", "0,1,2,3,4,5,6", 1),
    ("evening", "Evening check-in", "21:00", "0,1,2,3,4,5,6", 0),
    ("weekly", "Weekly review", "18:00", "6", 0),
    ("meeting", "Meeting preparation", "08:00", "0,1,2,3,4,5,6", 0),
)


def clock(value: str) -> dt.time:
    if len(value) != 5 or value[2] != ":":
        raise ValueError("Use HH:MM")
    return dt.datetime.strptime(value, "%H:%M").time()


class Routines:
    def __init__(self, directory: Path, env: Mapping[str, str] | None = None) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "routines.sqlite3"
        env = env or {}
        zone = env.get("MAX_TIMEZONE", "Asia/Kolkata")
        ZoneInfo(zone)  # Fail visibly rather than silently scheduling in the wrong zone.
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS routines (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,
                    time TEXT NOT NULL, days TEXT NOT NULL, enabled INTEGER NOT NULL,
                    instruction TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS goals (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, progress TEXT NOT NULL,
                    state TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS updates (
                    id TEXT PRIMARY KEY, routine_id TEXT NOT NULL, slot TEXT NOT NULL,
                    state TEXT NOT NULL, attempts INTEGER NOT NULL, lease TEXT NOT NULL,
                    title TEXT NOT NULL, content TEXT NOT NULL DEFAULT '', error TEXT,
                    created TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(routine_id, slot));
            """)
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES (1, ?)",
                (
                    json.dumps(
                        {
                            "paused": False,
                            "timezone": zone,
                            "quiet_start": "22:00",
                            "quiet_end": "07:00",
                        }
                    ),
                ),
            )
            for kind, title, time, days, enabled in DEFAULTS:
                if kind == "morning":
                    from max_core.proactive import brief_time

                    configured = brief_time(env)
                    if configured is None:
                        enabled = 0
                    else:
                        time = configured.strftime("%H:%M")
                db.execute(
                    "INSERT OR IGNORE INTO routines VALUES (?,?,?,?,?,?,?,0)",
                    (kind, kind, title, time, days, enabled, ""),
                )

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def snapshot(self) -> dict[str, Any]:
        with self.db() as db:
            return {
                "settings": json.loads(
                    db.execute("SELECT data FROM settings WHERE id=1").fetchone()[0]
                ),
                "routines": [dict(r) for r in db.execute("SELECT * FROM routines ORDER BY time")],
                "goals": [
                    dict(r)
                    for r in db.execute("SELECT * FROM goals ORDER BY updated DESC LIMIT 50")
                ],
                "updates": [
                    dict(r)
                    for r in db.execute("SELECT * FROM updates ORDER BY created DESC LIMIT 100")
                ],
            }

    def configure(self, values: dict[str, Any]) -> None:
        if set(values) != {"paused", "timezone", "quiet_start", "quiet_end"}:
            raise ValueError("Invalid settings")
        if type(values["paused"]) is not bool:
            raise ValueError("Invalid pause state")
        ZoneInfo(values["timezone"])
        clock(values["quiet_start"])
        clock(values["quiet_end"])
        with self.db() as db:
            db.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(values),))

    def save_routine(self, values: dict[str, Any]) -> str:
        kind = values["kind"]
        if kind not in KINDS:
            raise ValueError("Unknown routine")
        clock(values["time"])
        days = values["days"]
        if not days or any(type(d) is not int or d not in range(7) for d in days):
            raise ValueError("Choose weekdays from 0 to 6")
        title = str(values["title"]).strip()
        instruction = str(values.get("instruction", "")).strip()
        if not title or len(title) > 120 or len(instruction) > 2000:
            raise ValueError("Invalid routine text")
        if type(values["enabled"]) is not bool:
            raise ValueError("Invalid enabled state")
        key = values.get("id") or str(uuid4())
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM routines WHERE id=?", (key,)).fetchone()
            if not exists and db.execute("SELECT count(*) FROM routines").fetchone()[0] >= 20:
                raise ValueError("At most 20 routines")
            db.execute(
                """INSERT INTO routines VALUES (?,?,?,?,?,?,?,0)
                ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,title=excluded.title,
                time=excluded.time,days=excluded.days,enabled=excluded.enabled,
                instruction=excluded.instruction,revision=routines.revision+1""",
                (
                    key,
                    kind,
                    title,
                    values["time"],
                    ",".join(map(str, sorted(set(days)))),
                    values["enabled"],
                    instruction,
                ),
            )
        return str(key)

    def save_goal(self, title: str, progress: str, state: str, key: str | None = None) -> str:
        title, progress = title.strip(), progress.strip()
        if (
            not title
            or len(title) > 200
            or len(progress) > 2000
            or state not in {"active", "paused", "done"}
        ):
            raise ValueError("Invalid goal")
        key = key or str(uuid4())
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM goals WHERE id=?", (key,)).fetchone()
            if not exists and db.execute("SELECT count(*) FROM goals").fetchone()[0] >= 50:
                raise ValueError("At most 50 goals")
            db.execute(
                "INSERT OR REPLACE INTO goals VALUES (?,?,?,?,?)",
                (key, title, progress, state, dt.datetime.now(dt.UTC).isoformat()),
            )
        return key

    def remove(self, collection: str, key: str) -> None:
        if collection not in {"goals", "routines", "updates"}:
            raise ValueError("Unknown collection")
        with self.db() as db:
            db.execute(f"DELETE FROM {collection} WHERE id=?", (key,))

    def acknowledge(self, key: str) -> None:
        with self.db() as db:
            db.execute("UPDATE updates SET read=1 WHERE id=?", (key,))

    def take_update(self) -> str | None:
        """One announcement consumer across sessions; content remains in the inbox."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id,content FROM updates WHERE state='ready' AND read=0 ORDER BY created LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE updates SET read=1 WHERE id=?", (row["id"],))
            return str(row["content"])

    @staticmethod
    def quiet(settings: dict[str, Any], now: dt.datetime) -> bool:
        start, end = clock(settings["quiet_start"]), clock(settings["quiet_end"])
        t = now.time().replace(tzinfo=None)
        return (
            start <= t < end if start < end else (t >= start or t < end) if start != end else False
        )

    def tick(
        self,
        generate: Callable[[dict[str, Any], dt.datetime], str],
        moment: dt.datetime | None = None,
    ) -> int:
        utc = moment or dt.datetime.now(dt.UTC)
        if utc.tzinfo is None:
            raise ValueError("Timezone-aware time required")
        utc = utc.astimezone(dt.UTC)
        snap = self.snapshot()
        settings = snap["settings"]
        now = utc.astimezone(ZoneInfo(settings["timezone"]))
        if settings["paused"] or self.quiet(settings, now):
            return 0
        count = 0
        for rule in snap["routines"]:
            if not rule["enabled"] or str(now.weekday()) not in rule["days"].split(","):
                continue
            scheduled = now.replace(
                hour=clock(rule["time"]).hour,
                minute=clock(rule["time"]).minute,
                second=0,
                microsecond=0,
            )
            # Catch up for six hours, never flood the inbox with yesterday's work.
            if not 0 <= (now - scheduled).total_seconds() < 21600:
                continue
            key, token = str(uuid4()), (utc + dt.timedelta(minutes=10)).isoformat()
            slot = now.date().isoformat()
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT * FROM routines WHERE id=?", (rule["id"],)).fetchone()
                config = json.loads(
                    db.execute("SELECT data FROM settings WHERE id=1").fetchone()[0]
                )
                if (
                    current is None
                    or current["revision"] != rule["revision"]
                    or not current["enabled"]
                    or config != settings
                ):
                    continue
                row = db.execute(
                    "SELECT * FROM updates WHERE routine_id=? AND slot=?", (rule["id"], slot)
                ).fetchone()
                if row:
                    if (
                        row["state"] == "ready"
                        or row["attempts"] >= 3
                        or row["lease"] > utc.isoformat()
                    ):
                        continue
                    key = row["id"]
                    db.execute(
                        "UPDATE updates SET state='running',attempts=attempts+1,lease=?,error=NULL WHERE id=?",
                        (token, key),
                    )
                else:
                    db.execute(
                        "INSERT INTO updates (id,routine_id,slot,state,attempts,lease,title,created) VALUES (?,?,?,'running',1,?,?,?)",
                        (key, rule["id"], slot, token, rule["title"], utc.isoformat()),
                    )
                db.execute(
                    "DELETE FROM updates WHERE created < ?",
                    ((utc - dt.timedelta(days=30)).isoformat(),),
                )
            try:
                content = generate(rule, now).strip()[:12000]
                if not content:
                    raise ValueError("Empty update")
                state, error = "ready", None
            except Exception:
                content, state, error = (
                    "",
                    "failed",
                    "Generation failed; automatic retries are bounded to three attempts.",
                )
            with self.db() as db:
                # A stale worker cannot overwrite a later attempt.
                db.execute(
                    "UPDATE updates SET state=?,content=?,error=? WHERE id=? AND lease=?",
                    (state, content, error, key, token),
                )
            count += 1
            if count >= 3:  # Per-tick provider budget, in addition to per-day deduplication.
                break
        return count


class RoutineWorker:
    def __init__(
        self, routines: Routines, generate: Callable[[dict[str, Any], dt.datetime], str]
    ) -> None:
        self.routines, self.generate = routines, generate
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name="max-routines", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=65)

    def run(self) -> None:
        while not self.stop_event.wait(60):
            try:
                self.routines.tick(self.generate)
            except Exception:
                continue
