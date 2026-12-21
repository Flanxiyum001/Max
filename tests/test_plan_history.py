from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from max_core.memory_repo import synced
from max_core.web.plan_history import PlanHistory, PlanHistoryError

SHA = "a" * 40


def test_source_history_is_lazy_local_and_survives_restart(tmp_path: Path) -> None:
    history = PlanHistory(tmp_path / "data")
    assert history.recent() == []
    history.clear()
    assert not history.path.exists()
    assert not synced(history.path.name)
    history.record(SHA, [39, 40], "ROADMAP.md")
    history.record("b" * 40, [], None)
    newer, older = PlanHistory(history.path.parent).recent()
    assert newer["issues"] == [] and newer["document"] is None
    assert datetime.fromisoformat(older["created_at"]).utcoffset() == timedelta(0)
    assert older == {
        "commit": SHA,
        "issues": [39, 40],
        "document": "ROADMAP.md",
        "created_at": older["created_at"],
    }
    history.clear()
    assert PlanHistory(history.path.parent).recent() == []


def test_retention_is_atomic_across_instances(tmp_path: Path) -> None:
    def save(number: int) -> None:
        PlanHistory(tmp_path).record(SHA, [number], None)

    save(1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, range(2, 30)))
    save(30)
    history = PlanHistory(tmp_path)
    rows = history.recent()
    assert rows[0]["issues"] == [30]
    assert len({r["issues"][0] for r in rows}) == 20
    assert [1] not in [r["issues"] for r in rows]
    with closing(sqlite3.connect(history.path)) as db:
        assert db.execute("SELECT count(*) FROM plans").fetchone() == (20,)


@pytest.mark.parametrize(
    ("commit", "issues", "document"),
    [
        ("main", [1], None),
        (SHA, [True], None),
        (SHA, [1, 1], None),
        (SHA, [0], None),
        (SHA, [10_000_000_000], None),
        (SHA, [1, 2, 3, 4], None),
        (SHA, ["1"], None),
        (SHA, [1], "../secret"),
    ],
)
def test_bad_metadata_never_reaches_disk(
    tmp_path: Path, commit: str, issues: list[Any], document: str | None
) -> None:
    history = PlanHistory(tmp_path)
    with pytest.raises(PlanHistoryError):
        history.record(commit, issues, document)
    assert not history.path.exists()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("commit_sha", "untrusted"),
        ("issues", "untrusted"),
        ("issues", '["untrusted"]'),
        ("document", "untrusted"),
        ("created_at", "untrusted"),
    ],
)
def test_tampered_history_cannot_leak_content(tmp_path: Path, column: str, value: str) -> None:
    history = PlanHistory(tmp_path)
    history.record(SHA, [1], None)
    with closing(sqlite3.connect(history.path)) as db, db:
        db.execute(f"UPDATE plans SET {column} = ?", (value,))
    with pytest.raises(PlanHistoryError) as error:
        history.recent()
    assert "untrusted" not in str(error.value)
    history.clear()
    assert history.recent() == []


def test_storage_failure_is_sanitized(tmp_path: Path) -> None:
    history = PlanHistory(tmp_path)
    history.path.write_bytes(b"not a database")
    with pytest.raises(PlanHistoryError):
        history.record(SHA, [1], None)
    with pytest.raises(PlanHistoryError):
        history.recent()
    assert history.path.read_bytes() == b"not a database"
