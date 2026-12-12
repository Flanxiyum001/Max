"""Offline verification for approved coding tasks. Never run project code on the host."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from max_core.tools import MAX_RESULT_CHARS, ToolError

_IMAGE = "max-task-verify:1"
_TARGET = re.compile(r"[a-zA-Z0-9_.][a-zA-Z0-9_./-]{0,199}")


def _command(runner: str, target: str) -> list[str]:
    commands = {
        "pytest": ["pytest", "-q", "-p", "no:cacheprovider"],
        "ruff": ["ruff", "check", "--no-cache"],
        "mypy": ["mypy", "--cache-dir=/tmp/mypy"],
    }
    if runner not in commands:
        raise ToolError("runner_not_allowed")
    paths = target.replace("\\", "/").split()
    if len(paths) > 32 or any(
        not _TARGET.fullmatch(path) or ".." in path.split("/") for path in paths
    ):
        raise ToolError("invalid_runner_arg")
    return ["python", "-B", "-m", *commands[runner], *paths]


def _docker(binary: str, *args: str, timeout: int = 10) -> str:
    try:
        result = subprocess.run(
            [binary, "--context", "default", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if args[0] == "logs" else subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env={key: value for key, value in os.environ.items() if not key.startswith("DOCKER_")},
        )
    except subprocess.TimeoutExpired:
        raise ToolError("verification_timeout") from None
    except OSError:
        raise ToolError("verification_unavailable") from None
    if result.returncode:
        raise ToolError("verification_docker_failed")
    return result.stdout.decode("utf-8", errors="replace").strip()


def verify_task(tree: Path, runner: str, target: str) -> str:
    command = _command(runner, target)
    binary = shutil.which("docker")
    if not binary:
        raise ToolError("verification_docker_required")
    root = tree.resolve(strict=True)
    if root != tree.absolute() or any(c in str(root) for c in ',\n\r"'):
        raise ToolError("invalid_verification_path")
    name = "max-verify-" + uuid.uuid4().hex
    started = False
    try:
        _docker(
            binary,
            "run",
            "--detach",
            "--name",
            name,
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--memory=512m",
            "--memory-swap=512m",
            "--cpus=1",
            "--pids-limit=64",
            "--tmpfs=/tmp:rw,noexec,nodev,nosuid,size=64m",
            "--log-driver=local",
            "--log-opt=max-size=64k",
            "--log-opt=max-file=1",
            "--log-opt=compress=false",
            "--mount",
            f"type=bind,source={root},target=/work,readonly,bind-recursive=disabled",
            "--workdir=/work",
            "--env=HOME=/tmp",
            "--env=PYTHONPATH=/work/src",
            "--entrypoint=/usr/bin/timeout",
            _IMAGE,
            "--kill-after=2s",
            "45s",
            *command,
        )
        started = True
        status = _docker(binary, "wait", name, timeout=52)
        if status in {"124", "137"}:
            raise ToolError("verification_timeout_or_limit")
        if not re.fullmatch(r"[0-9]{1,3}", status):
            raise ToolError("verification_invalid_status")
        output = _docker(binary, "logs", "--tail=200", name)
        return f"exit_code={status}\n{output}"[:MAX_RESULT_CHARS]
    finally:
        try:
            _docker(binary, "rm", "--force", name)
        except ToolError:
            if started:
                raise ToolError("verification_cleanup_failed") from None
