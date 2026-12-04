from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from max_core.background import BackgroundTasks, announcement, task_tools
from max_core.tools import ToolError


def _wait(tasks: BackgroundTasks, status: str, timeout: float = 5.0) -> dict:  # type: ignore[type-arg]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        items = tasks.items()
        if items and items[-1]["status"] == status:
            return items[-1]
        time.sleep(0.01)
    raise AssertionError(f"never reached {status}: {tasks.items()}")


def test_runs_in_background_and_announces_once(tmp_path: Path) -> None:
    gate = threading.Event()

    def runner(task: str) -> str:
        gate.wait(5)
        return f"Found three options for {task}."

    tasks = BackgroundTasks(tmp_path, runner)
    item = tasks.start("cheap flights to Goa")
    assert item["status"] == "queued"
    _wait(tasks, "running")
    assert tasks.pop_finished() == []  # still working: nothing to say yet
    gate.set()
    _wait(tasks, "done")
    (done,) = tasks.pop_finished()
    assert (
        announcement(done) == "Background task done. Found three options for cheap flights to Goa."
    )
    assert tasks.pop_finished() == []
    assert json.loads((tmp_path / "tasks.json").read_text())[0]["announced"] is True
    tasks.close()


def test_failure_is_reported_honestly(tmp_path: Path) -> None:
    def runner(task: str) -> str:
        raise RuntimeError("model_failed")

    tasks = BackgroundTasks(tmp_path, runner)
    tasks.start("summarise my GitHub notifications")
    _wait(tasks, "failed")
    (item,) = tasks.pop_finished()
    assert "didn't finish" in announcement(item) and "RuntimeError" in item["report"]
    tasks.close()


def test_cancel_and_limits(tmp_path: Path) -> None:
    gate = threading.Event()
    tasks = BackgroundTasks(tmp_path, lambda t: (gate.wait(5), "ok")[1])
    first = tasks.start("one")
    _wait(tasks, "running")
    queued = [tasks.start(str(i)) for i in range(4)]
    with pytest.raises(ToolError):
        tasks.start("six")  # at most 5 open
    assert tasks.cancel(queued[0]["id"]) == "cancelled"
    assert tasks.cancel(first["id"]) == "cancelled"
    gate.set()
    for _ in range(500):
        if all(i["status"] != "queued" and i["status"] != "running" for i in tasks.items()):
            break
        time.sleep(0.01)
    statuses = {i["id"]: i["status"] for i in tasks.items()}
    assert statuses[first["id"]] == "cancelled" and statuses[queued[0]["id"]] == "cancelled"
    assert [n for n in statuses.values() if n == "done"] == ["done"] * 3
    with pytest.raises(ToolError):
        tasks.start("   ")
    tasks.close()


def test_restart_marks_unfinished_tasks_failed(tmp_path: Path) -> None:
    (tmp_path / "tasks.json").write_text(
        json.dumps([{"id": "abc123", "task": "x", "status": "running", "announced": False}])
    )
    tasks = BackgroundTasks(tmp_path, lambda t: "ok")
    (item,) = tasks.pop_finished()
    assert item["status"] == "failed" and "closed" in item["report"]
    tasks.close()


def test_tools_start_list_and_no_nesting(tmp_path: Path) -> None:
    tasks = BackgroundTasks(tmp_path, lambda t: "done it")
    tools = {t.name: t for t in task_tools(tasks)}
    assert all(t.risk.value == "read_only" for t in tools.values())
    assert (
        tools["tasks.start"]
        .handler({"task": "compare laptops"})
        .startswith("started background task")
    )
    _wait(tasks, "done")
    assert "compare laptops" in tools["tasks.list"].handler({})
    errors: list[str] = []

    def nested() -> None:
        try:
            tools["tasks.start"].handler({"task": "more"})
        except ToolError as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=nested, name="max-tasks")
    worker.start()
    worker.join()
    assert errors == ["nested_background_task"]
    tasks.close()
