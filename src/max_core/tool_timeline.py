"""Durable, redacted timeline of tool calls (issue #50, first slice).

Every step the tool loop reports (``proposed``, ``denied``, ``failed``,
``executed``) is appended to ``tool-timeline.jsonl`` in the data folder with:

- a sequence number, wall-clock time and a per-turn id, so a client can page
  through it and pick up again after a crash (``events(after=<seq>)``);
- the session id of the MAX instance that wrote it;
- the tool name, status and fixed error code;
- for the outcome of a call, the milliseconds since it was proposed (which
  includes any time spent waiting for the owner's approval).

Arguments, results, prompts and model text are never written: the tool loop's
``ToolStep`` doesn't carry them. Error codes that don't look like fixed codes
are replaced with ``other``. Unknown tool names are not retained. Events are
host-reported observations, not independently verified execution evidence.
The file is capped at about 2 MB with atomic replacement during compaction.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

FILE = "tool-timeline.jsonl"
MAX_BYTES = 2_000_000
PAGE_LIMIT = 200
_CODES = frozenset(
    {
        "unknown_tool",
        "undeclared_tool",
        "malformed_tool_call",
        "missing_argument",
        "unknown_argument",
        "argument_type",
        "arguments_not_object",
        "argument_too_long",
        "owner_denied",
        "tool_timeout",
        "network_error",
        "tool_failed",
        "other",
        "github_invalid_arguments",
        "target_not_found",
        "plan_and_self_prompt_required",
        "turn_deadline_exceeded",
        "effectful_outcome_uncertain",
        "repeated_tool_failure",
        "invalid_arguments",
        "permission_denied",
        "not_found",
        "tool_unavailable",
    }
)
_FILE_LOCK = threading.RLock()
_IDENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NAME = re.compile(r"^[A-Za-z0-9_.:<>-]{1,100}$")
_STATUSES = {"proposed", "denied", "failed", "executed"}


def _ident(value: str | None) -> str:
    return value if isinstance(value, str) and _IDENT.fullmatch(value) else uuid.uuid4().hex[:12]


def _safe_code(value: object) -> str:
    return value if isinstance(value, str) and value in _CODES else "other"


def _safe_name(name: object, code: object) -> str:
    if code == "unknown_tool":
        return "<unrecognized>"
    return name if isinstance(name, str) and _NAME.fullmatch(name) else "other"


def _decode(line: str) -> dict[str, Any] | None:
    """Never re-export unexpected fields or malformed entries from a local file."""
    try:
        raw = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    seq, stamp = raw.get("seq"), raw.get("ts")
    session, turn, status = raw.get("session"), raw.get("turn"), raw.get("status")
    if (
        type(seq) is not int
        or not 1 <= seq <= 2**63 - 1
        or not isinstance(stamp, (int, float))
        or isinstance(stamp, bool)
        or not 0 <= stamp <= 253402300800
        or not math.isfinite(stamp)
        or not isinstance(session, str)
        or not _IDENT.fullmatch(session)
        or not isinstance(turn, str)
        or not _IDENT.fullmatch(turn)
        or not isinstance(status, str)
        or status not in _STATUSES | {"other"}
    ):
        return None
    code = raw.get("error")
    event: dict[str, Any] = {
        "seq": seq,
        "ts": stamp,
        "session": session,
        "turn": turn,
        "tool": _safe_name(raw.get("tool"), code),
        "status": status,
    }
    if code is not None:
        event["error"] = _safe_code(code)
    duration = raw.get("ms")
    if type(duration) is int and 0 <= duration <= 86_400_000:
        event["ms"] = duration
    return event


class ToolTimeline:
    def __init__(self, data_dir: Path, session_id: str | None = None) -> None:
        self._path = Path(data_dir) / FILE
        self.session_id = _ident(session_id)
        self._lock = _FILE_LOCK
        with self._lock:
            self._seq = self._last_seq()

    def _tail_lines(self, capacity: int) -> list[str]:
        try:
            with self._path.open("rb") as file:
                file.seek(0, 2)
                offset = max(0, file.tell() - capacity)
                file.seek(offset)
                raw = file.read(capacity)
            if offset:
                raw = raw.partition(b"\n")[2]
            return raw.decode("utf-8", "replace").splitlines()
        except OSError:
            return []

    def _last_seq(self) -> int:
        for capacity in (4096, MAX_BYTES):
            numbers = [
                event["seq"]
                for line in self._tail_lines(capacity)
                if (event := _decode(line)) is not None
            ]
            if numbers:
                return int(max(numbers))
        return 0

    def _append(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._seq = max(self._seq, self._last_seq()) + 1
            event = {"seq": self._seq, **event}
            line = (json.dumps(event, separators=(",", ":")) + "\n").encode()
            if len(line) + 1 > MAX_BYTES:
                return
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                if self._path.exists() and self._path.stat().st_size + len(line) + 1 > MAX_BYTES:
                    # Keep a bounded recent tail; replace atomically.
                    kept: list[bytes] = []
                    size = 0
                    for raw in reversed(self._tail_lines(MAX_BYTES)):
                        old = _decode(raw)
                        if old is None:
                            continue
                        encoded = (json.dumps(old, separators=(",", ":")) + "\n").encode()
                        if size + len(encoded) > min(MAX_BYTES // 2, MAX_BYTES - len(line) - 1):
                            break
                        kept.append(encoded)
                        size += len(encoded)
                    temp: Path | None = None
                    try:
                        with tempfile.NamedTemporaryFile(
                            dir=self._path.parent, delete=False
                        ) as file:
                            temp = Path(file.name)
                            for encoded in reversed(kept):
                                file.write(encoded)
                            file.flush()
                            os.fsync(file.fileno())
                        os.replace(temp, self._path)
                    finally:
                        if temp is not None:
                            temp.unlink(missing_ok=True)
                torn_tail = False
                if self._path.exists() and self._path.stat().st_size:
                    with self._path.open("rb") as previous:
                        previous.seek(-1, 2)
                        torn_tail = previous.read(1) != b"\n"
                with self._path.open("ab") as file:
                    if torn_tail:
                        file.write(b"\n")
                    file.write(line)
            except OSError:
                pass  # the timeline never breaks a turn

    def recorder(
        self, inner: Callable[[Any], None] | None, turn_id: str | None = None
    ) -> Callable[[Any], None]:
        """Wrap a tool-loop ``on_step`` callback; one recorder per turn."""
        turn = _ident(turn_id)
        started: dict[str, list[float]] = {}

        def on_step(step: Any) -> None:
            try:
                name = str(step.tool_name)
                name = _safe_name(name, step.error_code)
                status = str(step.status)
                status = status if status in _STATUSES else "other"
                code = step.error_code
                event: dict[str, Any] = {
                    "ts": round(time.time(), 3),
                    "session": self.session_id,
                    "turn": turn,
                    "tool": name,
                    "status": status,
                }
                if code is not None:
                    event["error"] = _safe_code(code)
                now = time.monotonic()
                if status == "proposed":
                    started.setdefault(name, []).append(now)
                elif started.get(name):
                    # Same tool proposed twice in a turn: outcomes match in order.
                    event["ms"] = round((now - started[name].pop(0)) * 1000)
                self._append(event)
            except Exception:
                pass
            if inner is not None:
                inner(step)

        return on_step

    def events(self, after: int = 0, limit: int = 50) -> dict[str, Any]:
        """Events with ``seq > after``, oldest first; ``next`` is the cursor to pass back."""
        limit = max(1, min(int(limit), PAGE_LIMIT))
        out: list[dict[str, Any]] = []
        with self._lock:
            lines = self._tail_lines(MAX_BYTES)
        cursor = after
        for line in lines:
            event = _decode(line)
            if event is not None and event["seq"] > cursor:
                out.append(event)
                cursor = event["seq"]
                if len(out) >= limit:
                    break
        return {"events": out, "next": out[-1]["seq"] if out else after}


__all__ = ["ToolTimeline"]
