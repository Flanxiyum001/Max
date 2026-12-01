"""Coding tools for the MAX web orb: a scratch workspace plus isolated code runs.

Files live in a per-deployment scratch folder on the web host. Code is never run
on the web host: ``code.run`` dispatches the pre-installed ``max-code-run.yml``
workflow, which executes the script in a throwaway GitHub-hosted VM with no
checkout, no secrets and a GITHUB_TOKEN without permissions. Every run needs the
owner's approval (EFFECTFUL). Output comes back base64-framed from the job log.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from max_core.coding_tools import CodingWorkspace
from max_core.tools import MAX_RESULT_CHARS, Tool, ToolError, ToolParam, ToolRisk, Workspace
from max_core.web.pr_sandbox import _API, _DEFAULT_REPO, GitHubPRSandbox, SandboxError

if TYPE_CHECKING:
    from max_core.web.github_connect import WebGitHubConnector

WORKFLOW = "max-code-run.yml"
MAX_SCRIPT_BYTES = 30_000
_LANGUAGES = {".py": "python", ".js": "node", ".mjs": "node", ".cjs": "node", ".sh": "bash"}
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
_LOG_HOSTS = (
    ".blob.core.windows.net",
    ".githubusercontent.com",
    ".github.com",
    ".actions.githubusercontent.com",
)
_MAX_LOG_BYTES = 2_000_000
_WAIT_SECONDS = 50.0
_POLL_SECONDS = 3.0
_LOG_PREFIX = re.compile(r"^﻿?\d{4}-\d{2}-\d{2}T[0-9:.]+Z ")


def parse_run_log(log: str) -> tuple[int, str] | None:
    """Return (exit_code, output) from a job log, or None if the frame is missing."""
    exit_code: int | None = None
    chunks: list[str] = []
    inside = False
    for raw in log.splitlines():
        line = _LOG_PREFIX.sub("", raw).strip()
        if line.startswith("MAX-CODE-RUN-EXIT "):
            value = line.removeprefix("MAX-CODE-RUN-EXIT ").strip()
            if value.isdigit():
                exit_code = int(value)
        elif line == "MAX-CODE-RUN-BEGIN":
            inside, chunks = True, []
        elif line == "MAX-CODE-RUN-END":
            inside = False
            if exit_code is None:
                return None
            try:
                data = base64.b64decode("".join(chunks), validate=True)
            except (binascii.Error, ValueError):
                return None
            return exit_code, data.decode("utf-8", errors="replace")
        elif inside:
            chunks.append(line)
    return None


class GitHubCodeRunner(GitHubPRSandbox):
    """Dispatches the code-run workflow in one owner-owned repository."""

    def __init__(
        self,
        github: WebGitHubConnector,
        repository: str = _DEFAULT_REPO,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        wait_seconds: float = _WAIT_SECONDS,
        poll_seconds: float = _POLL_SECONDS,
    ) -> None:
        super().__init__(github, transport=transport)
        if not _REPO.fullmatch(repository):
            raise ValueError("invalid_code_run_repository")
        self.repository = repository
        self._wait = wait_seconds
        self._poll = poll_seconds

    def _authorized_token(self) -> str:
        token, owner, _generation = self._identity()
        if self.repository.split("/", 1)[0].lower() != owner.lower():
            raise SandboxError("code_run_repo_owner_not_authorized")
        return token

    async def _default_branch(self, token: str) -> str:
        repo = await self._api(token, "GET", f"/repos/{self.repository}")
        branch = repo.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise SandboxError("code_run_repo_invalid")
        return branch

    async def _preflight(self, token: str) -> str:
        """Checks that run before anything is dispatched; failure means nothing ran."""
        branch = await self._default_branch(token)
        try:
            workflow = await self._api(
                token, "GET", f"/repos/{self.repository}/actions/workflows/{WORKFLOW}"
            )
        except SandboxError as error:
            if error.args[0] == "sandbox_not_installed_or_pr_not_found":
                raise SandboxError("code_run_workflow_not_installed") from None
            raise
        if workflow.get("state") != "active":
            raise SandboxError("code_run_workflow_inactive")
        return branch

    async def _dispatch(self, token: str, branch: str, language: str, script: bytes) -> int:
        response = await self._api(
            token,
            "POST",
            f"/repos/{self.repository}/actions/workflows/{WORKFLOW}/dispatches",
            {
                "ref": branch,
                "return_run_details": True,
                "inputs": {
                    "language": language,
                    "script_b64": base64.b64encode(script).decode("ascii"),
                    "request_id": uuid.uuid4().hex,
                },
            },
        )
        run_id = response.get("workflow_run_id")
        if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
            raise SandboxError("code_run_dispatch_unconfirmed")
        return run_id

    async def _log(self, token: str, run_id: int) -> str:
        jobs = await self._api(token, "GET", f"/repos/{self.repository}/actions/runs/{run_id}/jobs")
        items = jobs.get("jobs")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise SandboxError("code_run_job_missing")
        job_id = items[0].get("id")
        if isinstance(job_id, bool) or not isinstance(job_id, int):
            raise SandboxError("code_run_job_missing")
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=15.0, follow_redirects=False, trust_env=False
            ) as client:
                first = await client.get(
                    f"{_API}/repos/{self.repository}/actions/jobs/{job_id}/logs",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": "Bearer " + token,
                        "X-GitHub-Api-Version": "2026-03-10",
                    },
                )
                if first.status_code == 200:
                    body = first.content
                elif first.status_code in (301, 302, 307, 308):
                    location = first.headers.get("location", "")
                    parts = urlsplit(location)
                    host = (parts.hostname or "").lower()
                    if parts.scheme != "https" or not host.endswith(_LOG_HOSTS):
                        raise SandboxError("code_run_log_redirect_untrusted")
                    # Signed storage URL: never forward the GitHub token.
                    second = await client.get(location)
                    if second.status_code != 200:
                        raise SandboxError("code_run_log_unavailable")
                    body = second.content
                else:
                    raise SandboxError("code_run_log_unavailable")
        except SandboxError:
            raise
        except httpx.HTTPError:
            raise SandboxError("code_run_log_unavailable") from None
        if len(body) > _MAX_LOG_BYTES:
            raise SandboxError("code_run_log_too_large")
        return body.decode("utf-8", errors="replace")

    async def _result(self, token: str, run_id: int, wait: float) -> dict[str, Any]:
        deadline = time.monotonic() + wait
        url = f"https://github.com/{self.repository}/actions/runs/{run_id}"
        while True:
            run = await self._api(token, "GET", f"/repos/{self.repository}/actions/runs/{run_id}")
            if run.get("status") == "completed":
                break
            if time.monotonic() + self._poll > deadline:
                return {"state": "running", "run_id": run_id, "run_url": url}
            await asyncio.sleep(self._poll)
        parsed = parse_run_log(await self._log(token, run_id))
        if parsed is None:
            return {
                "state": "completed",
                "run_id": run_id,
                "run_url": url,
                "conclusion": str(run.get("conclusion") or "unknown"),
                "error": "no_output_captured",
            }
        exit_code, output = parsed
        return {
            "state": "completed",
            "run_id": run_id,
            "run_url": url,
            "exit_code": exit_code,
            "output": output,
        }

    def run(self, language: str, script: bytes) -> dict[str, Any]:
        """Preflight failures return ``state: not_run``; later failures raise."""
        try:
            token = self._authorized_token()
            branch = asyncio.run(self._preflight(token))
        except SandboxError as error:
            return {"state": "not_run", "reason": str(error.args[0])}

        async def go() -> dict[str, Any]:
            run_id = await self._dispatch(token, branch, language, script)
            return await self._result(token, run_id, self._wait)

        return asyncio.run(go())

    def result(self, run_id: int) -> dict[str, Any]:
        token = self._authorized_token()
        return asyncio.run(self._result(token, run_id, wait=0.0))


_NOT_RUN_HELP = {
    "sandbox_github_not_connected": "GitHub is not connected. Say 'connect to GitHub' first.",
    "code_run_repo_owner_not_authorized": (
        "The connected GitHub account does not own the code-run repository (MAX_CODE_RUN_REPO)."
    ),
    "code_run_workflow_not_installed": (
        "The max-code-run.yml workflow is not on the repository's default branch yet."
    ),
    "code_run_workflow_inactive": "The max-code-run.yml workflow is disabled in GitHub Actions.",
}


def _format(result: Mapping[str, Any]) -> str:
    if result.get("state") == "not_run":
        reason = str(result.get("reason"))
        help_text = _NOT_RUN_HELP.get(reason, "GitHub could not be reached.")
        return f"Nothing was run ({reason}). {help_text}"
    if result.get("state") == "running":
        return (
            f"Still running in GitHub Actions (run_id {result['run_id']}). "
            f"Call code.run_result with this run_id to get the output. {result['run_url']}"
        )
    if "error" in result:
        return (
            f"Run finished ({result.get('conclusion')}) but produced no captured output. "
            f"{result['run_url']}"
        )
    header = f"exit_code: {result['exit_code']}  (isolated GitHub Actions run {result['run_url']})"
    return f"{header}\n{result['output']}"[:MAX_RESULT_CHARS]


def web_coding_tools(root: Path, runner: GitHubCodeRunner | None) -> tuple[Tool, ...]:
    """Workspace file tools for the web orb, plus isolated runs when GitHub is connected."""
    root.mkdir(parents=True, exist_ok=True)
    cw = CodingWorkspace(root)
    ws = Workspace(root)
    tools: list[Tool] = [
        Tool(
            "code.list",
            "List files and folders in your coding workspace (path, default '.').",
            ToolRisk.READ_ONLY,
            (ToolParam("path", str, "relative folder, default '.'", required=False),),
            ws.list,
        ),
        Tool(
            "code.read",
            "Read a file in your coding workspace with line numbers.",
            ToolRisk.READ_ONLY,
            (
                ToolParam("path", str, "relative file path"),
                ToolParam("start_line", int, "1-based start line", required=False),
                ToolParam("end_line", int, "1-based end line", required=False),
            ),
            cw.read_lines,
        ),
        Tool(
            "code.search",
            "Search files in your coding workspace for text or a regex.",
            ToolRisk.READ_ONLY,
            (
                ToolParam("pattern", str, "text or regex pattern", max_length=200),
                ToolParam("path", str, "relative directory, default '.'", required=False),
                ToolParam("max_results", int, "max hits (1-80)", required=False),
            ),
            cw.search,
        ),
        Tool(
            "code.write",
            "Create or overwrite a file in your coding workspace.",
            ToolRisk.EFFECTFUL,
            (
                ToolParam("path", str, "relative file path, e.g. prime.py"),
                ToolParam("content", str, "full file contents", max_length=30_000),
                ToolParam("overwrite", bool, "allow overwriting an existing file", required=False),
            ),
            cw.write,
        ),
        Tool(
            "code.edit",
            "Replace one exact, unique block of text in a workspace file.",
            ToolRisk.EFFECTFUL,
            (
                ToolParam("path", str, "relative file path"),
                ToolParam("target", str, "exact existing text to replace", max_length=10_000),
                ToolParam("replacement", str, "replacement text", max_length=10_000),
            ),
            cw.edit,
        ),
    ]
    if runner is not None:

        def run_file(args: Mapping[str, Any]) -> str:
            path = ws.resolve(str(args["path"]))
            language = _LANGUAGES.get(path.suffix.lower())
            if language is None:
                raise ToolError("unsupported_language")
            if not path.is_file():
                raise ToolError("not_a_file")
            script = path.read_bytes()
            if len(script) > MAX_SCRIPT_BYTES:
                raise ToolError("script_too_large")
            try:
                return _format(runner.run(language, script))
            except SandboxError as error:
                raise ToolError(str(error.args[0])) from None

        def run_result(args: Mapping[str, Any]) -> str:
            run_id = args["run_id"]
            if run_id <= 0:
                raise ToolError("invalid_run_id")
            try:
                return _format(runner.result(run_id))
            except SandboxError as error:
                raise ToolError(str(error.args[0])) from None

        tools += [
            Tool(
                "code.run",
                "Run a .py, .js or .sh file from your coding workspace in an isolated, "
                "throwaway GitHub Actions machine (no secrets and no access to your "
                "accounts) and return its output and exit code. Takes 20-60 seconds.",
                ToolRisk.EFFECTFUL,
                (ToolParam("path", str, "relative file path, e.g. prime.py"),),
                run_file,
            ),
            Tool(
                "code.run_result",
                "Get the output of a code.run that was still running.",
                ToolRisk.READ_ONLY,
                (ToolParam("run_id", int, "run_id returned by code.run"),),
                run_result,
            ),
        ]
    return tuple(tools)
