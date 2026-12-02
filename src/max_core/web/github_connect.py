"""MAX web orb: browser-authorized GitHub MCP connector.

Two ways to obtain MAX's GitHub client credentials:

* One-click (default): GitHub has no dynamic client registration, so MAX uses
  GitHub's App *manifest* flow. The owner clicks "Create GitHub App" on
  github.com, GitHub hands MAX the app credentials through a one-use code, and
  MAX stores them in its encrypted vault. No copying IDs or secrets by hand.
* Legacy: an OAuth app configured through MAX_GITHUB_OAUTH_* host variables.

The owner then authorizes at github.com; MAX owns the endpoint, state,
discovery, and approval-gated tool execution. The user token is never sent to
the browser, model, logs, or disk and is lost on restart (reconnect is one click).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from max_core.github_tool_catalogue import (
    GITHUB_MCP_ENDPOINT,
    GITHUB_READS,
    GITHUB_TOOL_GUIDANCE,
    GITHUB_TOOLS,
    GitHubSchemaError,
    compact_schema,
    github_headers,
    reviewed_github_schema,
    validate_github_arguments,
    validate_github_operation,
)
from max_core.mcp_discovery import MCPConnection, ObservedTool, discover_tools
from max_core.mcp_execute import _extract_tool_output, _run_in_fresh_thread
from max_core.mcp_policy import ReviewedToolPolicy, RiskTier, validated_arguments
from max_core.mcp_transport import EndpointTransport
from max_core.tools import Tool, ToolError, ToolParam, ToolRisk

if TYPE_CHECKING:
    from max_core.web.mcp_vault import MCPCredentialVault

_REMOTE_ENDPOINT = GITHUB_MCP_ENDPOINT
_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
_USER_URL = "https://api.github.com/user"
_MANIFEST_FORM_URL = "https://github.com/settings/apps/new"
_MANIFEST_CONVERSION_URL = "https://api.github.com/app-manifests/{code}/conversions"
_APP_VAULT_KEY = "github-app"
_MANIFEST_SCRIPT = "document.getElementById('f').submit()"
GITHUB_MANIFEST_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_MANIFEST_SCRIPT.encode()).digest()
).decode()
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}\Z")
_MANIFEST_CODE = re.compile(r"[A-Za-z0-9_-]{8,256}\Z")
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,30}\Z")
_STATE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_SCALAR_TYPES: dict[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
}
_PENDING_SECONDS = 600

_CONNECT = re.compile(
    r"\b(?:connect|link|integrate|set\s*up|setup|sign\s*in\s*to|log\s*in\s*to)"
    r"\b[\s\S]{0,65}?\bgithub\b",
    re.IGNORECASE,
)
_DISCONNECT = re.compile(r"\b(?:disconnect|unlink|revoke)\b[\s\S]{0,65}?\bgithub\b", re.I)


def github_connect_intent(text: str) -> str | None:
    """Deterministic host routing: never let model output authorize a service."""
    if _DISCONNECT.search(text):
        return "disconnect"
    if _CONNECT.search(text):
        return "connect"
    return None


class GitHubConnectionError(ValueError):
    """Safe fixed error codes; never carry GitHub tokens or provider bodies."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class _Pending:
    verifier: str
    created: float


@dataclass(frozen=True)
class _RemoteTool:
    observation: ObservedTool
    policy: ReviewedToolPolicy
    params: tuple[ToolParam, ...]
    input_schema: dict[str, Any] | None = None


def _callback_ok(value: str) -> bool:
    parsed = urlsplit(value)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and parsed.query == ""
        and parsed.fragment == ""
        and parsed.path == "/api/connect/github/callback"
        and parsed.port in (None, 443)
        and len(value) <= 1024
    )


