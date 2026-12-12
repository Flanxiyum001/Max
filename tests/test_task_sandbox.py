"""Verification boundary tests. The Docker job additionally exercises real isolation."""

import os
from pathlib import Path

import pytest

from max_core import task_sandbox
from max_core.tools import MAX_RESULT_CHARS, ToolError


@pytest.mark.parametrize("target", ["../outside", "/absolute", "--config", "@args", "C:\\test"])
def test_invalid_target(tmp_path: Path, target: str) -> None:
    with pytest.raises(ToolError, match="invalid_runner_arg"):
        task_sandbox.verify_task(tmp_path, "pytest", target)


def test_no_host_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(task_sandbox.shutil, "which", lambda name: None)
    with pytest.raises(ToolError, match="verification_docker_required"):
        task_sandbox.verify_task(tmp_path, "pytest", "")


@pytest.mark.parametrize("fail", [True, False])
def test_limits_and_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail: bool) -> None:
    calls = []

    def docker(binary: str, *args: str, timeout: int = 10) -> str:
        calls.append(args)
        if args[0] == "wait":
            if fail:
                raise ToolError("verification_timeout")
            return "1"
        return "a" * 10000

    monkeypatch.setattr(task_sandbox.shutil, "which", lambda name: "/bin/docker")
    monkeypatch.setattr(task_sandbox, "_docker", docker)
    if fail:
        with pytest.raises(ToolError, match="verification_timeout"):
            task_sandbox.verify_task(tmp_path, "ruff", "src")
    else:
        result = task_sandbox.verify_task(tmp_path, "ruff", "src")
        assert result.startswith("exit_code=1") and len(result) == MAX_RESULT_CHARS
    assert {"--network=none", "--read-only", "--pull=never", "--pids-limit=64"} <= set(calls[0])
    assert calls[-1] == ("rm", "--force", calls[0][3])


@pytest.mark.skipif(os.getenv("MAX_TEST_DOCKER") != "1", reason="requires local verifier image")
def test_live_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Capture Docker startup diagnostics in this disposable CI fixture only.
    monkeypatch.setattr(task_sandbox.subprocess, "DEVNULL", None)
    monkeypatch.setenv("MAX_HOST_ONLY", "private")
    tmp_path.chmod(0o755)
    (tmp_path / "test_boundary.py").write_text(
        "import os, pathlib, socket, pytest\n"
        "def test_limits():\n"
        "    assert os.getuid() == 65534\n"
        "    assert 'MAX_HOST_ONLY' not in os.environ\n"
        "    assert {name for _, name in socket.if_nameindex()} == {'lo'}\n"
        "    with pytest.raises(OSError): pathlib.Path('changed').touch()\n"
        "    with pytest.raises(OSError): pathlib.Path('/changed').touch()\n"
    )
    out = task_sandbox.verify_task(tmp_path, "pytest", "")
    assert out.startswith("exit_code=0") and "1 passed" in out, out
    assert not (tmp_path / "changed").exists()
    (tmp_path / "test_boundary.py").write_text("def test_failure(): assert False\n")
    assert task_sandbox.verify_task(tmp_path, "pytest", "").startswith("exit_code=1")
