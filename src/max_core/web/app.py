"""MAX web orb: a passcode-protected, single-owner web version of the orb.

Run locally:   MAX_WEB_PASSCODE=... python -m max_core.web
Hosted (Render): see render.yaml and docs/M30_WEB_ORB.md.

Only the owner (whoever knows MAX_WEB_PASSCODE) can use it. Tools that act on
the host machine (shell, apps, PC status, workspace files) are never enabled
on the web server.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from _thread import LockType
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from max_core.activity import ICONS, activity_icon, activity_line
from max_core.gateway.privacy_guard import SPOKEN_PLACEHOLDER, redact_high_confidence_secrets
from max_core.self_plan import MAX_ISSUES, DocumentName
from max_core.web.device_auth import DeviceAuthError, Passkeys, SessionRegistry
from max_core.web.github_connect import (
    GITHUB_MANIFEST_SCRIPT_SHA256,
    GitHubConnectionError,
    WebGitHubConnector,
)
from max_core.web.mcp_hub import API_KEY_SERVICES, MCPHubError, WebMCPHub, connection_intent
from max_core.web.mcp_hub import CATALOG as MCP_CATALOG
from max_core.web.mcp_vault import MCPCredentialVault
from max_core.web.plan_history import PlanHistory, PlanHistoryError
from max_core.web.pr_sandbox import (
    GitHubPRSandbox,
    SandboxError,
    SandboxRun,
    parse_sandbox_request,
)

STATIC = Path(__file__).parent / "static"
# Repository holding the max-code-run.yml workflow (must be owned by the GitHub account).
_DEFAULT_CODE_REPO = "Flanxiyum001/Max"
COOKIE = "max_web"
SESSION_SECONDS = 7 * 24 * 3600
DEFAULT_VOICE = "en-IE-EmilyNeural"


class LoginBody(BaseModel):
    passcode: str = Field(max_length=200)


class AskBody(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    voice: bool = False


class ApproveBody(BaseModel):
    allow: bool
    approval_id: str | None = Field(default=None, max_length=64)
    passkey: dict[str, Any] | None = None  # WebAuthn assertion, when step-up is on


class PasskeyBody(BaseModel):
    credential: dict[str, Any]


class ApiKeyBody(BaseModel):
    key: str = Field(min_length=8, max_length=300)


class SelfPlanBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    issues: list[Annotated[int, Field(ge=1, le=9_999_999_999)]] = Field(
        default_factory=list, max_length=MAX_ISSUES
    )
    document: DocumentName | None = None
    save_sources: bool = False


class CloseoutIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class SpeakBody(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


log = logging.getLogger("max_core.web")
_APPS_QUESTION = re.compile(
    r"\b(which|what)\b.{0,40}\b(apps?|connections?|integrations?|connected)\b", re.I
)


@dataclass
class Job:
    id: str
    status: str = "running"  # running | approval | done | failed
    answer: str = ""
    error: str | None = None
    detail: str | None = None
    approval: dict[str, Any] | None = None
    connect: dict[str, str] | None = None
    sandbox_run: SandboxRun | None = None
    steps: list[str] = field(default_factory=list)
    activity: str | None = None  # display-safe "what MAX is doing" line
    activity_icon: str | None = None  # Lucide icon name for that line
    _event: threading.Event = field(default_factory=threading.Event)
    _allowed: bool = False
    _approval_lock: LockType = field(default_factory=threading.Lock)
    created: float = field(default_factory=time.time)


def _record_step(job: Job, tool: str, status: str) -> None:
    job.steps.append(f"{tool}:{status}")
    line = activity_line(tool, status)
    if line is not None:
        job.activity = line
        job.activity_icon = activity_icon(tool, status)


class RateLimiter:
    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self.hits: dict[str, deque[float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            q = self.hits.setdefault(key, deque())
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")


async def synthesize(text: str, voice: str, rate: str, pitch: str) -> bytes:
    """Neural speech via the edge-tts library (Microsoft Edge read-aloud voices)."""
    import edge_tts  # type: ignore[import-not-found,unused-ignore]  # optional: .[web]

    audio = bytearray()
    communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            audio.extend(chunk["data"])
            if len(audio) > 8_000_000:
                break
    return bytes(audio)


@dataclass(frozen=True)
class TtsConfig:
    url: str
    api_key: str | None
    model: str
    voice: str


def tts_config(env: dict[str, str]) -> TtsConfig | None:
    """Backup voice: an OpenAI-compatible /v1/audio/speech endpoint (FreeLLMAPI has one)."""
    if env.get("MAX_TTS_FALLBACK", "").lower() in {"off", "no", "0"}:
        return None
    url = env.get("MAX_TTS_ENDPOINT", "").strip()
    if not url:
        chat = env.get("MAX_TRIAL_ENDPOINT", "").strip()
        if not chat.endswith("/chat/completions"):
            return None
        url = chat[: -len("/chat/completions")] + "/audio/speech"
    if not url.startswith("https://") and not url.startswith("http://127.0.0.1"):
        return None
    return TtsConfig(
        url=url,
        api_key=env.get("MAX_TTS_API_KEY") or env.get("MAX_TRIAL_API_KEY") or None,
        model=env.get("MAX_TTS_MODEL", "tts-1"),
        voice=env.get("MAX_TTS_VOICE", "nova"),
    )


async def synthesize_api(text: str, cfg: TtsConfig) -> bytes:
    import httpx

    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    payload = {"model": cfg.model, "voice": cfg.voice, "input": text, "response_format": "mp3"}
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        response = await client.post(cfg.url, json=payload, headers=headers)
    response.raise_for_status()
    if not response.headers.get("content-type", "").startswith("audio/"):
        raise ValueError("not_audio")
    return response.content[:8_000_000]


@dataclass(frozen=True)
class SttConfig:
    url: str
    api_key: str | None
    model: str
    language: str | None
    prompt: str = ""
    verbatim: bool = False


def stt_config(env: dict[str, str]) -> SttConfig | None:
    """Speech-to-text via any OpenAI-compatible /v1/audio/transcriptions endpoint.

    Defaults to the chat provider (e.g. FreeLLMAPI) and its key, so one key covers both.
    """
    if env.get("MAX_STT", "").lower() in {"off", "no", "0"}:
        return None
    url = env.get("MAX_STT_ENDPOINT", "").strip()
    if not url:
        chat = env.get("MAX_TRIAL_ENDPOINT", "").strip()
        if not chat.endswith("/chat/completions"):
            return None
        url = chat[: -len("/chat/completions")] + "/audio/transcriptions"
    if not url.startswith("https://") and not url.startswith("http://127.0.0.1"):
        return None
    return SttConfig(
        url=url,
        api_key=env.get("MAX_STT_API_KEY") or env.get("MAX_TRIAL_API_KEY") or None,
        model=env.get("MAX_STT_MODEL", "whisper-large-v3"),
        language=env.get("MAX_STT_LANGUAGE") or None,
        prompt=stt_prompt(env.get("MAX_STT_VOCAB", "")),
        verbatim=env.get("MAX_STT_VERBATIM", "").strip().lower() in {"yes", "true", "1"},
    )


_STT_PROMPT = "Hey MAX. MAX is the owner's personal assistant."


def stt_prompt(vocab: str, context: str = "") -> str:
    """Whisper's prompt biases spelling toward names/terms the owner uses and the topic.

    Kept short: Whisper only reads the last ~224 tokens of it.
    """
    parts = [_STT_PROMPT]
    words = ", ".join(w.strip() for w in vocab.split(",") if w.strip())[:300]
    if words:
        parts.append(f"Words that may come up: {words}.")
    if context:
        parts.append(" ".join(context.split())[-400:])
    return " ".join(parts)


# Phrases Whisper is known to invent on silence or noise; never act on them alone.
_HALLUCINATIONS = {
    "thanks for watching!",
    "thanks for watching.",
    "thanks for watching",
    "thank you for watching.",
    "thank you for watching!",
    "thank you for watching",
    "please subscribe.",
    "please subscribe!",
    "please subscribe",
    "like and subscribe.",
    "like and subscribe",
    "subtitles by the amara.org community",
    "thank you.",
    "thanks.",
    "bye.",
    "bye!",
    "you",
    "you.",
    ".",
    "...",
}

_NON_SPEECH_TAG_RE = re.compile(r"(\[[^\]]{1,40}\]|\([^)]{1,40}\)|♪[^♪]{0,80}♪)")


def clean_transcript(text: str, *, verbatim: bool = False) -> str:
    if verbatim:
        # Preserve actual short replies and punctuation; the provider may still mishear.
        return text.strip()[:4000]
    cleaned = _NON_SPEECH_TAG_RE.sub(" ", str(text))
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned or cleaned.lower() in _HALLUCINATIONS:
        return ""
    return cleaned[:4000]


async def transcribe(audio: bytes, content_type: str, cfg: SttConfig) -> str:
    import httpx

    ext = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/wav": "wav",
           "audio/mpeg": "mp3"}.get(content_type.split(";")[0].strip(), "webm")  # fmt: skip
    data = {"model": cfg.model, "response_format": "json", "temperature": "0",
            "prompt": cfg.prompt or _STT_PROMPT}  # fmt: skip
    if cfg.language:
        data["language"] = cfg.language
    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        response = await client.post(
            cfg.url,
            data=data,
            files={"file": (f"speech.{ext}", audio, content_type.split(";")[0])},
            headers=headers,
        )
    if response.status_code >= 400:
        raise RuntimeError(f"stt_http_{response.status_code}")
    text = response.json().get("text", "")
    return text.strip() if isinstance(text, str) else ""


def create_app(
    env: dict[str, str] | None = None,
    *,
    session_factory: Any = None,
    tts: Any = None,
    transcriber: Any = None,
    tts_backup: Any = None,
    piper: Any = None,
    github_connector: WebGitHubConnector | None = None,
    mcp_hub: WebMCPHub | None = None,
    sandbox_runner: GitHubPRSandbox | None = None,
) -> FastAPI:
    env = dict(os.environ if env is None else env)
    passcode = env.get("MAX_WEB_PASSCODE", "")
    if len(passcode) < 8:
        raise RuntimeError("Set MAX_WEB_PASSCODE (at least 8 characters) before starting.")
    secret = (env.get("MAX_WEB_SECRET") or secrets.token_hex(32)).encode()
    secure_cookie = env.get("MAX_WEB_INSECURE_COOKIE", "") != "yes"
    from max_core.persona import resolve_voice_profile

    voice_profile = resolve_voice_profile(env)
    voice = env.get("MAX_WEB_VOICE") or voice_profile["edge"]
    rate = env.get("MAX_WEB_VOICE_RATE") or voice_profile["rate"]
    pitch = env.get("MAX_WEB_VOICE_PITCH") or voice_profile["pitch"]
    speak = tts or synthesize
    backup_cfg = tts_config(env)
    backup = tts_backup or synthesize_api
    stt = stt_config(env)
    stt_vocab = env.get("MAX_STT_VOCAB", "")
    stt_use_reply_context = env.get("MAX_STT_REPLY_CONTEXT", "").strip().lower() in {
        "yes",
        "true",
        "1",
    }
    hear = transcriber or transcribe
    if github_connector is not None:
        github = github_connector
        hub = mcp_hub if mcp_hub is not None else WebMCPHub(env, github_connector=github)
    elif mcp_hub is not None:
        hub = mcp_hub
        github = hub.github
    else:
        vault = MCPCredentialVault(env)
        github = WebGitHubConnector(env, vault=vault)
        hub = WebMCPHub(env, github_connector=github, vault=vault)
    sandbox = sandbox_runner if sandbox_runner is not None else GitHubPRSandbox(hub.github)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    try:
        from max_core.assistant_session import default_data_dir
        from max_core.memory_repo import MemoryRepoSync

        # Shared with the Windows app (its companion runs this same app locally).
        memory_sync = MemoryRepoSync.from_env(env, default_data_dir(env), github=hub.github)
        if memory_sync is not None:
            log.info("memory repo: restored %d files", memory_sync.pull())
            memory_sync.start()
            app.router.on_shutdown.append(memory_sync.stop)
    except Exception as exc:
        log.warning("memory repo unavailable: %s", type(exc).__name__)
    login_limit = RateLimiter(8, 600)
    stt_limit = RateLimiter(30, 60)
    ask_limit = RateLimiter(30, 60)
    tts_limit = RateLimiter(40, 60)
    jobs: dict[str, Job] = {}
    state: dict[str, Any] = {"session": None, "error": None}
    state_lock = threading.Lock()

    from max_core.assistant_session import default_data_dir

    auth_dir = default_data_dir(env)
    sessions = SessionRegistry(auth_dir, secret, SESSION_SECONDS)
    passkeys = Passkeys(auth_dir, env)

    def make_token(request: Request) -> str:
        return sessions.create(request.headers.get("user-agent", "")[:300])

    def current(request: Request) -> str | None:
        """Session id of a valid, unrevoked, device-bound session cookie."""
        return sessions.check(request.cookies.get(COOKIE, ""))

    def authed(request: Request) -> bool:
        return current(request) is not None

    def require(request: Request) -> str:
        session_id = current(request)
        if session_id is None:
            raise HTTPException(401, "login_required")
        return session_id

    def session() -> Any:
        with state_lock:
            if state["session"] is None and state["error"] is None:
                try:
                    if session_factory is not None:
                        state["session"] = session_factory()
                    else:
                        state["session"] = _default_session(env, github_connector=hub)
                except Exception as exc:
                    state["error"] = "model_not_configured"
                    # TrialConfigurationError messages are fixed codes, never secrets.
                    log.warning("model not configured: %s", str(exc)[:80] or type(exc).__name__)
            return state["session"]

    from max_core.web.routines_api import install as install_routines

    install_routines(app, auth_dir, env, require, session)

    @app.middleware("http")
    async def headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        if request.url.path == "/api/connect/github/create":
            # Only page allowed to post a form off-site, and only to github.com.
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'sha256-"
                + GITHUB_MANIFEST_SCRIPT_SHA256
                + "'; frame-ancestors 'none'; base-uri 'none'; form-action https://github.com"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; media-src 'self' blob:; img-src 'self' data:; "
                "style-src 'self'; script-src 'self'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=()"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/self-plan")
    def plan_page(request: Request) -> Response:
        if not authed(request):
            return RedirectResponse("/", status_code=303)
        return FileResponse(STATIC / "self-plan.html")

    @app.get("/static/{name}")
    def static(name: str) -> FileResponse:
        types = {
            "routines.js": "text/javascript",
            "routines.css": "text/css",
            "self-plan.js": "text/javascript",
            "self-plan.css": "text/css",
            "orb.js": None,
            "orb.css": None,
            "icon.svg": "image/svg+xml",
            "manifest.webmanifest": "application/manifest+json",
        }
        if name not in types:
            raise HTTPException(404)
        return FileResponse(STATIC / name, media_type=types[name])

    @app.get("/static/icons/{name}.svg")
    def icon(name: str) -> FileResponse:
        if name not in ICONS:
            raise HTTPException(404)
        return FileResponse(STATIC / "icons" / f"{name}.svg", media_type="image/svg+xml")

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/login")
    def login(body: LoginBody, request: Request) -> JSONResponse:
        if not login_limit.allow(_client_ip(request)):
            raise HTTPException(429, "too_many_attempts")
        if not hmac.compare_digest(body.passcode.encode(), passcode.encode()):
            raise HTTPException(403, "wrong_passcode")
        response = JSONResponse({"ok": True})
        response.set_cookie(
            COOKIE,
            make_token(request),
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=secure_cookie,
            samesite="strict",
        )
        return response

    login_link = {"token": env.get("MAX_WEB_LOGIN_TOKEN", "")}

    @app.get("/api/login/link")
    def login_by_link(request: Request, token: str = "", panel: str = "") -> RedirectResponse:
        # Desktop companion only (127.0.0.1): the Qt app generates a random token per
        # run and opens this link; nothing else knows it. Unset on Render.
        expected = login_link["token"]
        if len(expected) < 32 or not hmac.compare_digest(token.encode(), expected.encode()):
            return RedirectResponse("/", status_code=303)
        response = RedirectResponse(
            "/routines" if panel == "routines" else "/?apps=open", status_code=303
        )
        response.set_cookie(
            COOKIE,
            make_token(request),
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=secure_cookie,
            samesite="lax",
        )
        return response

    @app.post("/api/logout")
    def logout(request: Request) -> JSONResponse:
        session_id = current(request)
        if session_id is not None:
            sessions.revoke_session(session_id)  # the cookie stops working everywhere
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE)
        return response

    @app.get("/api/state")
    def get_state(request: Request) -> dict[str, Any]:
        if not authed(request):
            return {"authed": False}
        sess = session()
        tools = (
            tuple(sess.available_tools())
            if sess is not None and hasattr(sess, "available_tools")
            else tuple(sess.registry)
            if sess is not None
            else ()
        )
        return {
            "authed": True,
            "model_ready": sess is not None,
            "error": state["error"],
            "tools": sorted(t.name for t in tools),
            "tool_catalogue": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "approval_required": tool.risk.value == "effectful",
                }
                for tool in sorted(tools, key=lambda item: item.name)
            ],
            "host_tools_available": False,
            "stt_ready": stt is not None,
            "active_job": next(
                (j.id for j in list(jobs.values()) if j.status in {"running", "approval"}),
                None,
            ),
            "github": github.status(),
            "connections": hub.status(),
        }

    @app.get("/api/context")
    def get_context(request: Request) -> dict[str, Any]:
        require(request)
        from max_core.context_usage import build_context_snapshot

        sess = session()
        prev = state.get("last_ctx_tokens")
        prev_int = prev if isinstance(prev, int) else None
        snap = build_context_snapshot(sess, previous_used_tokens=prev_int)
        state["last_ctx_tokens"] = snap["used_tokens"]
        return snap

    @app.get("/.well-known/oauth-client-metadata/max.json")
    def mcp_client_metadata() -> dict[str, Any]:
        try:
            return hub.client_metadata()
        except MCPHubError as error:
            raise HTTPException(503, error.code) from None

    @app.post("/api/connect/mcp/{service}/start")
    def start_mcp(service: str, request: Request) -> dict[str, str]:
        require(request)
        if not ask_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        try:
            return {"url": hub.start(service)}
        except MCPHubError as error:
            raise HTTPException(503, error.code) from None

    @app.post("/api/connect/mcp/{service}/key")
    def connect_mcp_key(service: str, body: ApiKeyBody, request: Request) -> dict[str, Any]:
        require(request)
        if not login_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        try:
            tools = hub.connect_with_key(service, body.key)
        except MCPHubError as error:
            raise HTTPException(400, error.code) from None
        return {"ok": True, "tools": tools}

    @app.get("/api/connect/mcp/callback")
    def mcp_callback(
        state: str = "", code: str = "", error: str = "", iss: str = ""
    ) -> RedirectResponse:
        # State+PKCE are per-connection, single-use. SameSite=Strict cookies
        # intentionally do not participate in a provider-to-MAX redirect.
        if error or not state or not code:
            return RedirectResponse("/?mcp=denied", status_code=303)
        try:
            hub.finish(state, code, iss)
        except MCPHubError:
            return RedirectResponse("/?mcp=failed", status_code=303)
        return RedirectResponse("/?mcp=connected", status_code=303)

    @app.post("/api/connect/mcp/{service}/disconnect")
    def disconnect_mcp(service: str, request: Request) -> dict[str, bool]:
        require(request)
        try:
            hub.disconnect(service)
        except MCPHubError as error:
            raise HTTPException(404, error.code) from None
        return {"ok": True}

    @app.post("/api/connect/github/start")
    def start_github(request: Request) -> dict[str, str]:
        require(request)
        if not ask_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        try:
            return {"url": github.start()}
        except GitHubConnectionError as exc:
            raise HTTPException(503, exc.code) from None

    @app.get("/api/connect/github/callback")
    def github_callback(state: str = "", code: str = "", error: str = "") -> RedirectResponse:
        # GitHub sends a cross-site browser navigation: SameSite=Strict cookies
        # are intentionally absent. The short-lived, one-use OAuth state is
        # the CSRF token, created ONLY by the authenticated owner.
        if error or not state or not code:
            return RedirectResponse("/?github=denied", status_code=303)
        try:
            github.finish(state, code)
        except GitHubConnectionError:
            return RedirectResponse("/?github=failed", status_code=303)
        return RedirectResponse("/?github=connected", status_code=303)

    @app.get("/api/connect/github/create", response_class=HTMLResponse)
    def github_create(state: str = "") -> HTMLResponse:
        # Reached only through a URL minted by the authenticated owner's start call;
        # the one-use state gates it. The page just posts MAX's manifest to github.com.
        try:
            page = github.manifest_page(state)
        except GitHubConnectionError:
            return HTMLResponse("Link expired. Ask MAX to connect GitHub again.", 400)
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    @app.get("/api/connect/github/manifest")
    def github_manifest(state: str = "", code: str = "") -> RedirectResponse:
        if not state or not code:
            return RedirectResponse("/?github=denied", status_code=303)
        try:
            install_url = github.finish_manifest(state, code)
        except GitHubConnectionError:
            return RedirectResponse("/?github=failed", status_code=303)
        return RedirectResponse(install_url, status_code=303)

    @app.post("/api/connect/github/disconnect")
    def disconnect_github(request: Request) -> dict[str, bool]:
        require(request)
        github.disconnect()
        return {"ok": True}

    @app.post("/api/ask")
    def ask(body: AskBody, request: Request) -> dict[str, str]:
        require(request)
        if not ask_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        sandbox_request = parse_sandbox_request(body.text)
        if sandbox_request is not None:
            if any(j.status in {"running", "approval"} for j in jobs.values()):
                raise HTTPException(409, "busy")
            repository, pr_number = sandbox_request
            job = Job(uuid.uuid4().hex, status="done")
            if not hub.github.status()["connected"]:
                job.answer = (
                    "I need an authorized GitHub connection before I can run a PR sandbox. "
                    "Connect GitHub first; I won't execute untrusted PR code on Render."
                )
                job.connect = {
                    "service": "github",
                    "action": "authorize" if hub.github.configured else "needs_configuration",
                }
                jobs[job.id] = job
                return {"job": job.id}
            try:
                target = sandbox.preview(repository, pr_number)
            except SandboxError as error:
                job.answer = {
                    "sandbox_not_installed_or_pr_not_found": "This repository needs MAX's sandbox workflow installed on its "
                    "default branch, or that PR does not exist. I haven't run anything.",
                    "sandbox_repo_owner_not_authorized": "I only run sandbox jobs in repositories owned by the connected account.",
                    "sandbox_only_open_same_repo_prs": "This sandbox currently supports open PRs from branches in the same repository.",
                }.get(error.args[0], "I couldn't prepare a safe sandbox for that PR.")
                jobs[job.id] = job
                return {"job": job.id}
            job.status = "approval"
            job.approval = {
                "tool": "sandbox.run_pr",
                "arguments": {
                    "repository": target.repository,
                    "pull_request": target.pr_number,
                    "pinned_sha": target.head_sha,
                    "action": "Run temporary, read-only GitHub Actions checks; no merge",
                },
            }
            jobs[job.id] = job

            def run_sandbox() -> None:
                approved = job._event.wait(120) and job._allowed
                job.approval = None
                if not approved:
                    job.answer = "PR sandbox cancelled or approval expired; nothing was run."
                    job.status = "done"
                    return
                job.status = "running"
                try:
                    run = sandbox.dispatch(target)
                    job.sandbox_run = run
                    job.answer = (
                        f"Sandbox requested for {run.repository} PR #{run.pr_number} "
                        f"at commit {run.head_sha[:12]}. "
                        "The isolated runner will validate that exact commit. "
                        "This is NOT a merge approval. "
                        + (
                            f"Run: {run.run_url}"
                            if run.run_url
                            else "Check GitHub Actions for the run."
                        )
                    )
                    job.status = "done"
                except SandboxError as error:
                    job.error = "sandbox_failed"
                    job.detail = error.args[0]
                    job.status = "failed"

            threading.Thread(target=run_sandbox, daemon=True).start()
            return {"job": job.id}

        if _APPS_QUESTION.search(body.text[:200]) and connection_intent(body.text) is None:
            services = hub.status()["services"]
            names = {"github": "GitHub", **{k: v.name for k, v in MCP_CATALOG.items()}}
            on = [names[k] for k, v in services.items() if v.get("connected")]
            off = [names[k] for k, v in services.items() if not v.get("connected")]
            job = Job(uuid.uuid4().hex, status="done")
            job.answer = (
                ("Connected: " + ", ".join(on) + ". " if on else "No apps are connected yet. ")
                + "You can connect "
                + ", ".join(off)
                + ' by saying "connect to" and the app name.'
            )
            jobs[job.id] = job
            return {"job": job.id}
        intent = connection_intent(body.text)
        if intent is not None:
            # Trusted, authenticated user intent; model output cannot add apps.
            if any(j.status in {"running", "approval"} for j in jobs.values()):
                raise HTTPException(409, "busy")
            action, service = intent
            label = service.capitalize()
            job = Job(uuid.uuid4().hex, status="done")
            if action == "disconnect":
                hub.disconnect(service)
                job.answer = f"{label} disconnected. Its MCP tools are no longer available."
            elif service == "github" and not github.configured:
                job.answer = (
                    "MAX can't find its public HTTPS address, so GitHub can't send you "
                    "back here. On Render this is detected automatically."
                )
                job.connect = {"service": service, "action": "needs_configuration"}
            elif service in API_KEY_SERVICES and not hub.status()["services"][service]["connected"]:
                job.answer = (
                    f"{label} doesn't offer one-click sign-in, so I need an API key once. "
                    f"Open {label}'s key page, create a key, and paste it in the box. "
                    "I'll keep it encrypted and ask before every action."
                )
                job.connect = {
                    "service": service,
                    "action": "api_key",
                    "url": API_KEY_SERVICES[service][0],
                }
            elif service != "github" and not hub.configured:
                job.answer = (
                    "MAX needs its public HTTPS URL to register as an OAuth client. "
                    "On Render I detect that automatically; the deployment has no public URL yet."
                )
                job.connect = {"service": service, "action": "needs_configuration"}
            elif hub.status()["services"][service]["connected"]:
                job.answer = f"{label} is already connected to MAX."
                job.connect = {"service": service, "action": "connected"}
            else:
                job.answer = (
                    "I'll discover the official " + label + " MCP server and handle setup. "
                    "Approve access on the provider's authorization page. "
                    "Every remote action will still ask for your approval."
                )
                if service == "github" and not github.app_created and github.can_self_register:
                    job.answer = (
                        "Tap Connect GitHub. The first time, GitHub asks you to create "
                        "MAX's private GitHub App and pick which repositories it can use. "
                        "That's all clicks, no keys. After that, connecting is one click, "
                        "and every action still asks for your approval."
                    )
                elif service == "github":
                    job.answer = (
                        "I'll handle the GitHub MCP endpoint and tools. "
                        "Approve the GitHub authorization in your browser to continue. "
                        "GitHub OAuth may request broad repository access; "
                        "every remote tool invocation still requires your approval."
                    )
                job.connect = {"service": service, "action": "authorize"}
            jobs[job.id] = job
            return {"job": job.id}
        if any(j.status in {"running", "approval"} for j in jobs.values()):
            raise HTTPException(409, "busy")
        sess = session()
        if sess is None:
            raise HTTPException(503, state["error"] or "model_not_configured")
        for old in [k for k, j in jobs.items() if time.time() - j.created > 600]:
            jobs.pop(old, None)
        job = Job(uuid.uuid4().hex)
        jobs[job.id] = job

        def approve(tool: str, arguments: dict[str, Any]) -> bool:
            # Remote operation approvals must show EXACT arguments. Never silently
            # truncate the values the owner is asked to authorize.
            try:
                encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=True, allow_nan=False)
            except (TypeError, ValueError, OverflowError, RecursionError):
                return False
            if len(encoded) > (8192 if tool.startswith("mcp.") else 32_768):
                return False
            safe_arguments = json.loads(encoded)
            with job._approval_lock:
                job._event.clear()
                job._allowed = False
                job.approval = {
                    "tool": tool,
                    "arguments": safe_arguments,
                    "id": secrets.token_hex(16),
                }
                job.status = "approval"
            answered = job._event.wait(120)
            with job._approval_lock:
                allowed = answered and job._allowed
                job.approval = None
                job.status = "running"
                return allowed

        def run() -> None:
            try:
                result = sess.ask(
                    body.text,
                    approve=approve,
                    on_step=lambda step: _record_step(job, step.tool_name, step.status),
                )
                if result.stopped_reason == "model_failed":
                    job.error, job.status = "model_unavailable", "failed"
                    job.detail = getattr(result, "error_code", None)
                else:
                    job.detail = getattr(result, "error_code", None)
                    job.answer, job.status = result.answer.strip() or "…", "done"
            except Exception as exc:
                log.warning("turn failed: %s", type(exc).__name__)
                job.error, job.status = "model_unavailable", "failed"

        threading.Thread(target=run, daemon=True).start()
        return {"job": job.id}

    @app.get("/api/job/{job_id}")
    def get_job(job_id: str, request: Request) -> dict[str, Any]:
        require(request)
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        return {
            "status": job.status,
            "answer": job.answer,
            "error": job.error,
            "detail": job.detail,
            "approval": job.approval,
            "connect": job.connect,
            "sandbox": dataclasses.asdict(job.sandbox_run) if job.sandbox_run else None,
            "steps": job.steps[-6:],
            "activity": job.activity,
            "activity_icon": job.activity_icon,
        }

    @app.get("/api/sandbox/run/{job_id}")
    def sandbox_run_status(job_id: str, request: Request) -> dict[str, Any]:
        require(request)
        job = jobs.get(job_id)
        if job is None or job.sandbox_run is None:
            raise HTTPException(404, "unknown_sandbox_run")
        try:
            status = sandbox.status(job.sandbox_run)
        except SandboxError as error:
            raise HTTPException(502, error.args[0]) from None
        return {**dataclasses.asdict(job.sandbox_run), **status}

    @app.post("/api/job/{job_id}/approve")
    def approve_job(job_id: str, body: ApproveBody, request: Request) -> dict[str, bool]:
        session_id = require(request)
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(409, "no_pending_approval")
        with job._approval_lock:
            if job.status != "approval" or job.approval is None or job._event.is_set():
                raise HTTPException(409, "no_pending_approval")
            expected = job.approval.get("id")
            if expected is not None and body.approval_id != expected:
                raise HTTPException(409, "approval_mismatch")
            if body.allow and passkeys.required():
                # Allowing needs a fresh passkey bound to this exact approval;
                # denying never does. A typed or spoken "yes" is not enough.
                if not passkeys.configured:
                    raise HTTPException(403, "passkey_required_but_not_configured")
                if body.passkey is None:
                    raise HTTPException(403, "passkey_required")
                try:
                    passkeys.verify_stepup(session_id, job_id, str(expected or ""), body.passkey)
                except DeviceAuthError as error:
                    raise HTTPException(error.status, error.code) from None
            job._allowed = body.allow
            job._event.set()
        return {"ok": True}

    @app.get("/api/route-stats")
    def route_stats(request: Request) -> dict[str, Any]:
        """Metadata-only routing statistics; empty unless MAX_ROUTE_STATS=on (issue #40)."""
        require(request)
        sess = session()
        summary = (
            sess.route_stats_summary()
            if sess is not None and hasattr(sess, "route_stats_summary")
            else None
        )
        return {"enabled": summary is not None, **(summary or {"routes": []})}

    @app.post("/api/route-stats/clear")
    def route_stats_clear(request: Request) -> dict[str, bool]:
        require(request)
        sess = session()
        stats = getattr(sess, "route_stats", None)
        if stats is not None:
            stats.clear()
        return {"ok": True}

    self_plan_lock = threading.Lock()
    plan_history = PlanHistory(auth_dir)

    def require_plan_owner(request: Request) -> None:
        require(request)
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "same_origin_required")

    @app.get("/api/self-plan/history")
    def recent_sources(request: Request) -> dict[str, Any]:
        require_plan_owner(request)
        try:
            return {"entries": plan_history.recent()}
        except PlanHistoryError:
            raise HTTPException(503, "history_unavailable") from None

    @app.delete("/api/self-plan/history")
    def clear_sources(request: Request) -> dict[str, bool]:
        require_plan_owner(request)
        if not self_plan_lock.acquire(blocking=False):
            raise HTTPException(429, "busy")
        try:
            plan_history.clear()
            return {"cleared": True}
        except PlanHistoryError:
            raise HTTPException(503, "history_unavailable") from None
        finally:
            self_plan_lock.release()

    @app.post("/api/self-plan")
    def self_plan(body: SelfPlanBody, request: Request) -> dict[str, Any]:
        """Read-only GitHub planning. Only selected source metadata can be saved locally."""
        from max_core.self_plan import RepoReader, SelfPlanError, run_pilot

        require_plan_owner(request)
        if not ask_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        sess = session()
        if sess is None or not hasattr(sess, "complete"):
            raise HTTPException(503, "model_not_configured")
        if not self_plan_lock.acquire(blocking=False):
            raise HTTPException(429, "busy")

        public_proxy = (
            env.get("HTTPS_PROXY", "") if env.get("MAX_SELF_PLAN_PUBLIC_PROXY") == "yes" else None
        )

        def token() -> str | None:
            require(request)
            try:
                return hub.github.fresh_token()
            except Exception:
                return None

        try:
            result = run_pilot(
                sess.complete,
                RepoReader(token, public_proxy=public_proxy),
                body.issues,
                document=body.document,
                before_complete=lambda: require_plan_owner(request),
            )
            require(request)  # The session may have been revoked during the model call.
            result["sources_saved"] = False
            if body.save_sources:
                try:
                    plan_history.record(result["commit"], result["issues"], body.document)
                except PlanHistoryError:
                    # Don't ask the owner to repeat a potentially billable model call.
                    return result
                result["sources_saved"] = True
            return result
        except SelfPlanError as error:
            raise HTTPException(409, error.code) from None
        finally:
            self_plan_lock.release()

    @app.get("/api/tool-timeline")
    def tool_timeline(request: Request, after: int = 0, limit: int = 50) -> dict[str, Any]:
        """Page through recorded tool steps (names, statuses, codes; never arguments)."""
        require(request)
        sess = session()
        timeline = getattr(sess, "tool_timeline", None)
        if timeline is None:
            return {"events": [], "next": after, "enabled": False}
        return {**timeline.events(max(0, after), limit), "enabled": True}

    @app.post("/api/job/{job_id}/stepup")
    def stepup_options(job_id: str, request: Request) -> Response:
        """Passkey challenge bound to this session, job and pending approval id."""
        session_id = require(request)
        job = jobs.get(job_id)
        if job is None or job.status != "approval" or job.approval is None:
            raise HTTPException(409, "no_pending_approval")
        try:
            options = passkeys.stepup_options(session_id, job_id, str(job.approval.get("id") or ""))
        except DeviceAuthError as error:
            raise HTTPException(error.status, error.code) from None
        return Response(options, media_type="application/json")

    @app.get("/api/security")
    def security(request: Request) -> dict[str, Any]:
        """Signed-in devices and passkeys (no secrets), for the owner's settings."""
        session_id = require(request)
        return {
            "sessions": sessions.list(session_id),
            "passkeys": [
                {"id": c["id"], "label": c.get("label"), "created": c.get("created"),
                 "last_used": c.get("last_used")}
                for c in passkeys.credentials()
            ],
            "passkeys_available": passkeys.configured,
            "passkey_required": passkeys.required(),
        }  # fmt: skip

    @app.post("/api/sessions/{short_id}/revoke")
    def revoke_session(short_id: str, request: Request) -> dict[str, bool]:
        require(request)
        return {"revoked": sessions.revoke(short_id)}

    @app.post("/api/sessions/revoke-all")
    def revoke_all_sessions(request: Request) -> JSONResponse:
        """Lost device: sign out everywhere, including this browser."""
        require(request)
        count = sessions.revoke_all()
        response = JSONResponse({"revoked": count})
        response.delete_cookie(COOKIE)
        return response

    @app.post("/api/passkeys/register/options")
    def passkey_register_options(request: Request) -> Response:
        session_id = require(request)
        if passkeys.credentials():
            # Adding another passkey is itself sensitive once one exists.
            raise HTTPException(409, "add_passkey_from_settings_with_existing_passkey")
        try:
            return Response(
                passkeys.registration_options(session_id), media_type="application/json"
            )
        except DeviceAuthError as error:
            raise HTTPException(error.status, error.code) from None

    @app.post("/api/passkeys/register")
    def passkey_register(body: PasskeyBody, request: Request) -> dict[str, str]:
        session_id = require(request)
        try:
            credential_id = passkeys.register(
                session_id, body.credential, request.headers.get("user-agent", "")[:300]
            )
        except DeviceAuthError as error:
            raise HTTPException(error.status, error.code) from None
        return {"id": credential_id}

    @app.post("/api/reset")
    def reset(request: Request) -> dict[str, bool]:
        require(request)
        sess = session()
        if sess is not None:
            sess.reset()
        return {"ok": True}

    @app.get("/api/reminders/due")
    def due(request: Request) -> dict[str, list[str]]:
        require(request)
        sess = session()
        items = sess.due_reminders() if sess is not None else []
        finished = (
            sess.finished_tasks() if sess is not None and hasattr(sess, "finished_tasks") else []
        )
        nudges = sess.suggestions() if sess is not None and hasattr(sess, "suggestions") else []
        return {
            "due": [item["text"] for item in items],
            "done": finished,
            "nudges": nudges,
        }

    brief_lock = threading.Lock()

    @app.get("/api/brief")
    def brief(request: Request) -> dict[str, str | None]:
        """Once-a-day morning brief while the orb is open (clock-triggered, not model)."""
        require(request)
        if not brief_lock.acquire(blocking=False):
            return {"brief": None}
        try:
            sess = session()
            if sess is None or not hasattr(sess, "morning_brief"):
                return {"brief": None}
            if any(j.status in {"running", "approval"} for j in jobs.values()):
                return {"brief": None}
            return {"brief": sess.morning_brief(env)}
        except Exception:
            return {"brief": None}
        finally:
            brief_lock.release()

    @app.post("/api/closeout")
    def closeout(request: Request, body: CloseoutIn) -> dict[str, str | None]:
        """End-of-day check-in: returns a draft only; saving needs /api/closeout/save."""
        require(request)
        sess = session()
        if sess is None or not hasattr(sess, "end_of_day_draft"):
            raise HTTPException(503, "assistant_unavailable")
        if not brief_lock.acquire(blocking=False):
            raise HTTPException(429, "busy")
        try:
            return {"draft": sess.end_of_day_draft(body.text, env) or None}
        finally:
            brief_lock.release()

    @app.post("/api/closeout/save")
    def closeout_save(request: Request, body: CloseoutIn) -> dict[str, bool]:
        """The owner approved this exact draft (shown to them first) for saving."""
        require(request)
        sess = session()
        if sess is None or not hasattr(sess, "save_end_of_day"):
            raise HTTPException(503, "assistant_unavailable")
        return {"saved": sess.save_end_of_day(body.text, env)}

    @app.post("/api/transcribe")
    async def transcribe_audio(request: Request) -> dict[str, str]:
        require(request)
        if stt is None:
            raise HTTPException(503, "stt_not_configured")
        if not stt_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        content_type = request.headers.get("content-type", "")
        if not content_type.startswith("audio/"):
            raise HTTPException(415, "audio_only")
        audio = await request.body()
        if len(audio) > 10_000_000:
            raise HTTPException(413, "audio_too_large")
        if len(audio) < 200:
            raise HTTPException(400, "audio_too_short")
        cfg = stt
        sess = state["session"]
        history = getattr(sess, "history", None) or []
        last = next((m.content for m in reversed(history) if m.role == "assistant"), "")
        if last and stt_use_reply_context and not stt.verbatim:
            # The hint goes to the cloud transcriber: withhold credentials (#41).
            hint, _withheld = redact_high_confidence_secrets(last)
            cfg = dataclasses.replace(stt, prompt=stt_prompt(stt_vocab, hint))
        try:
            text = await hear(audio, content_type, cfg)
        except Exception as exc:
            log.warning("transcription failed: %s", type(exc).__name__)
            raise HTTPException(502, "stt_unavailable") from None
        return {"text": clean_transcript(text, verbatim=stt.verbatim)}

    @app.post("/api/speak")
    async def speak_text(body: SpeakBody, request: Request) -> Response:
        require(request)
        if not tts_limit.allow(_client_ip(request)):
            raise HTTPException(429, "slow_down")
        # Issue #41: never send a credential to a voice service, local or cloud.
        text, _withheld = redact_high_confidence_secrets(body.text, SPOKEN_PLACEHOLDER)
        if not text.strip():
            raise HTTPException(422, "nothing_to_say")
        audio = b""
        if piper is not None and piper.ready:
            try:
                audio = await asyncio.to_thread(piper.synthesize, text)
            except Exception as exc:
                log.warning("piper voice failed: %s", type(exc).__name__)
        if not audio:
            try:
                audio = await asyncio.wait_for(speak(text, voice, rate, pitch), timeout=8.0)
            except Exception as exc:
                log.warning("neural voice failed: %s", type(exc).__name__)
        if not audio and backup_cfg is not None:
            try:
                audio = await asyncio.wait_for(backup(text, backup_cfg), timeout=8.0)
            except Exception as exc:
                log.warning("backup voice failed: %s", type(exc).__name__)
        if not audio:
            # The browser then falls back to its own built-in voice.
            raise HTTPException(503, "tts_unavailable")
        kind = "audio/wav" if audio[:4] == b"RIFF" else "audio/mpeg"
        return Response(audio, media_type=kind)

    try:
        from max_core.assistant_session import default_data_dir
        from max_core.comms import CommsStore
        from max_core.comms.webhooks import comms_router

        app.include_router(comms_router(CommsStore(default_data_dir(env) / "comms.sqlite3"), env))
    except Exception:
        logging.getLogger(__name__).warning("comms webhooks unavailable", exc_info=True)
    return app