def _reviewable(observation: ObservedTool, *, service: str = "github") -> _RemoteTool | None:
    """GitHub has a fixed host allowlist; other providers retain scalar review."""
    if observation.connection_id != service:
        return None
    if service == "github":
        if observation.name not in GITHUB_TOOLS:
            return None
        try:
            schema = reviewed_github_schema(observation.schema_json, observation.schema_sha256)
            policy = ReviewedToolPolicy(
                "owner",
                service,
                observation.name,
                observation.schema_sha256,
                RiskTier.R1 if observation.name in GITHUB_READS else RiskTier.R2,
                frozenset(schema.get("properties", {})),
                True,
            )
            return _RemoteTool(observation, policy, (), compact_schema(schema))
        except (ValueError, TypeError, KeyError, RecursionError):
            return None
    if not _TOOL_NAME.fullmatch(observation.name):
        return None
    try:
        schema = json.loads(observation.schema_json)
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if (
            not isinstance(props, dict)
            or not isinstance(required, list)
            or len(props) > 12
            or not set(required) <= set(props)
            or any(not _TOOL_NAME.fullmatch(name) for name in props)
        ):
            return None
        params = []
        for name, descriptor in props.items():
            if not isinstance(descriptor, dict):
                return None
            kind = descriptor.get("type")
            if not isinstance(kind, str):
                return None
            param_type = _SCALAR_TYPES.get(kind)
            if param_type is None:
                return None
            params.append(
                ToolParam(
                    name=name,
                    kind=param_type,
                    description=f"MCP parameter {name}",
                    required=name in required,
                    max_length=1024,
                )
            )
        policy = ReviewedToolPolicy(
            "owner",
            service,
            observation.name,
            observation.schema_sha256,
            RiskTier.R1 if observation.read_only_hint else RiskTier.R2,
            frozenset(props),
            True,
        )
        validated_arguments(observation, policy, {}) if not required else None
        return _RemoteTool(observation, policy, tuple(params))
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def _public_base(env: Mapping[str, str]) -> str | None:
    url = (env.get("MAX_MCP_PUBLIC_URL") or env.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    loopback = parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
    if (
        (parsed.scheme != "https" and not loopback)
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (not loopback and parsed.port not in (None, 443))
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or len(url) > 512
    ):
        return None
    return url


def _refresh_fields(raw: Any) -> tuple[str | None, float | None]:
    """GitHub App user tokens expire; OAuth app tokens have no refresh fields."""
    if not isinstance(raw, dict):
        return None, None
    refresh, expires_in = raw.get("refresh_token"), raw.get("expires_in")
    if (
        isinstance(refresh, str)
        and 12 <= len(refresh) <= 8192
        and isinstance(expires_in, int)
        and 0 < expires_in <= 31_536_000
    ):
        return refresh, time.time() + expires_in
    return None, None


class WebGitHubConnector:
    """A single-owner, in-memory OAuth and read/write approval-gated tool bridge."""

    def __init__(self, env: Mapping[str, str], *, vault: MCPCredentialVault | None = None) -> None:
        self._client_id = env.get("MAX_GITHUB_OAUTH_CLIENT_ID", "").strip()
        self._secret = env.get("MAX_GITHUB_OAUTH_CLIENT_SECRET", "")
        self._callback = env.get("MAX_GITHUB_OAUTH_CALLBACK_URL", "").strip()
        self._vault = vault
        self._base = _public_base(env)
        self._app_slug: str | None = None
        # OAuth App 'repo' scope grants broad private-repository access. GitHub Apps
        # ignore scope and use the permissions the owner approved at install time.
        self._scope = "repo read:user"
        self._lock = threading.RLock()
        self._pending: dict[str, _Pending] = {}
        self._manifest_pending: dict[str, float] = {}
        self._token: str | None = None
        self._refresh: str | None = None
        self._expires: float | None = None
        self._account: str | None = None
        self._tools: tuple[_RemoteTool, ...] = ()
        self._generation = 0
        if not self._env_configured:
            self._load_app()

    @property
    def _env_configured(self) -> bool:
        return (
            _CLIENT_ID.fullmatch(self._client_id) is not None
            and bool(self._secret)
            and _callback_ok(self._callback)
        )

    @property
    def configured(self) -> bool:
        """True when MAX can send the owner to GitHub: app exists or can self-register."""
        return self._env_configured or self.app_created or self.can_self_register

    @property
    def app_created(self) -> bool:
        return self._app_slug is not None and bool(self._secret)

    @property
    def can_self_register(self) -> bool:
        return self._base is not None

    def _load_app(self) -> None:
        if self._vault is None or self._base is None:
            return
        try:
            item = self._vault.load(_APP_VAULT_KEY)
        except Exception:
            item = None
        if not item:
            return
        client_id, secret, slug = item.get("client_id"), item.get("client_secret"), item.get("slug")
        if (
            isinstance(client_id, str)
            and _CLIENT_ID.fullmatch(client_id)
            and isinstance(secret, str)
            and 8 <= len(secret) <= 512
            and isinstance(slug, str)
            and _SLUG.fullmatch(slug)
        ):
            self._client_id, self._secret, self._app_slug = client_id, secret, slug
            self._callback = self._base + "/api/connect/github/callback"

    # -- one-click GitHub App creation (manifest flow) ---------------------------

    def manifest(self) -> dict[str, Any]:
        if self._base is None:
            raise GitHubConnectionError("github_public_url_missing")
        base = self._base
        return {
            "name": "MAX-" + secrets.token_hex(4),
            "url": base,
            "description": "Personal MAX assistant connection (single owner).",
            "redirect_url": base + "/api/connect/github/manifest",
            "callback_urls": [base + "/api/connect/github/callback"],
            "setup_url": base + "/?github=installed",
            "setup_on_update": False,
            "public": False,
            "request_oauth_on_install": False,
            "hook_attributes": {"url": base + "/api/connect/github/hook", "active": False},
            "default_permissions": {
                "metadata": "read",
                "contents": "write",
                "issues": "write",
                "pull_requests": "write",
                "actions": "write",
                "workflows": "write",
            },
            "default_events": [],
        }

    def manifest_page(self, state: str) -> str:
        """Self-submitting form to github.com. Only reachable with a live owner state."""
        if not _STATE.fullmatch(state):
            raise GitHubConnectionError("github_oauth_state_invalid")
        with self._lock:
            created = self._manifest_pending.get(state)
        if created is None or time.monotonic() - created > _PENDING_SECONDS:
            raise GitHubConnectionError("github_oauth_state_invalid")
        manifest = html.escape(json.dumps(self.manifest()), quote=True)
        action = html.escape(_MANIFEST_FORM_URL + "?" + urlencode({"state": state}), quote=True)
        return (
            "<!DOCTYPE html><html><head><meta charset=utf-8><title>Create MAX GitHub App</title>"
            "<meta name=referrer content=no-referrer></head><body>"
            f'<form id=f method=post action="{action}">'
            f'<input type=hidden name=manifest value="{manifest}">'
            "<p>Sending you to GitHub to create MAX's private GitHub App…</p>"
            "<button type=submit>Continue to GitHub</button></form>"
            f"<script>{_MANIFEST_SCRIPT}</script></body></html>"
        )

    def finish_manifest(self, state: str, code: str) -> str:
        """Convert GitHub's one-use manifest code into stored app credentials.

        Returns the GitHub URL where the owner installs the new app.
        """
        if not _STATE.fullmatch(state):
            raise GitHubConnectionError("github_oauth_state_invalid")
        with self._lock:
            created = self._manifest_pending.pop(state, None)
        if created is None or time.monotonic() - created > _PENDING_SECONDS:
            raise GitHubConnectionError("github_oauth_state_invalid")
        if not isinstance(code, str) or not _MANIFEST_CODE.fullmatch(code):
            raise GitHubConnectionError("github_manifest_code_invalid")
        try:
            with httpx.Client(timeout=12.0, follow_redirects=False, trust_env=False) as client:
                response = client.post(
                    _MANIFEST_CONVERSION_URL.format(code=code),
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Accept-Encoding": "identity",
                    },
                )
            if response.status_code != 201 or len(response.content) > 65_536:
                raise GitHubConnectionError("github_manifest_conversion_failed")
            raw = response.json()
        except GitHubConnectionError:
            raise
        except (httpx.HTTPError, ValueError):
            raise GitHubConnectionError("github_manifest_conversion_failed") from None
        client_id = raw.get("client_id") if isinstance(raw, dict) else None
        secret = raw.get("client_secret") if isinstance(raw, dict) else None
        slug = raw.get("slug") if isinstance(raw, dict) else None
        if not (
            isinstance(client_id, str)
            and _CLIENT_ID.fullmatch(client_id)
            and isinstance(secret, str)
            and 8 <= len(secret) <= 512
            and isinstance(slug, str)
            and _SLUG.fullmatch(slug)
        ):
            raise GitHubConnectionError("github_manifest_conversion_failed")
        assert self._base is not None
        with self._lock:
            self._client_id, self._secret, self._app_slug = client_id, secret, slug
            self._callback = self._base + "/api/connect/github/callback"
        # The private key/webhook secret are deliberately discarded: MAX only acts
        # as the owner through user-to-server tokens.
        if self._vault is not None:
            try:
                self._vault.save(
                    _APP_VAULT_KEY,
                    {"client_id": client_id, "client_secret": secret, "slug": slug},
                )
            except Exception:
                pass
        return f"https://github.com/apps/{slug}/installations/new"

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configured": self.configured,
                "connected": bool(self._token),
                "account": self._account,
                "tools": len(self._tools),
                "requested_tools": len(GITHUB_TOOLS),
                "available_tools": sorted(entry.observation.name for entry in self._tools),
                "unavailable_tools": sorted(
                    GITHUB_TOOLS - {entry.observation.name for entry in self._tools}
                ),
                "ephemeral": True,
                "app_created": self.app_created,
                "app_persistent": bool(self._vault is not None and self._vault.durable),
            }

    def start(self) -> str:
        if not self.configured:
            raise GitHubConnectionError("github_oauth_not_configured")
        if not self._env_configured and not self.app_created:
            # First connect ever: create MAX's own GitHub App in one click.
            state = secrets.token_urlsafe(36)
            with self._lock:
                self._manifest_pending = {
                    key: created
                    for key, created in self._manifest_pending.items()
                    if time.monotonic() - created <= _PENDING_SECONDS
                }
                self._manifest_pending[state] = time.monotonic()
            assert self._base is not None
            return self._base + "/api/connect/github/create?" + urlencode({"state": state})
        state = secrets.token_urlsafe(36)
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        with self._lock:
            self._pending = {
                key: item
                for key, item in self._pending.items()
                if time.monotonic() - item.created <= _PENDING_SECONDS
            }
            self._pending[state] = _Pending(verifier, time.monotonic())
        query = urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": self._callback,
                "scope": self._scope,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return _AUTHORIZE_URL + "?" + query

    def _consume(self, state: str) -> _Pending:
        if not _STATE.fullmatch(state):
            raise GitHubConnectionError("github_oauth_state_invalid")
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None or time.monotonic() - pending.created > _PENDING_SECONDS:
            raise GitHubConnectionError("github_oauth_state_invalid")
        return pending

    async def _exchange(
        self, code: str, verifier: str
    ) -> tuple[str, str, str | None, float | None]:
        """Allowlisted GitHub hosts only, bounded responses and no redirects."""
        try:
            async with httpx.AsyncClient(
                timeout=12.0, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.post(
                    _TOKEN_URL,
                    data={
                        "client_id": self._client_id,
                        "client_secret": self._secret,
                        "code": code,
                        "redirect_uri": self._callback,
                        "code_verifier": verifier,
                    },
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                )
                if response.status_code != 200 or len(response.content) > 16_384:
                    raise GitHubConnectionError("github_oauth_exchange_failed")
                raw = response.json()
                token = raw.get("access_token") if isinstance(raw, dict) else None
                if (
                    not isinstance(token, str)
                    or not 12 <= len(token) <= 8192
                    or any(ord(ch) < 33 or ord(ch) > 126 for ch in token)
                ):
                    raise GitHubConnectionError("github_oauth_exchange_failed")
                refresh, expires = _refresh_fields(raw)
                identity = await client.get(
                    _USER_URL,
                    headers={
                        "Authorization": "Bearer " + token,
                        "Accept": "application/vnd.github+json",
                    },
                )
                if identity.status_code != 200 or len(identity.content) > 16_384:
                    raise GitHubConnectionError("github_oauth_identity_failed")
                user = identity.json()
                login = user.get("login") if isinstance(user, dict) else None
                if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
                    raise GitHubConnectionError("github_oauth_identity_failed")
                return token, login, refresh, expires
        except GitHubConnectionError:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise GitHubConnectionError("github_oauth_exchange_failed") from None

    def finish(self, state: str, code: str) -> str:
        """Finish one state-bound OAuth grant, discover tools and activate atomically."""
        pending = self._consume(state)
        if not isinstance(code, str) or not 1 <= len(code) <= 2048:
            raise GitHubConnectionError("github_oauth_code_invalid")
        token, account, refresh, expires = asyncio.run(self._exchange(code, pending.verifier))
        connection = MCPConnection("github", _REMOTE_ENDPOINT, True, token, github_catalogue=True)
        try:
            observed = asyncio.run(discover_tools(connection))
        except Exception:
            raise GitHubConnectionError("github_mcp_discovery_failed") from None
        reviewable: list[_RemoteTool] = []
        for tool in observed:
            entry = _reviewable(tool)
            if entry is not None:
                reviewable.append(entry)
        if not reviewable:
            raise GitHubConnectionError("github_mcp_no_supported_tools")
        with self._lock:
            self._token = token
            self._refresh = refresh
            self._expires = expires
            self._account = account
            # Never let a remote annotation promote a write to a trusted read.
            # All operations, including reads, still require exact-call consent.
            reviewable.sort(key=lambda candidate: candidate.observation.name)
            self._tools = tuple(reviewable)
            self._generation += 1
        return account

    def fresh_token(self) -> str:
        """Current user token, refreshing GitHub App tokens (8h lifetime) when due."""
        with self._lock:
            token, refresh, expires = self._token, self._refresh, self._expires
            if token is None:
                raise ToolError("github_mcp_revoked")
            if refresh is None or expires is None or expires - time.time() > 120:
                return token
            try:
                with httpx.Client(timeout=12.0, follow_redirects=False, trust_env=False) as client:
                    response = client.post(
                        _TOKEN_URL,
                        data={
                            "client_id": self._client_id,
                            "client_secret": self._secret,
                            "grant_type": "refresh_token",
                            "refresh_token": refresh,
                        },
                        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                    )
                raw = response.json() if response.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                raw = None
            new = raw.get("access_token") if isinstance(raw, dict) else None
            if not isinstance(new, str) or not 12 <= len(new) <= 8192:
                raise ToolError("github_token_refresh_failed")
            self._token = new
            self._refresh, self._expires = _refresh_fields(raw)
            return new

    def disconnect(self) -> None:
        with self._lock:
            self._pending.clear()
            self._manifest_pending.clear()
            self._token = None
            self._refresh = None
            self._expires = None
            self._account = None
            self._tools = ()
            self._generation += 1

    def tools_for_session(self) -> tuple[Tool, ...]:
        with self._lock:
            entries = self._tools
            generation = self._generation
        result: list[Tool] = []
        for entry in entries:
            name = "mcp.github." + entry.observation.name

            def handler(
                arguments: Mapping[str, Any],
                *,
                selected: _RemoteTool = entry,
                version: int = generation,
            ) -> str:
                return self._call(selected, dict(arguments), version)

            def validate(arguments: object, *, selected: _RemoteTool = entry) -> dict[str, Any]:
                try:
                    clean = validate_github_arguments(
                        selected.observation.schema_json,
                        selected.observation.schema_sha256,
                        arguments,
                    )
                    validate_github_operation(selected.observation.name, clean)
                    return clean
                except GitHubSchemaError:
                    raise ToolError("github_invalid_arguments") from None

            result.append(
                Tool(
                    name=name,
                    description=(
                        "GitHub MCP: "
                        + GITHUB_TOOL_GUIDANCE[entry.observation.name]
                        + (
                            " (read; runs without asking)"
                            if entry.observation.name in GITHUB_READS
                            else " (write; requires approval)"
                        )
                    ),
                    # Reads come from MAX's own curated GITHUB_READS list, never the
                    # server's readOnlyHint, so they can run without a prompt.
                    risk=(
                        ToolRisk.READ_ONLY
                        if entry.observation.name in GITHUB_READS
                        else ToolRisk.EFFECTFUL
                    ),
                    params=entry.params,
                    handler=handler,
                    argument_validator=validate,
                    input_schema=entry.input_schema,
                )
            )
        return tuple(result)

    def _call(self, entry: _RemoteTool, arguments: dict[str, Any], generation: int) -> str:
        with self._lock:
            if self._token is None or generation != self._generation or entry not in self._tools:
                raise ToolError("github_mcp_revoked")
        token = self.fresh_token()
        try:
            clean = validate_github_arguments(
                entry.observation.schema_json, entry.observation.schema_sha256, arguments
            )
            validate_github_operation(entry.observation.name, clean)
            return _run_in_fresh_thread(
                asyncio.run, self._dispatch(token, entry, clean, generation)
            )
        except ToolError:
            raise
        except Exception:
            raise ToolError("github_mcp_call_failed") from None

    async def _dispatch(
        self, token: str, entry: _RemoteTool, args: dict[str, Any], generation: int
    ) -> str:
        try:
            with anyio.fail_after(30):
                headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity"}
                headers.update(github_headers())
                async with httpx.AsyncClient(
                    transport=EndpointTransport(
                        _REMOTE_ENDPOINT, httpx.AsyncHTTPTransport(retries=0)
                    ),
                    headers=headers,
                    follow_redirects=False,
                    timeout=10,
                    trust_env=False,
                ) as client:
                    async with streamable_http_client(_REMOTE_ENDPOINT, http_client=client) as (
                        reader,
                        writer,
                        _,
                    ):
                        async with ClientSession(
                            reader, writer, read_timeout_seconds=timedelta(seconds=10)
                        ) as mcp:
                            initialized = await mcp.initialize()
                            if initialized.capabilities.tools is None:
                                raise ToolError("github_mcp_schema_changed")
                            found = False
                            cursor: str | None = None
                            for _ in range(16):
                                page = await mcp.list_tools(cursor=cursor)
                                for tool in page.tools:
                                    if tool.name == entry.observation.name:
                                        encoded = json.dumps(
                                            tool.inputSchema,
                                            sort_keys=True,
                                            separators=(",", ":"),
                                            allow_nan=False,
                                        )
                                        if (
                                            encoded != entry.observation.schema_json
                                            or bool(
                                                getattr(tool.annotations, "readOnlyHint", False)
                                            )
                                            != entry.observation.read_only_hint
                                        ):
                                            raise ToolError("github_mcp_schema_changed")
                                        found = True
                                        break
                                if found:
                                    break
                                cursor = page.nextCursor
                                if cursor is None:
                                    break
                            if not found:
                                raise ToolError("github_mcp_schema_changed")
                            with self._lock:
                                if (
                                    self._token != token
                                    or self._generation != generation
                                    or entry not in self._tools
                                ):
                                    raise ToolError("github_mcp_revoked")
                            output = await mcp.call_tool(entry.observation.name, arguments=args)
                return _extract_tool_output(output).replace(token, "[redacted]")
        except ToolError:
            raise
        except Exception:
            raise ToolError("github_mcp_call_failed") from None
