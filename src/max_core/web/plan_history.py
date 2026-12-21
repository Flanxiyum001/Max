"""Opt-in local source references for the single-owner repository planner."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

from max_core.self_plan import MAX_ISSUES, DocumentName

_LIMIT = 20


class PlanHistoryError(Exception):
    """History storage or metadata was unavailable. Never echo underlying data."""


def _validate(commit: str, issues: list[int], document: str | None) -> None:
    if (
        not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or not isinstance(issues, list)
        or len(issues) > MAX_ISSUES
        or any(type(n) is not int or not 1 <= n <= 9_999_999_999 for n in issues)
        or len(set(issues)) != len(issues)
        or (document is not None and document not in get_args(DocumentName))
    ):
        raise PlanHistoryError


class PlanHistory:
    """Save only the selected source IDs. No plan, prompt, title or token is accepted."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "plan-history.sqlite3"

    def _exists(self) -> bool:
        try:
            self.path.stat()
        except FileNotFoundError:
            return False
        except OSError:
            raise PlanHistoryError from None
        return True

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        try:
            if self.path.is_symlink():
                raise PlanHistoryError
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4096)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS plans (
                        id INTEGER PRIMARY KEY, commit_sha TEXT NOT NULL, issues TEXT NOT NULL,
                        document TEXT, created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
                    )
                """)
                yield db
        except (OSError, sqlite3.Error, ValueError, OverflowError, RecursionError):
            raise PlanHistoryError from None

    def record(self, commit: str, issues: list[int], document: str | None) -> None:
        _validate(commit, issues, document)
        with self._db() as db:
            db.execute(
                "INSERT INTO plans (commit_sha, issues, document) VALUES (?, ?, ?)",
                (commit, json.dumps(issues), document),
            )
            db.execute(
                "DELETE FROM plans WHERE id NOT IN (SELECT id FROM plans ORDER BY id DESC LIMIT ?)",
                (_LIMIT,),
            )

    def recent(self) -> list[dict[str, Any]]:
        if not self._exists():
            return []
        with self._db() as db:
            records = []
            for commit, raw, document, timestamp in db.execute(
                "SELECT commit_sha, issues, document, created_at FROM plans ORDER BY id DESC LIMIT ?",
                (_LIMIT,),
            ):
                if not isinstance(raw, str) or type(timestamp) is not int or timestamp < 0:
                    raise PlanHistoryError
                issues = json.loads(raw)
                _validate(commit, issues, document)
                records.append(
                    {
                        "commit": commit,
                        "issues": issues,
                        "document": document,
                        "created_at": datetime.fromtimestamp(timestamp, UTC).isoformat(),
                    }
                )
            return records

    def clear(self) -> None:
        if self._exists():
            with self._db() as db:
                db.execute("DELETE FROM plans")
