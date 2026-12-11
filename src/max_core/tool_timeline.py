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
are replaced with ``other``. Events come only from the host's tool loop, so
model text can't add or fake an entry. The file is capped at about 2 MB; when
it fills, the older half is dropped.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

FILE = "tool-timeline.jsonl"
MAX_BYTES = 2_000_000
PAGE_LIMIT = 200
_CODE = re.compile(r"^[a-z0-9_]{1,60}$")
_NAME = re.compile(r"^[A-Za-z0-9_.:<>-]{1,100}$")
_STATUSES = {"proposed", "denied", "failed", "executed"}


class ToolTimeline:
    def __init__(self, data_dir: Path, session_id: str | None = None) -> None:
        self._path = Path(data_dir) / FILE
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        self._seq = self._last_seq()

    def _last_seq(self) -> int:
        try:
            with self._path.open("rb") as file:
                file.seek(0, 2)
                file.seek(max(0, file.tell() - 4096))
                tail = file.read().decode("utf-8", "ignore").strip().splitlines()
            return int(json.loads(tail[-1])["seq"]) if tail else 0
        except (OSError, ValueError, KeyError, IndexError):
            return 0

    def _append(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._seq += 1
            event = {"seq": self._seq, **event}
            line = json.dumps(event, separators=(",", ":")) + "\n"
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                if self._path.exists() and self._path.stat().st_size + len(line) > MAX_BYTES:
                    lines = self._path.read_text(encoding="utf-8").splitlines(keepends=True)
                    self._path.write_text("".join(lines[len(lines) // 2 :]), encoding="utf-8")
                with self._path.open("a", encoding="utf-8") as file:
                    file.write(line)
            except OSError:
                pass  # the timeline never breaks a turn

    def recorder(
        self, inner: Callable[[Any], None] | None, turn_id: str | None = None
    ) -> Callable[[Any], None]:
        """Wrap a tool-loop ``on_step`` callback; one recorder per turn."""
        turn = turn_id or uuid.uuid4().hex[:12]
        started: dict[str, list[float]] = {}

        def on_step(step: Any) -> None:
            try:
                name = str(step.tool_name)
                name = name if _NAME.fullmatch(name) else "other"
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
                    event["error"] = code if _CODE.fullmatch(str(code)) else "other"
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
            try:
                lines = self._path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and int(event.get("seq", 0)) > after:
                out.append(event)
                if len(out) >= limit:
                    break
        return {"events": out, "next": out[-1]["seq"] if out else after}


__all__ = ["ToolTimeline"]
