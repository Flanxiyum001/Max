"""Remote coding flow: isolated, owner-approved coding tasks on the owner's PC.

The owner (often from the phone, through the web orb or a channel) asks MAX to
change one of their own repositories. Each task gets its own ``git worktree`` on
a fresh ``max/task-<id>`` branch, so the owner's checkout is never touched.

* Only repositories listed in ``MAX_CODING_REPOS`` (``os.pathsep``-separated
  absolute paths) can be used; the model names them by folder name.
* Reads go through ``CodingWorkspace`` (no dotfiles, secrets, traversal or
  symlink escape). Edits, test runs and commits are EFFECTFUL, so each needs
  the owner's MAX Trust approval.
* ``coding.task_commit`` must carry the SHA-256 of the diff the owner was shown
  by ``coding.task_diff``; any later change invalidates it.
* Commits run with hooks and signing disabled and are never pushed or merged.
  Opening a draft PR stays a separate, explicit owner step.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from max_core.coding_tools import CodingWorkspace
from max_core.task_sandbox import verify_task
from max_core.tools import MAX_RESULT_CHARS, Tool, ToolError, ToolParam, ToolRisk

_TASK_ID = re.compile(r"[0-9a-f]{12}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_MAX_TASKS = 8
_MAX_DIFF_BYTES = 400_000
# Never let repository config run code during MAX's own git calls.
_SAFE_GIT = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "commit.gpgSign=false",
    "-c", "core.fsmonitor=false",
    "-c", "protocol.allow=never",
)  # fmt: skip


@dataclass
class CodingTask:
    id: str
    repo: str
    title: str
    branch: str
    base: str
    created: float
    state: str = "open"  # open | committed | discarded
    commit: str = ""


def allowed_repos(env: Mapping[str, str]) -> dict[str, Path]:
    """Folder name -> resolved repo root, for each valid ``MAX_CODING_REPOS`` entry."""
    repos: dict[str, Path] = {}
    for raw in env.get("MAX_CODING_REPOS", "").split(os.pathsep):
        raw = raw.strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute():
            continue
        path = path.resolve()
        if path == Path.home().resolve() or path == Path(path.anchor):
            continue
        if (path / ".git").exists() and path.name not in repos:
            repos[path.name] = path
    return repos


def _git(cwd: Path, *args: str, timeout: float = 30) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", *_SAFE_GIT, *args],
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
            env=env,
        )
    except UnicodeDecodeError:
        raise ToolError("git_output_not_utf8") from None
    except subprocess.TimeoutExpired:
        raise ToolError("git_timeout") from None
    except OSError:
        raise ToolError("git_unavailable") from None
    if proc.returncode != 0:
        raise ToolError("git_failed")
    return proc.stdout


class CodingTasks:
    """Durable task records plus their worktrees under ``data_dir/coding-tasks``."""

    def __init__(self, data_dir: Path, repos: Mapping[str, Path]) -> None:
        self.root = data_dir / "coding-tasks"
        self.repos = dict(repos)
        self._index = self.root / "tasks.json"
        self._lock = threading.Lock()

    # -- storage -------------------------------------------------------------
    def _load(self) -> dict[str, CodingTask]:
        try:
            raw = json.loads(self._index.read_text(encoding="utf-8"))
            return {t["id"]: CodingTask(**t) for t in raw}
        except (OSError, ValueError, TypeError, KeyError):
            return {}

    def _save(self, tasks: Mapping[str, CodingTask]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._index.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(t) for t in tasks.values()]), encoding="utf-8")
        tmp.replace(self._index)

    def _open(self, task_id: str) -> tuple[CodingTask, Path]:
        if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
            raise ToolError("invalid_task")
        task = self._load().get(task_id)
        if task is None:
            raise ToolError("unknown_task")
        if task.state != "open":
            raise ToolError(f"task_{task.state}")
        tree = self.root / task.id
        if not tree.is_dir():
            raise ToolError("worktree_missing")
        return task, tree

    def verify(self, task_id: str, runner: str, target: str) -> str:
        _, tree = self._open(task_id)
        return verify_task(tree, runner, target)

    def workspace(self, task_id: str) -> CodingWorkspace:
        return CodingWorkspace(self._open(task_id)[1])

    # -- lifecycle -----------------------------------------------------------
    def start(self, repo: str, title: str) -> CodingTask:
        source = self.repos.get(repo)
        if source is None:
            raise ToolError("repo_not_allowed")
        title = " ".join(str(title).split())[:120]
        if not title:
            raise ToolError("empty_title")
        with self._lock:
            tasks = self._load()
            if sum(t.state == "open" for t in tasks.values()) >= _MAX_TASKS:
                raise ToolError("too_many_open_tasks")
            task_id = uuid.uuid4().hex[:12]
            branch = f"max/task-{task_id}"
            base = _git(source, "rev-parse", "HEAD").strip()
            self.root.mkdir(parents=True, exist_ok=True)
            _git(source, "worktree", "add", "-q", "-b", branch, str(self.root / task_id), base)
            task = CodingTask(task_id, repo, title, branch, base, time.time())
            tasks[task_id] = task
            self._save(tasks)
            return task

    def diff(self, task_id: str) -> tuple[str, str, str]:
        """(stat, patch, sha256) of everything changed in the worktree vs. its base."""
        task, tree = self._open(task_id)
        _git(tree, "add", "-A", "--", ".", ":(exclude,glob)**/__pycache__/**")
        flags = (
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
            "--full-index",
        )
        stats = _git(tree, *flags, "--numstat", "-z", task.base)
        if any(row.startswith("-\t-\t") for row in stats.split("\0")):
            raise ToolError("binary_diff_not_reviewable")
        patch = _git(tree, *flags, task.base)
        if len(patch.encode()) > _MAX_DIFF_BYTES:
            raise ToolError("diff_too_large")
        stat = _git(tree, *flags, "--stat", task.base)
        digest = hashlib.sha256(patch.encode()).hexdigest()
        if len(f"diff_sha256={digest}\n{stat}\n{patch}") > MAX_RESULT_CHARS:
            raise ToolError("split_task_for_full_review")
        return stat, patch, digest

    def commit(self, task_id: str, diff_sha256: str) -> CodingTask:
        if not isinstance(diff_sha256, str) or _SHA.fullmatch(diff_sha256) is None:
            raise ToolError("invalid_diff_sha256")
        with self._lock:
            task, tree = self._open(task_id)
            _, patch, digest = self.diff(task_id)
            if not patch:
                raise ToolError("nothing_to_commit")
            if digest != diff_sha256:
                raise ToolError("diff_changed_since_review")
            _git(
                tree,
                "-c", "user.name=MAX",
                "-c", "user.email=max@localhost",
                "commit", "-q", "--no-verify", "-m", f"{task.title}\n\nMAX coding task {task.id}",
            )  # fmt: skip
            tasks = self._load()
            task = tasks[task_id]
            task.state, task.commit = "committed", _git(tree, "rev-parse", "HEAD").strip()
            self._save(tasks)
            return task

    def discard(self, task_id: str) -> CodingTask:
        with self._lock:
            task, tree = self._open(task_id)
            source = self.repos.get(task.repo)
            if source is not None:
                _git(source, "worktree", "remove", "--force", str(tree))
                _git(source, "branch", "-q", "-D", task.branch)
            tasks = self._load()
            tasks[task_id].state = "discarded"
            self._save(tasks)
            return tasks[task_id]

    def listing(self) -> list[CodingTask]:
        return sorted(self._load().values(), key=lambda t: t.created, reverse=True)


def coding_task_tools(tasks: CodingTasks) -> tuple[Tool, ...]:
    task_param = ToolParam("task", str, "task id from coding.task_start", max_length=12)

    def start(args: Mapping[str, Any]) -> str:
        task = tasks.start(args["repo"], args["title"])
        return (
            f"task {task.id} on branch {task.branch} in {task.repo} "
            f"(base {task.base[:12]}). Edit with coding.task_edit, check with "
            "coding.task_verify, then show coding.task_diff before committing."
        )

    def listing(_: Mapping[str, Any]) -> str:
        rows = [
            f"{t.id} {t.state} {t.repo}: {t.title}" + (f" @{t.commit[:12]}" if t.commit else "")
            for t in tasks.listing()[:20]
        ]
        repos = ", ".join(sorted(tasks.repos)) or "(none configured)"
        return f"repos: {repos}\n" + ("\n".join(rows) or "(no tasks)")

    def read(args: Mapping[str, Any]) -> str:
        return tasks.workspace(args["task"]).read_lines(args)

    def search(args: Mapping[str, Any]) -> str:
        return tasks.workspace(args["task"]).search(args)

    def edit(args: Mapping[str, Any]) -> str:
        return tasks.workspace(args["task"]).edit(args)

    def write(args: Mapping[str, Any]) -> str:
        return tasks.workspace(args["task"]).write(args)

    def verify(args: Mapping[str, Any]) -> str:
        return tasks.verify(args["task"], args.get("runner", "pytest"), args.get("target", ""))

    def diff(args: Mapping[str, Any]) -> str:
        stat, patch, digest = tasks.diff(args["task"])
        if not patch:
            return "no changes yet"
        head = f"diff_sha256={digest}\n{stat}\n"
        return head + patch

    def commit(args: Mapping[str, Any]) -> str:
        task = tasks.commit(args["task"], args["diff_sha256"])
        return f"committed {task.commit[:12]} on {task.branch} (not pushed)"

    def discard(args: Mapping[str, Any]) -> str:
        task = tasks.discard(args["task"])
        return f"discarded task {task.id}; worktree and branch removed"

    path = ToolParam("path", str, "relative file path")
    return (
        Tool(
            "coding.task_start",
            "Start an isolated coding task (own git worktree and branch) in an allowed repo.",
            ToolRisk.EFFECTFUL,
            (
                ToolParam("repo", str, "repo folder name from coding.task_list", max_length=100),
                ToolParam("title", str, "one-line goal, used as the commit title", max_length=120),
            ),
            start,
        ),
        Tool(
            "coding.task_list",
            "List allowed repos and coding tasks.",
            ToolRisk.READ_ONLY,
            (),
            listing,
        ),
        Tool(
            "coding.task_read",
            "Read a file in a coding task's worktree with line numbers.",
            ToolRisk.READ_ONLY,
            (
                task_param,
                path,
                ToolParam("start_line", int, "1-based start line", required=False),
                ToolParam("end_line", int, "1-based end line", required=False),
            ),
            read,
        ),
        Tool(
            "coding.task_search",
            "Search files in a coding task's worktree.",
            ToolRisk.READ_ONLY,
            (
                task_param,
                ToolParam("pattern", str, "text or regex", max_length=200),
                ToolParam("path", str, "relative directory, default '.'", required=False),
                ToolParam("max_results", int, "max hits (1-80)", required=False),
            ),
            search,
        ),
        Tool(
            "coding.task_edit",
            "Replace an exact unique block in a file of a coding task's worktree.",
            ToolRisk.EFFECTFUL,
            (
                task_param,
                path,
                ToolParam("target", str, "exact existing text", max_length=20_000),
                ToolParam("replacement", str, "new text", max_length=20_000),
            ),
            edit,
        ),
        Tool(
            "coding.task_write",
            "Create a file in a coding task's worktree.",
            ToolRisk.EFFECTFUL,
            (
                task_param,
                path,
                ToolParam("content", str, "file content", max_length=60_000),
                ToolParam("overwrite", bool, "replace an existing file", required=False),
            ),
            write,
        ),
        Tool(
            "coding.task_verify",
            "Run pytest, ruff or mypy in an offline read-only Docker container.",
            ToolRisk.EFFECTFUL,
            (
                task_param,
                ToolParam("runner", str, "pytest, ruff or mypy", required=False, max_length=10),
                ToolParam("target", str, "optional relative paths", required=False),
            ),
            verify,
        ),
        Tool(
            "coding.task_diff",
            "Show the task's full diff and its diff_sha256; show it to the owner before commit.",
            ToolRisk.READ_ONLY,
            (task_param,),
            diff,
        ),
        Tool(
            "coding.task_commit",
            "Commit the reviewed diff on the task branch (never pushed). Needs diff_sha256.",
            ToolRisk.EFFECTFUL,
            (task_param, ToolParam("diff_sha256", str, "from coding.task_diff", max_length=64)),
            commit,
        ),
        Tool(
            "coding.task_discard",
            "Delete a task's worktree and branch.",
            ToolRisk.EFFECTFUL,
            (task_param,),
            discard,
        ),
    )
