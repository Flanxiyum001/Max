"""Hosted GitHub OAuth flow and MCP tool-approval security regressions."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from max_core.mcp_discovery import MCPConnection, ObservedTool
from max_core.tools import ToolError, ToolRisk
from max_core.web.app import create_app
from max_core.web.github_connect import (
    GitHubConnectionError,
    WebGitHubConnector,
    github_connect_intent,
)

CONFIG = {
    "MAX_WEB_PASSCODE": "correct horse battery",
    "MAX_WEB_INSECURE_COOKIE": "yes",
    "MAX_GITHUB_OAUTH_CLIENT_ID": "Ov23lixxxxxxxx123456",
    "MAX_GITHUB_OAUTH_CLIENT_SECRET": "test-secret-never-leaks",
    "MAX_GITHUB_OAUTH_CALLBACK_URL": "https://max.example.test/api/connect/github/callback",
}


def observation(*, nested: bool = False) -> ObservedTool:
    schema = {
        "type": "object",
        "properties": {
            "query": {"type": "object" if nested else "string"},
        },
        "required": ["query"],
    }
    encoded = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    return ObservedTool(
        "github",
        "unexpected_tool" if nested else "search_code",
        encoded,
        hashlib.sha256(encoded.encode()).hexdigest(),
        True,
    )


def authed(client: TestClient) -> None:
    assert (
        client.post("/api/login", json={"passcode": CONFIG["MAX_WEB_PASSCODE"]}).status_code == 200
    )


def test_owner_voice_command_routes_to_oauth_intent_without_model() -> None:
    assert github_connect_intent("Max, connect to GitHub") == "connect"
    assert github_connect_intent("MAX, please set up GitHub") == "connect"
    assert github_connect_intent("MAX disconnect GitHub") == "disconnect"
    assert github_connect_intent("How do I write a GitHub action?") is None
    app = create_app(CONFIG, session_factory=lambda: None)
    client = TestClient(app)
    assert client.post("/api/ask", json={"text": "MAX, connect to GitHub"}).status_code == 401
    authed(client)
    job_id = client.post("/api/ask", json={"text": "MAX connect to GitHub"}).json()["job"]
    result = client.get(f"/api/job/{job_id}").json()
    assert result["status"] == "done"
    assert result["connect"] == {"service": "github", "action": "authorize"}
    assert "Approve the GitHub authorization" in result["answer"]


def test_no_oauth_app_configuration_never_fabricates_working_connection() -> None:
    client = TestClient(
        create_app(
            {"MAX_WEB_PASSCODE": CONFIG["MAX_WEB_PASSCODE"], "MAX_WEB_INSECURE_COOKIE": "yes"},
            session_factory=lambda: None,
        )
    )
    authed(client)
    job = client.post("/api/ask", json={"text": "connect to GitHub"}).json()["job"]
    result = client.get(f"/api/job/{job}").json()
    assert result["connect"] == {"service": "github", "action": "needs_configuration"}
    assert "public HTTPS address" in result["answer"]
    assert client.post("/api/connect/github/start").status_code == 503
    assert client.get("/api/state").json()["github"]["configured"] is False


def test_server_only_oauth_state_pkce_and_callback_validation() -> None:
    connector = WebGitHubConnector(CONFIG)
    url = connector.start()
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.hostname, parsed.path) == (
        "https",
        "github.com",
        "/login/oauth/authorize",
    )
    query = parse_qs(parsed.query)
    assert query["redirect_uri"] == [CONFIG["MAX_GITHUB_OAUTH_CALLBACK_URL"]]
    assert query["scope"] == ["repo read:user"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["state"][0]) >= 32
    assert "test-secret" not in url
    assert "code_verifier" not in url
    with pytest.raises(GitHubConnectionError, match="github_oauth_state_invalid"):
        connector.finish("forged-state", "code")


def test_real_callback_consumes_one_use_state_and_discovers_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = WebGitHubConnector(CONFIG)
    app = create_app(CONFIG, github_connector=connector, session_factory=lambda: None)
    client = TestClient(app, follow_redirects=False)
    authed(client)

    async def fake_exchange(_code: str, verifier: str) -> tuple[str, str, None, None]:
        assert verifier
        return ("synthetic-fixture-value", "Flanxiyum001", None, None)

    async def fake_discover(connection: MCPConnection) -> tuple[ObservedTool, ...]:
        assert connection.bearer_token == "synthetic-fixture-value"
        assert connection.github_catalogue
        return (observation(), observation(nested=True))

    monkeypatch.setattr(connector, "_exchange", fake_exchange)
    monkeypatch.setattr("max_core.web.github_connect.discover_tools", fake_discover)
    started = client.post("/api/connect/github/start")
    assert started.status_code == 200
    start_url = started.json()["url"]
    state = parse_qs(urlsplit(start_url).query)["state"][0]
    callback = client.get(
        "/api/connect/github/callback", params={"state": state, "code": "owner-approved"}
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/?github=connected"
    assert "synthetic-fixture-value" not in str(callback.headers)
    status = client.get("/api/state").json()["github"]
    assert status["connected"] is True
    assert status["account"] == "Flanxiyum001"
    assert status["tools"] == 1
    assert "synthetic-fixture-value" not in str(status)
    assert len(connector.tools_for_session()) == 1
    # search_code is on MAX's curated read list, so it runs without a prompt.
    assert connector.tools_for_session()[0].risk == ToolRisk.READ_ONLY
    assert (
        client.get(
            "/api/connect/github/callback", params={"state": state, "code": "replay"}
        ).headers["location"]
        == "/?github=failed"
    )

    disconnected = client.post("/api/connect/github/disconnect")
    assert disconnected.status_code == 200
    assert client.get("/api/state").json()["github"]["connected"] is False


def test_tool_revoked_during_pending_approval_cannot_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = WebGitHubConnector(CONFIG)
    with connector._lock:
        connector._token = "test_token_that_is_not_exported"
        connector._account = "owner"
        from max_core.web.github_connect import _reviewable

        entry = _reviewable(observation())
        assert entry is not None
        connector._tools = (entry,)
        connector._generation = 5
    tool = connector.tools_for_session()[0]
    connector.disconnect()
    with pytest.raises(ToolError, match="github_mcp_revoked"):
        tool.handler({"query": "secret"})


def test_bad_callback_and_public_route_do_not_expose_connection() -> None:
    client = TestClient(create_app(CONFIG, session_factory=lambda: None), follow_redirects=False)
    assert client.post("/api/connect/github/start").status_code == 401
    assert client.post("/api/connect/github/disconnect").status_code == 401
    assert (
        client.get("/api/connect/github/callback", params={"state": "bad", "code": "test"}).headers[
            "location"
        ]
        == "/?github=failed"
    )
    authed(client)
    assert client.get("/api/state").json()["github"]["connected"] is False


def test_github_connection_browser_controls() -> None:
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browser connection checks")
    script = Path(__file__).with_name("web_connection_regression.cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)


# --- one-click GitHub App (manifest) flow -------------------------------------

ONE_CLICK = {
    "MAX_WEB_PASSCODE": CONFIG["MAX_WEB_PASSCODE"],
    "MAX_WEB_INSECURE_COOKIE": "yes",
    "RENDER_EXTERNAL_URL": "https://max.example.test",
}


class _MemVault:
    durable = True

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def save(self, service: str, data: dict) -> None:
        self.items[service] = dict(data)

    def load(self, service: str) -> dict | None:
        return self.items.get(service)


def test_public_url_alone_offers_one_click_connect_without_env_secrets() -> None:
    connector = WebGitHubConnector(ONE_CLICK, vault=_MemVault())  # type: ignore[arg-type]
    assert connector.configured and connector.can_self_register and not connector.app_created
    url = connector.start()
    parsed = urlsplit(url)
    assert url.startswith("https://max.example.test/api/connect/github/create?")
    state = parse_qs(parsed.query)["state"][0]
    page = connector.manifest_page(state)
    assert 'action="https://github.com/settings/apps/new?state=' in page
    assert (
        "&quot;redirect_url&quot;: &quot;https://max.example.test/api/connect/github/manifest"
        in page
    )
    with pytest.raises(GitHubConnectionError):
        connector.manifest_page("x" * 40)


def test_manifest_conversion_stores_app_and_redirects_to_install(monkeypatch) -> None:
    import httpx

    vault = _MemVault()
    connector = WebGitHubConnector(ONE_CLICK, vault=vault)  # type: ignore[arg-type]
    state = parse_qs(urlsplit(connector.start()).query)["state"][0]
    seen: list[str] = []

    def fake_post(self, url, **kwargs):  # noqa: ANN001
        seen.append(url)
        return httpx.Response(
            201,
            json={
                "client_id": "Iv23liAbCdEf123456",
                "client_secret": "s3cr3t-value-123456",
                "slug": "max-1a2b3c4d",
                "pem": "-----BEGIN RSA PRIVATE KEY-----",
            },
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    install = connector.finish_manifest(state, "manifestcode123")
    assert seen == ["https://api.github.com/app-manifests/manifestcode123/conversions"]
    assert install == "https://github.com/apps/max-1a2b3c4d/installations/new"
    assert vault.items["github-app"] == {
        "client_id": "Iv23liAbCdEf123456",
        "client_secret": "s3cr3t-value-123456",
        "slug": "max-1a2b3c4d",
    }
    # State is one-use.
    with pytest.raises(GitHubConnectionError):
        connector.finish_manifest(state, "manifestcode123")
    # Next connect goes straight to GitHub authorization; a restart reloads from vault.
    reloaded = WebGitHubConnector(ONE_CLICK, vault=vault)  # type: ignore[arg-type]
    assert reloaded.app_created
    query = parse_qs(urlsplit(reloaded.start()).query)
    assert query["client_id"] == ["Iv23liAbCdEf123456"]
    assert query["redirect_uri"] == ["https://max.example.test/api/connect/github/callback"]


def test_create_page_only_posts_to_github_and_chat_offers_one_click() -> None:
    connector = WebGitHubConnector(ONE_CLICK, vault=_MemVault())  # type: ignore[arg-type]
    client = TestClient(
        create_app(ONE_CLICK, session_factory=lambda: None, github_connector=connector)
    )
    assert client.get("/api/connect/github/create?state=" + "a" * 40).status_code == 400
    authed(client)
    job = client.post("/api/ask", json={"text": "connect to GitHub"}).json()["job"]
    result = client.get(f"/api/job/{job}").json()
    assert result["connect"] == {"service": "github", "action": "authorize"}
    assert "no keys" in result["answer"]
    url = client.post("/api/connect/github/start").json()["url"]
    page = client.get(urlsplit(url).path + "?" + urlsplit(url).query)
    assert page.status_code == 200
    csp = page.headers["content-security-policy"]
    assert "form-action https://github.com" in csp and "'unsafe-inline'" not in csp