def _default_session(
    env: dict[str, str], *, github_connector: WebGitHubConnector | WebMCPHub | None = None
) -> Any:
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings

    options = SessionOptions.from_env(env)
    options = SessionOptions(
        data_dir=options.data_dir,
        workspace=None,
        cloud_personal_tools=options.cloud_personal_tools,
        enable_shell=False,
        enable_web=options.enable_web,
        host_tools=False,
        comms_env=options.comms_env,  # email / WhatsApp Cloud API work from the web
    )
    session = AssistantSession(
        TrialSettings.from_env(env), options, github_connector=github_connector
    )
    if env.get("MAX_WEB_CODING", "yes") != "no":
        _register_web_coding(session, env, options.data_dir, github_connector)
    return session


def _register_web_coding(
    session: Any,
    env: Mapping[str, str],
    data_dir: Path,
    github_connector: WebGitHubConnector | WebMCPHub | None,
) -> None:
    """Scratch coding workspace; code runs only in isolated GitHub Actions VMs."""
    from max_core.web.code_runner import GitHubCodeRunner, web_coding_tools

    github = github_connector.github if isinstance(github_connector, WebMCPHub) else None
    if github is None and isinstance(github_connector, WebGitHubConnector):
        github = github_connector
    runner = None
    if github is not None:
        try:
            runner = GitHubCodeRunner(github, env.get("MAX_CODE_RUN_REPO", _DEFAULT_CODE_REPO))
        except ValueError:
            logging.getLogger(__name__).warning("MAX_CODE_RUN_REPO is invalid; code.run disabled")
    for tool in web_coding_tools(data_dir / "code", runner):
        if session.registry.get(tool.name) is None:
            session.registry.register(tool)


def main() -> int:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s: %(message)s")
    from max_core.web.piper_voice import PiperSpeaker

    cache = Path(os.environ.get("MAX_DATA_DIR", "/tmp/max-data")) / "voices"  # noqa: S108
    speaker = PiperSpeaker(dict(os.environ), cache)
    try:
        app = create_app(piper=speaker)
    except RuntimeError as exc:
        print(f"MAX web: {exc}")
        return 2
    speaker.start()
    uvicorn.run(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),  # noqa: S104 - hosted service
        port=int(os.environ.get("PORT", "10000")),
        proxy_headers=True,
        forwarded_allow_ips="*",
        access_log=False,
        server_header=False,
    )
    return 0
