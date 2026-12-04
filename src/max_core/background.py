"""Background tasks: "look into X and tell me when it's done".

The owner (through the model) hands MAX a multi-step task. It runs on its own
worker thread as a separate tool-loop turn while the conversation carries on,
then the result is announced. Background tasks can only use tools that just
read (web search, reading pages, GitHub reads, weather, memory recall...).
Anything that would change something is refused by the host, and the report
says what still needs the owner's go-ahead.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import queue
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from max_core.tools import Tool, ToolError, ToolParam, ToolRisk

log = logging.getLogger(__name__)

MAX_KEPT = 50
MAX_OPEN = 5
MAX_REPORT_CHARS = 1500


def _now() -> str:
    return _dt.datetime.now().astimezone().replace(microsecond=0).isoformat()


class BackgroundTasks:
    """Queue + one worker. ``runner(task_text) -> report`` does the actual work."""

    def __init__(self, data_dir: Path, runner: Callable[[str], str]) -> None:
        self._path = data_dir / "tasks.json"
        self._runner = runner
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._items = self._load()
        for item in self._items:
            if item["status"] in {"queued", "running"}:
                # MAX was closed mid-task: say so rather than pretend it finished.
                item.update(status="failed", report="MAX was closed before this finished.")
                item["announced"] = False
        self._save()
        self._worker = threading.Thread(target=self._work, name="max-tasks", daemon=True)
        self._worker.start()

    # --- storage -----------------------------------------------------------------
    def _load(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [d for d in data if isinstance(d, dict) and "id" in d][-MAX_KEPT:]

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._items[-MAX_KEPT:], indent=1), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            log.warning("background tasks: could not save")

    def _find(self, task_id: str) -> dict[str, Any]:
        for item in self._items:
            if item["id"] == task_id:
                return item
        raise ToolError("not_found")

    # --- API ---------------------------------------------------------------------
    def start(self, text: str) -> dict[str, Any]:
        text = " ".join(text.split())
        if not text:
            raise ToolError("empty_task")
        with self._lock:
            if sum(i["status"] in {"queued", "running"} for i in self._items) >= MAX_OPEN:
                raise ToolError("too_many_tasks")
            item: dict[str, Any] = {
                "id": uuid.uuid4().hex[:6],
                "task": text[:500],
                "status": "queued",
                "created": _now(),
                "report": "",
                "announced": False,
            }
            self._items.append(item)
            self._save()
        self._queue.put(item["id"])
        return dict(item)

    def cancel(self, task_id: str) -> str:
        with self._lock:
            item = self._find(task_id)
            if item["status"] not in {"queued", "running"}:
                return f"already {item['status']}"
            item.update(status="cancelled", announced=True, finished=_now())
            self._save()
        return "cancelled"

    def items(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(i) for i in self._items]

    def pop_finished(self) -> list[dict[str, Any]]:
        """Finished tasks not yet announced (marks them announced)."""
        with self._lock:
            out = [
                i for i in self._items if i["status"] in {"done", "failed"} and not i["announced"]
            ]
            for item in out:
                item["announced"] = True
            if out:
                self._save()
            return [dict(i) for i in out]

    def close(self) -> None:
        self._queue.put(None)

    # --- worker ------------------------------------------------------------------
    def _work(self) -> None:
        while True:
            task_id = self._queue.get()
            if task_id is None:
                return
            with self._lock:
                try:
                    item = self._find(task_id)
                except ToolError:
                    continue
                if item["status"] != "queued":
                    continue  # cancelled while waiting
                item["status"] = "running"
                self._save()
                text = item["task"]
            try:
                report, status = self._runner(text).strip(), "done"
                if not report:
                    report, status = "I couldn't get a result for that.", "failed"
            except Exception as exc:
                log.warning("background task failed", exc_info=True)
                report, status = f"It failed ({type(exc).__name__}).", "failed"
            with self._lock:
                if item["status"] == "running":  # not cancelled meanwhile
                    item.update(status=status, report=report[:MAX_REPORT_CHARS], finished=_now())
                    self._save()


def _line(item: Mapping[str, Any]) -> str:
    report = f": {item['report'][:300]}" if item.get("report") else ""
    return f"[{item['id']}] {item['status']} - {item['task'][:120]}{report}"


def _start(tasks: BackgroundTasks, text: str) -> dict[str, Any]:
    if threading.current_thread().name == "max-tasks":
        raise ToolError("nested_background_task")  # a task may not spawn more tasks
    return tasks.start(text)


def task_tools(tasks: BackgroundTasks) -> list[Tool]:
    return [
        Tool(
            "tasks.start",
            "Hand off a multi-step task to work on in the background while the "
            "conversation continues (e.g. research, comparing options, summarising "
            "pages or GitHub activity); the owner hears the result when it is done. "
            "Background work can only read and look things up, never change anything. "
            "Use it when the owner says 'in the background', 'let me know when done', "
            "or the task needs many lookups.",
            ToolRisk.READ_ONLY,
            (ToolParam("task", str, "the full task, self-contained", max_length=500),),
            lambda a: "started background task " + _line(_start(tasks, a["task"])),
        ),
        Tool(
            "tasks.list",
            "List background tasks with their status and results.",
            ToolRisk.READ_ONLY,
            (),
            lambda _: "\n".join(_line(i) for i in tasks.items()[-10:]) or "no background tasks",
        ),
        Tool(
            "tasks.cancel",
            "Cancel a queued or running background task by id.",
            ToolRisk.READ_ONLY,
            (ToolParam("id", str, "task id", max_length=8),),
            lambda a: tasks.cancel(a["id"]),
        ),
    ]


def announcement(item: Mapping[str, Any]) -> str:
    if item["status"] == "done":
        return f"Background task done. {item['report']}"
    return f"Background task “{item['task'][:80]}” didn't finish. {item['report']}"


__all__ = ["BackgroundTasks", "announcement", "task_tools"]
