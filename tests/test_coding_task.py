"""Remote coding flow: isolated worktree tasks with diff-bound commits."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from max_core.coding_task import CodingTasks, allowed_repos, coding_task_tools
from max_core.tools import ToolError, ToolRisk


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "test_app.py").write_text(
        "from app import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return root


@pytest.fixture
def tasks(tmp_path: Path, repo: Path) -> CodingTasks:
    return CodingTasks(tmp_path / "data", {"proj": repo})


def tools(tasks: CodingTasks) -> dict:
    return {t.name: t for t in coding_task_tools(tasks)}


def test_allowed_repos_only_absolute_git_folders(tmp_path: Path, repo: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    env = {"MAX_CODING_REPOS": f"{repo}{__import__('os').pathsep}{plain}:relative/x"}
    assert allowed_repos(env) == {"proj": repo.resolve()}
    assert allowed_repos({}) == {}


def test_effectful_tools_need_approval(tasks: CodingTasks) -> None:
    risks = {name: t.risk for name, t in tools(tasks).items()}
    for name in ("start", "edit", "write", "verify", "commit", "discard"):
        assert risks[f"coding.task_{name}"] is ToolRisk.EFFECTFUL
    for name in ("list", "read", "search", "diff"):
        assert risks[f"coding.task_{name}"] is ToolRisk.READ_ONLY


def test_full_flow_leaves_owner_checkout_untouched(
    tasks: CodingTasks, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "max_core.coding_task.verify_task", lambda tree, runner, target: "exit_code=0"
    )
    t = tools(tasks)
    task = tasks.start("proj", "Fix add")
    t["coding.task_edit"].handler(
        {"task": task.id, "path": "app.py", "target": "a - b", "replacement": "a + b"}
    )
    out = t["coding.task_verify"].handler({"task": task.id, "runner": "pytest"})
    assert out.startswith("exit_code=0"), out
    shown = t["coding.task_diff"].handler({"task": task.id})
    digest = shown.splitlines()[0].removeprefix("diff_sha256=")
    assert "+    return a + b" in shown
    result = t["coding.task_commit"].handler({"task": task.id, "diff_sha256": digest})
    assert "not pushed" in result
    # Owner's checkout and branch are unchanged; the work is on max/task-<id>.
    assert "a - b" in (repo / "app.py").read_text()
    assert _git(repo, "branch", "--show-current").strip() == "main"
    assert "Fix add" in _git(repo, "log", "-1", "--format=%s", task.branch)
    with pytest.raises(ToolError, match="task_committed"):
        tasks.diff(task.id)


def test_commit_refuses_a_diff_changed_after_review(tasks: CodingTasks) -> None:
    task = tasks.start("proj", "Fix add")
    ws = tasks.workspace(task.id)
    ws.edit({"path": "app.py", "target": "a - b", "replacement": "a + b"})
    _, _, reviewed = tasks.diff(task.id)
    ws.write({"path": "extra.py", "content": "print('sneaky')\n"})
    with pytest.raises(ToolError, match="diff_changed_since_review"):
        tasks.commit(task.id, reviewed)
    with pytest.raises(ToolError, match="invalid_diff_sha256"):
        tasks.commit(task.id, "nope")


def test_unknown_repo_and_paths_outside_worktree_refused(tasks: CodingTasks) -> None:
    with pytest.raises(ToolError, match="repo_not_allowed"):
        tasks.start("../etc", "x")
    task = tasks.start("proj", "x")
    ws = tasks.workspace(task.id)
    for bad in ("../proj/app.py", "/etc/passwd", ".git/config"):
        with pytest.raises(ToolError):
            ws.read_lines({"path": bad})
    with pytest.raises(ToolError, match="invalid_task"):
        tasks.workspace("../../x")


def test_repo_hooks_never_run(tasks: CodingTasks, repo: Path, tmp_path: Path) -> None:
    marker = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    task = tasks.start("proj", "x")
    tasks.workspace(task.id).write({"path": "new.py", "content": "x = 1\n"})
    _, _, digest = tasks.diff(task.id)
    tasks.commit(task.id, digest)
    assert not marker.exists()


def test_discard_removes_worktree_and_branch(tasks: CodingTasks, repo: Path) -> None:
    task = tasks.start("proj", "x")
    tasks.discard(task.id)
    assert not (tasks.root / task.id).exists()
    assert task.branch not in _git(repo, "branch", "--list")
    with pytest.raises(ToolError, match="task_discarded"):
        tasks.workspace(task.id)


@pytest.mark.skipif(sys.platform == "win32", reason="posix paths")
def test_task_list_shows_repos_and_tasks(tasks: CodingTasks) -> None:
    tasks.start("proj", "Fix add")
    out = tools(tasks)["coding.task_list"].handler({})
    assert "repos: proj" in out and "open proj: Fix add" in out


@pytest.mark.parametrize(
    ("payload", "error"),
    [(b"x" * 8100, "split_task_for_full_review"), (b"a\x00b", "binary_diff_not_reviewable")],
)
def test_unreviewable_changes_block_preview_and_commit(
    tasks: CodingTasks, payload: bytes, error: str
) -> None:
    task = tasks.start("proj", "Review the complete patch")
    (tasks.root / task.id / "extra.dat").write_bytes(payload)
    with pytest.raises(ToolError, match=error):
        tools(tasks)["coding.task_diff"].handler({"task": task.id})
    with pytest.raises(ToolError, match=error):
        tasks.commit(task.id, "0" * 64)
