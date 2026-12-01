"""Web orb coding tools: scratch workspace plus isolated GitHub Actions code runs."""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from max_core.tools import ToolError, ToolRegistry
from max_core.web.code_runner import (
    WORKFLOW,
    GitHubCodeRunner,
    parse_run_log,
    web_coding_tools,
)

REPO = "owner/max"


class FakeGitHub:
    def __init__(self, token: str | None = "tok", account: str | None = "owner") -> None:
        self._lock = threading.Lock()
        self._token = token
        self._account = account
        self._generation = 1


def framed_log(exit_code: int, output: str) -> str:
    encoded = base64.b64encode(output.encode()).decode()
    lines = [
        "2026-12-02T00:00:01.0000000Z ##[group]Run owner-approved script",
        f"2026-12-02T00:00:02.0000000Z MAX-CODE-RUN-EXIT {exit_code}",
        "2026-12-02T00:00:02.0000000Z MAX-CODE-RUN-BEGIN",
        *(f"2026-12-02T00:00:02.0000000Z {encoded[i : i + 8]}" for i in range(0, len(encoded), 8)),
        "2026-12-02T00:00:02.0000000Z MAX-CODE-RUN-END",
    ]
    return "\n".join(lines)


def github_api(
    *,
    workflow_status: int = 200,
    run_status: str = "completed",
    log_location: str = "https://results.blob.core.windows.net/logs/9.txt",
    log: str | None = None,
    seen: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    log_text = log if log is not None else framed_log(0, "True\n")

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if request.url.host != "api.github.com":
            assert "authorization" not in request.headers  # never forward the token
            return httpx.Response(200, text=log_text)
        if path == f"/repos/{REPO}":
            return httpx.Response(200, json={"default_branch": "max"})
        if path == f"/repos/{REPO}/actions/workflows/{WORKFLOW}":
            return httpx.Response(workflow_status, json={"state": "active"})
        if path.endswith("/dispatches"):
            return httpx.Response(200, json={"workflow_run_id": 7})
        if path == f"/repos/{REPO}/actions/runs/7":
            return httpx.Response(200, json={"status": run_status, "conclusion": "success"})
        if path == f"/repos/{REPO}/actions/runs/7/jobs":
            return httpx.Response(200, json={"jobs": [{"id": 9}]})
        if path == f"/repos/{REPO}/actions/jobs/9/logs":
            return httpx.Response(302, headers={"location": log_location})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def runner(transport: httpx.MockTransport, github: FakeGitHub | None = None) -> GitHubCodeRunner:
    return GitHubCodeRunner(
        github or FakeGitHub(),  # type: ignore[arg-type]
        REPO,
        transport=transport,
        wait_seconds=0.5,
        poll_seconds=0.1,
    )


def test_parse_run_log_reads_framed_output() -> None:
    assert parse_run_log(framed_log(3, "boom\nline 2")) == (3, "boom\nline 2")
    assert parse_run_log("no frame here") is None
    assert parse_run_log("MAX-CODE-RUN-BEGIN\n!!!\nMAX-CODE-RUN-END") is None


def test_run_dispatches_pinned_workflow_and_returns_output() -> None:
    seen: list[httpx.Request] = []
    result = runner(github_api(seen=seen)).run("python", b"print(is_prime(97))")
    assert result["exit_code"] == 0 and result["output"] == "True\n"
    assert result["run_url"] == f"https://github.com/{REPO}/actions/runs/7"
    dispatch = next(r for r in seen if r.url.path.endswith("/dispatches"))
    body = json.loads(dispatch.content)
    assert body["ref"] == "max"
    assert body["inputs"]["language"] == "python"
    assert base64.b64decode(body["inputs"]["script_b64"]) == b"print(is_prime(97))"


def test_slow_run_returns_run_id_for_later() -> None:
    result = runner(github_api(run_status="in_progress")).run("python", b"print(1)")
    assert result == {
        "state": "running",
        "run_id": 7,
        "run_url": f"https://github.com/{REPO}/actions/runs/7",
    }


@pytest.mark.parametrize(
    ("github", "workflow_status", "reason"),
    [
        (FakeGitHub(token=None), 200, "sandbox_github_not_connected"),
        (FakeGitHub(account="someone-else"), 200, "code_run_repo_owner_not_authorized"),
        (FakeGitHub(), 404, "code_run_workflow_not_installed"),
    ],
)
def test_preflight_failures_report_that_nothing_ran(
    github: FakeGitHub, workflow_status: int, reason: str
) -> None:
    seen: list[httpx.Request] = []
    result = runner(github_api(workflow_status=workflow_status, seen=seen), github).run(
        "python", b"print(1)"
    )
    assert result == {"state": "not_run", "reason": reason}
    assert not any(r.url.path.endswith("/dispatches") for r in seen)


def test_untrusted_log_redirect_is_refused() -> None:
    from max_core.web.pr_sandbox import SandboxError

    with pytest.raises(SandboxError, match="code_run_log_redirect_untrusted"):
        runner(github_api(log_location="https://evil.example.com/log")).run("python", b"1")


def tools_by_name(root: Path, run: GitHubCodeRunner | None) -> dict[str, Any]:
    return {tool.name: tool for tool in web_coding_tools(root, run)}


def test_workspace_tools_write_read_edit_and_stay_confined(tmp_path: Path) -> None:
    tools = tools_by_name(tmp_path / "code", None)
    assert "code.run" not in tools  # no GitHub connection: no runner
    tools["code.write"].handler({"path": "prime.py", "content": "def f():\n    return 1\n"})
    assert "return 1" in tools["code.read"].handler({"path": "prime.py"})
    tools["code.edit"].handler(
        {"path": "prime.py", "target": "return 1", "replacement": "return 2"}
    )
    assert "return 2" in (tmp_path / "code" / "prime.py").read_text()
    assert "prime.py" in tools["code.list"].handler({})
    with pytest.raises(ToolError):
        tools["code.read"].handler({"path": "../secret.txt"})


def test_code_run_tool_formats_output_and_rejects_unknown_languages(tmp_path: Path) -> None:
    tools = tools_by_name(tmp_path / "code", runner(github_api()))
    (tmp_path / "code" / "prime.py").write_text("print(True)\n")
    (tmp_path / "code" / "notes.txt").write_text("hi\n")
    out = tools["code.run"].handler({"path": "prime.py"})
    assert out.startswith("exit_code: 0") and "True" in out
    with pytest.raises(ToolError, match="unsupported_language"):
        tools["code.run"].handler({"path": "notes.txt"})


def test_code_run_tool_explains_missing_github(tmp_path: Path) -> None:
    tools = tools_by_name(tmp_path / "code", runner(github_api(), FakeGitHub(token=None)))
    (tmp_path / "code" / "a.py").write_text("print(1)\n")
    out = tools["code.run"].handler({"path": "a.py"})
    assert out.startswith("Nothing was run") and "connect to GitHub" in out


def test_web_session_registers_coding_tools(tmp_path: Path) -> None:
    from max_core.web.app import _default_session

    env = {
        "MAX_DATA_DIR": str(tmp_path),
        "MAX_TRIAL_DESTINATION": "cloud",
        "MAX_TRIAL_CLOUD_ALLOWED": "yes",
        "MAX_TRIAL_ENDPOINT": "https://example.invalid/v1/chat/completions",
        "MAX_TRIAL_MODEL": "m",
        "MAX_TRIAL_API_KEY": "k",
        "MAX_TRIAL_CONTEXT_TOKENS": "32768",
        "MAX_TRIAL_MAX_COST_USD": "0",
        "MAX_TRIAL_INPUT_USD_PER_MILLION": "0",
        "MAX_TRIAL_OUTPUT_USD_PER_MILLION": "0",
    }
    session = _default_session(env)
    try:
        registry: ToolRegistry = session.registry
        assert {"code.read", "code.write", "code.edit", "code.list", "code.search"} <= {
            t.name for t in registry
        }
        assert registry.get("code.run_tests") is None  # never executes on the web host
    finally:
        session.close()
