from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from max_core.tool_loop import LoopResult
from max_core.web.app import create_app

PASS = "correct horse battery"


class FakeSession:
    def __init__(self) -> None:
        self.registry: list = []  # type: ignore[type-arg]
        self.asked: list[str] = []
        self.decision: bool | None = None
        self.due = [{"text": "stretch"}]

    def ask(self, text, *, approve=None, on_step=None):  # type: ignore[no-untyped-def]
        self.asked.append(text)
        if text == "remind me":
            self.decision = approve("reminders.add", {"text": "call mum", "due": "in 5 minutes"})
            return LoopResult(answer="added" if self.decision else "not added")
        return LoopResult(answer=f"echo: {text}")

    def reset(self) -> None:
        self.asked.clear()

    def due_reminders(self):  # type: ignore[no-untyped-def]
        due, self.due = self.due, []
        return due


async def fake_tts(text: str, voice: str, rate: str, pitch: str) -> bytes:
    return b"ID3" + voice.encode()


@pytest.fixture
def web() -> tuple[TestClient, FakeSession]:
    session = FakeSession()
    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes"},
        session_factory=lambda: session,
        tts=fake_tts,
    )
    return TestClient(app), session


def login(client: TestClient) -> None:
    assert client.post("/api/login", json={"passcode": PASS}).status_code == 200


def wait(client: TestClient, job: str, until: set[str]) -> dict:  # type: ignore[type-arg]
    for _ in range(200):
        data = client.get(f"/api/job/{job}").json()
        if data["status"] in until:
            return data
        time.sleep(0.01)
    raise AssertionError(data)


def test_refuses_to_start_without_strong_passcode() -> None:
    with pytest.raises(RuntimeError):
        create_app({"MAX_WEB_PASSCODE": "short"})


def test_page_is_public_but_api_needs_login(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    page = client.get("/")
    assert page.status_code == 200 and "orb.js" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get("/static/orb.js").status_code == 200
    assert client.get("/static/../app.py").status_code == 404
    assert client.get("/api/state").json() == {"authed": False}
    for method, path, body in [
        ("post", "/api/ask", {"text": "hi"}),
        ("get", "/api/reminders/due", None),
        ("post", "/api/speak", {"text": "hi"}),
        ("post", "/api/reset", None),
    ]:
        assert getattr(client, method)(path, **({"json": body} if body else {})).status_code == 401


def test_wrong_passcode_and_rate_limit(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    codes = [client.post("/api/login", json={"passcode": "nope"}).status_code for _ in range(9)]
    assert codes[:8] == [403] * 8 and codes[8] == 429


def test_forged_cookie_rejected(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    client.cookies.set("max_web", f"{int(time.time()) + 999}.deadbeef")
    assert client.get("/api/state").json() == {"authed": False}


def test_conversation_round_trip(web) -> None:  # type: ignore[no-untyped-def]
    client, session = web
    login(client)
    assert client.get("/api/state").json()["model_ready"] is True
    job = client.post("/api/ask", json={"text": "hello"}).json()["job"]
    assert wait(client, job, {"done"})["answer"] == "echo: hello"


@pytest.mark.parametrize("allow", [True, False])
def test_effectful_tool_waits_for_owner(web, allow: bool) -> None:  # type: ignore[no-untyped-def]
    client, session = web
    login(client)
    job = client.post("/api/ask", json={"text": "remind me"}).json()["job"]
    pending = wait(client, job, {"approval"})
    assert pending["approval"]["tool"] == "reminders.add"
    assert client.post("/api/ask", json={"text": "other"}).status_code == 409  # one at a time
    approval_id = pending["approval"]["id"]
    assert client.post(f"/api/job/{job}/approve", json={"allow": allow}).status_code == 409
    assert (
        client.post(
            f"/api/job/{job}/approve", json={"allow": allow, "approval_id": "stale"}
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/job/{job}/approve", json={"allow": allow, "approval_id": approval_id}
        ).status_code
        == 200
    )
    assert wait(client, job, {"done"})["answer"] == ("added" if allow else "not added")
    assert session.decision is allow
    assert client.post(f"/api/job/{job}/approve", json={"allow": True}).status_code == 409


def test_approval_displays_full_arguments() -> None:
    class LongSession(FakeSession):
        def ask(self, text, *, approve=None, on_step=None):  # type: ignore[no-untyped-def]
            allowed = approve("notes.write", {"name": "note", "content": "x" * 1_000})
            return LoopResult(answer="saved" if allowed else "denied")

    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes"},
        session_factory=LongSession,
    )
    client = TestClient(app)
    login(client)
    job = client.post("/api/ask", json={"text": "save"}).json()["job"]
    approval = wait(client, job, {"approval"})["approval"]
    assert approval["arguments"]["content"] == "x" * 1_000
    client.post(
        f"/api/job/{job}/approve",
        json={"allow": False, "approval_id": approval["id"]},
    )
    assert wait(client, job, {"done"})["answer"] == "denied"


def test_reminders_and_speech(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    login(client)
    assert client.get("/api/reminders/due").json() == {"due": ["stretch"], "done": [], "nudges": []}
    assert client.get("/api/reminders/due").json() == {"due": [], "done": [], "nudges": []}
    audio = client.post("/api/speak", json={"text": "Hello"})
    assert audio.headers["content-type"] == "audio/mpeg"
    assert audio.content == b"ID3en-IE-EmilyNeural"


def test_reminders_due_returns_nudges() -> None:
    class NudgeSession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.due = []
            self.nudges = ["Meeting in 18 minutes: Design review."]

        def suggestions(self) -> list[str]:
            out, self.nudges = self.nudges, []
            return out

    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes"},
        session_factory=NudgeSession,
        tts=fake_tts,
    )
    client = TestClient(app)
    login(client)
    assert client.get("/api/reminders/due").json() == {
        "due": [],
        "done": [],
        "nudges": ["Meeting in 18 minutes: Design review."],
    }
    assert client.get("/api/reminders/due").json() == {"due": [], "done": [], "nudges": []}
    js = client.get("/static/orb.js").text
    assert "pendingNudges" in js and "nudges" in js


def test_unconfigured_model_is_reported(tmp_path: Path) -> None:
    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes", "MAX_DATA_DIR": str(tmp_path)}
    )
    client = TestClient(app)
    login(client)
    state = client.get("/api/state").json()
    assert state["model_ready"] is False and state["error"] == "model_not_configured"
    assert client.post("/api/ask", json={"text": "hi"}).status_code == 503


def test_hosted_session_has_no_host_tools(tmp_path: Path) -> None:
    from max_core.web.app import _default_session

    env = {
        "MAX_TRIAL_DESTINATION": "cloud",
        "MAX_TRIAL_CLOUD_ALLOWED": "yes",
        "MAX_TRIAL_ENDPOINT": "https://api.example.test/v1/chat/completions",
        "MAX_TRIAL_MODEL": "free-model",
        "MAX_TRIAL_CONTEXT_TOKENS": "8192",
        "MAX_TRIAL_API_KEY": "k",
        "MAX_TRIAL_MAX_COST_USD": "0",
        "MAX_TRIAL_INPUT_USD_PER_MILLION": "0",
        "MAX_TRIAL_OUTPUT_USD_PER_MILLION": "0",
        "MAX_ENABLE_SHELL": "yes",
        "MAX_CLOUD_PERSONAL_TOOLS": "yes",
        "MAX_WORKSPACE_DIR": str(tmp_path),
        "MAX_DATA_DIR": str(tmp_path),
    }
    session = _default_session(env)
    try:
        names = {t.name for t in session.registry}
        assert not names & {"shell.run", "apps.open", "system.status", "workspace.read"}
        assert {"memory.remember", "reminders.add", "web.search", "weather.current"} <= names
        assert {"notes.write", "notes.read", "notes.list"} <= names
        assert {tool.name for tool in session.available_tools()} == names
    finally:
        session.close()


def test_hosted_session_preserves_journal_archive_and_owner_title(tmp_path: Path) -> None:
    from max_core.web.app import _default_session

    env = {
        "MAX_TRIAL_DESTINATION": "cloud",
        "MAX_TRIAL_CLOUD_ALLOWED": "yes",
        "MAX_TRIAL_ENDPOINT": "https://api.example.test/v1/chat/completions",
        "MAX_TRIAL_MODEL": "free-model",
        "MAX_TRIAL_CONTEXT_TOKENS": "8192",
        "MAX_TRIAL_API_KEY": "k",
        "MAX_TRIAL_MAX_COST_USD": "0",
        "MAX_TRIAL_INPUT_USD_PER_MILLION": "0",
        "MAX_TRIAL_OUTPUT_USD_PER_MILLION": "0",
        "MAX_ENABLE_SHELL": "yes",
        "MAX_WORKSPACE_DIR": str(tmp_path),
        "MAX_DATA_DIR": str(tmp_path),
        "MAX_DEVICE_NAME": "web-orb",
        "MAX_ARCHIVE_SESSIONS": "yes",
        "MAX_OWNER_TITLE": "Captain",
    }
    session = _default_session(env)
    try:
        assert session.options.workspace is None
        assert session.options.enable_shell is False
        assert session.options.host_tools is False
        assert session.options.journal_device == "web-orb"
        assert session.options.archive_sessions is True
        assert session.options.owner_title == "Captain"
    finally:
        session.close()


# --- speech-to-text ------------------------------------------------------------------


def test_stt_config_defaults_to_chat_provider() -> None:
    from max_core.web.app import stt_config

    cfg = stt_config(
        {"MAX_TRIAL_ENDPOINT": "https://llm.example.test/v1/chat/completions",
         "MAX_TRIAL_API_KEY": "freellmapi-k"}
    )  # fmt: skip
    assert cfg is not None
    assert cfg.url == "https://llm.example.test/v1/audio/transcriptions"
    assert cfg.api_key == "freellmapi-k" and cfg.model == "whisper-large-v3"
    override = stt_config(
        {"MAX_STT_ENDPOINT": "https://stt.example.test/v1/audio/transcriptions",
         "MAX_STT_API_KEY": "s", "MAX_STT_MODEL": "m", "MAX_TRIAL_API_KEY": "x"}
    )  # fmt: skip
    assert override is not None and (override.api_key, override.model) == ("s", "m")
    assert stt_config({}) is None
    assert stt_config({"MAX_STT_ENDPOINT": "http://evil.example/v1/audio/transcriptions"}) is None
    assert stt_config({"MAX_STT": "off", "MAX_STT_ENDPOINT": "https://a.test/x"}) is None


def test_transcribe_endpoint(tmp_path: Path) -> None:
    heard: list[tuple[int, str]] = []

    async def fake_stt(audio: bytes, content_type: str, cfg: object) -> str:
        heard.append((len(audio), content_type))
        return "  what's the weather in Pune  "

    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes",
         "MAX_STT_ENDPOINT": "https://stt.example.test/v1/audio/transcriptions"},
        session_factory=FakeSession, tts=fake_tts, transcriber=fake_stt,
    )  # fmt: skip
    client = TestClient(app)
    body = b"\x1aE\xdf\xa3" + b"0" * 4000
    assert client.post("/api/transcribe", content=body,
                       headers={"content-type": "audio/webm"}).status_code == 401  # fmt: skip
    login(client)
    assert client.get("/api/state").json()["stt_ready"] is True
    ok = client.post("/api/transcribe", content=body, headers={"content-type": "audio/webm"})
    assert ok.json() == {"text": "what's the weather in Pune"}
    assert heard == [(len(body), "audio/webm")]
    assert client.post("/api/transcribe", content=b"x" * 10,
                       headers={"content-type": "audio/webm"}).status_code == 400  # fmt: skip
    assert client.post("/api/transcribe", content=body,
                       headers={"content-type": "text/plain"}).status_code == 415  # fmt: skip


def test_transcribe_real_http_shape() -> None:
    """The multipart request matches the OpenAI /audio/transcriptions contract."""
    import asyncio

    import httpx

    from max_core.web import app as web

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(200, json={"text": "Hey MAX, remind me."})

    real = httpx.AsyncClient

    def patched(*a, **kw):  # type: ignore[no-untyped-def]
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    cfg = web.SttConfig(
        "https://stt.example.test/v1/audio/transcriptions", "k", "whisper-large-v3", "en"
    )
    httpx.AsyncClient = patched  # type: ignore[misc]
    try:
        text = asyncio.run(web.transcribe(b"audio-bytes", "audio/webm;codecs=opus", cfg))
    finally:
        httpx.AsyncClient = real  # type: ignore[misc]
    assert text == "Hey MAX, remind me."
    assert seen["auth"] == "Bearer k"
    body = seen["body"]
    assert isinstance(body, bytes)
    for part in (b'name="model"', b"whisper-large-v3", b'name="language"', b'filename="speech.webm"',
                 b"audio-bytes", b"MAX"):  # fmt: skip
        assert part in body


def test_stt_unconfigured(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    login(client)
    assert client.get("/api/state").json()["stt_ready"] is False
    assert client.post("/api/transcribe", content=b"0" * 3000,
                       headers={"content-type": "audio/webm"}).status_code == 503  # fmt: skip


# --- FreeLLMAPI "auto" ----------------------------------------------------------------


def test_router_auto_model_accepts_routed_model() -> None:
    from max_core.gateway.normalize import model_matches

    assert model_matches("auto", "groq/llama-3.3-70b-versatile")
    assert model_matches("auto:fast", "gemini-2.5-flash")
    assert not model_matches("gpt-4o", "gpt-4o-mini")
    assert not model_matches("auto", "")


# --- backup voice (M33) ---------------------------------------------------------

BACKUP_ENV = {
    "MAX_WEB_PASSCODE": PASS,
    "MAX_WEB_INSECURE_COOKIE": "yes",
    "MAX_TRIAL_ENDPOINT": "https://llm.example.test/v1/chat/completions",
    "MAX_TRIAL_API_KEY": "freellmapi-test-not-real",
}


async def broken_tts(text: str, voice: str, rate: str, pitch: str) -> bytes:
    raise OSError("blocked")


def test_tts_config_derives_from_chat_endpoint() -> None:
    from max_core.web.app import tts_config

    cfg = tts_config(BACKUP_ENV)
    assert cfg is not None and cfg.url == "https://llm.example.test/v1/audio/speech"
    assert cfg.api_key == "freellmapi-test-not-real" and cfg.voice == "nova"
    assert tts_config({**BACKUP_ENV, "MAX_TTS_FALLBACK": "off"}) is None
    assert tts_config({"MAX_TRIAL_ENDPOINT": "http://evil.test/v1/chat/completions"}) is None


def test_speak_falls_back_to_backup_voice() -> None:
    used: list[str] = []

    async def backup(text, cfg):  # type: ignore[no-untyped-def]
        used.append(cfg.url)
        return b"ID3backup"

    app = create_app(BACKUP_ENV, session_factory=FakeSession, tts=broken_tts, tts_backup=backup)
    client = TestClient(app)
    login(client)
    res = client.post("/api/speak", json={"text": "Hello"})
    assert res.status_code == 200 and res.content == b"ID3backup"
    assert used == ["https://llm.example.test/v1/audio/speech"]


def test_speak_503_when_all_server_voices_fail() -> None:
    async def backup(text, cfg):  # type: ignore[no-untyped-def]
        raise OSError("down")

    app = create_app(BACKUP_ENV, session_factory=FakeSession, tts=broken_tts, tts_backup=backup)
    client = TestClient(app)
    login(client)
    assert client.post("/api/speak", json={"text": "Hello"}).status_code == 503


def test_synthesize_api_request_shape() -> None:
    import asyncio
    import json

    import httpx

    from max_core.web import app as web_app

    seen: dict = {}  # type: ignore[type-arg]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content), auth=request.headers["authorization"])
        return httpx.Response(200, content=b"ID3", headers={"content-type": "audio/mpeg"})

    real = httpx.AsyncClient
    cfg = web_app.TtsConfig("https://llm.example.test/v1/audio/speech", "k", "tts-1", "nova")
    try:
        httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler))  # type: ignore[assignment,misc]
        assert asyncio.run(web_app.synthesize_api("hi", cfg)) == b"ID3"
    finally:
        httpx.AsyncClient = real  # type: ignore[misc]
    assert seen == {"model": "tts-1", "voice": "nova", "input": "hi", "response_format": "mp3",
                    "auth": "Bearer k"}  # fmt: skip


# --- Piper voice ------------------------------------------------------------------


class FakePiper:
    ready = True

    def synthesize(self, text: str) -> bytes:
        return b"RIFF" + text.encode()


def test_piper_is_first_choice_and_served_as_wav() -> None:
    app = create_app(BACKUP_ENV, session_factory=FakeSession, tts=broken_tts, piper=FakePiper())
    client = TestClient(app)
    login(client)
    res = client.post("/api/speak", json={"text": "Hi"})
    assert res.status_code == 200 and res.content == b"RIFFHi"
    assert res.headers["content-type"] == "audio/wav"


def test_piper_not_ready_falls_back_to_neural_voice(web) -> None:  # type: ignore[no-untyped-def]
    class Loading(FakePiper):
        ready = False

    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes"},
        session_factory=FakeSession, tts=fake_tts, piper=Loading(),
    )  # fmt: skip
    client = TestClient(app)
    login(client)
    res = client.post("/api/speak", json={"text": "Hi"})
    assert res.status_code == 200 and res.headers["content-type"] == "audio/mpeg"


def test_piper_voice_urls_and_validation() -> None:
    from max_core.web.piper_voice import PiperSpeaker, voice_urls

    model, config = voice_urls("en_US-hfc_female-medium")
    assert model == (
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
        "en/en_US/hfc_female/medium/en_US-hfc_female-medium.onnx"
    )
    assert config == model + ".json"
    with pytest.raises(ValueError):
        voice_urls("../../etc/passwd")
    off = PiperSpeaker({"MAX_PIPER": "off"}, Path("/nonexistent"))
    off.start()
    assert not off.wait(1) and not off.ready


# --- accurate hearing (M34) ------------------------------------------------------


def test_stt_prompt_includes_vocab_and_context() -> None:
    from max_core.web.app import stt_prompt

    p = stt_prompt("Pourush, Aventas, FreeLLMAPI", "Should I set a reminder for the meeting?")
    assert p.startswith("Hey MAX.") and "Aventas" in p and "reminder for the meeting" in p
    assert len(stt_prompt("x, " * 500, "y " * 1000)) < 900


@pytest.mark.parametrize("raw", ["Thanks for watching.", "  thanks for watching! ", "you"])
def test_known_whisper_hallucinations_are_dropped(raw: str) -> None:
    from max_core.web.app import clean_transcript

    assert clean_transcript(raw) == ""


def test_clean_transcript_keeps_real_speech() -> None:
    from max_core.web.app import clean_transcript

    assert clean_transcript(" Thank you,  set a timer\nfor five minutes ") == (
        "Thank you, set a timer for five minutes"
    )


@pytest.mark.parametrize("use_context", [False, True])
def test_transcribe_sends_last_reply_as_context_only_when_enabled(use_context: bool) -> None:
    from max_core.gateway import ChatMessage

    seen: list[str] = []

    async def fake_stt(audio: bytes, content_type: str, cfg) -> str:  # type: ignore[no-untyped-def]
        seen.append(cfg.prompt)
        return "yes please"

    class Sess(FakeSession):
        history = [ChatMessage("user", "hi"), ChatMessage("assistant", "Want me to email Asha?")]

    sess = Sess()
    env = {
        **BACKUP_ENV,
        "MAX_STT_VOCAB": "Asha",
        "MAX_STT_REPLY_CONTEXT": "yes" if use_context else "no",
    }
    client = TestClient(create_app(env, session_factory=lambda: sess, transcriber=fake_stt))
    login(client)
    client.get("/api/state")  # creates the session
    res = client.post("/api/transcribe", content=b"x" * 500, headers={"content-type": "audio/webm"})
    assert res.json() == {"text": "yes please"}
    assert ("Want me to email Asha?" in seen[0]) is use_context
    assert "Words that may come up: Asha." in seen[0]


@pytest.mark.parametrize(
    "raw",
    ["[Music]", "(sighs)", "♪ la la ♪", "[INAUDIBLE] Thank you.", "Bye!", "Please subscribe"],
)
def test_clean_transcript_drops_non_speech_tags_and_noise_artifacts(raw: str) -> None:
    from max_core.web.app import clean_transcript

    assert clean_transcript(raw) == ""


def test_clean_transcript_strips_background_tags_around_real_command() -> None:
    from max_core.web.app import clean_transcript

    assert clean_transcript("[Music] Hey MAX check my reminders (background noise)") == (
        "Hey MAX check my reminders"
    )


def test_orb_js_exposes_voice_isolation_dsp_chain(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    js = client.get("/static/orb.js").text
    assert "voiceIsolation: true" in js
    assert "buildVoiceChain" in js
    assert "createDynamicsCompressor" in js
    assert "createMediaStreamDestination" in js


def test_authenticated_refresh_recovers_active_job_without_replay(web) -> None:  # type: ignore[no-untyped-def]
    client, session = web
    login(client)
    job = client.post("/api/ask", json={"text": "remind me"}).json()["job"]
    pending = wait(client, job, {"approval"})
    assert client.get("/api/state").json()["active_job"] == job
    assert client.get(f"/api/job/{job}").json()["approval"] == pending["approval"]
    assert session.asked == ["remind me"]
    assert session.decision is None
    assert client.post("/api/ask", json={"text": "remind me"}).status_code == 409
    client.post(
        f"/api/job/{job}/approve",
        json={"allow": False, "approval_id": pending["approval"]["id"]},
    )
    assert wait(client, job, {"done"})["answer"] == "not added"
    assert client.get("/api/state").json()["active_job"] is None
    assert session.asked == ["remind me"]
    client.post("/api/logout")
    assert client.get("/api/state").json() == {"authed": False}
    assert client.get(f"/api/job/{job}").status_code == 401


def test_web_speech_browser_regressions() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browser speech regression checks")
    script = Path(__file__).with_name("web_speech_regression.cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)


def test_orb_transcript_has_separate_scrollable_keyboard_accessible_lane(web) -> None:  # type: ignore[no-untyped-def]
    client, _ = web
    html = client.get("/").text
    css = client.get("/static/orb.css").text
    js = client.get("/static/orb.js").text
    assert 'aria-label="MAX response" tabindex="0"' in html
    assert "scrollbar-color: transparent transparent" in css
    assert "scrollbar-width: thin" in css
    assert "overflow-y: auto" in css
    assert "top: 53%" in css and "top: 48%" in css
    assert "hh * 0.29" in js
    assert "answerEl.scrollTop = 0" in js
    assert "document.activeElement === answerEl" in js


# --- Issue #41: credentials never reach voice services ---------------------------

FAKE_KEY = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2"  # synthetic, not a real credential


def test_speak_withholds_credentials_from_every_voice() -> None:
    heard: list[str] = []

    async def neural(text, voice, rate, pitch):  # type: ignore[no-untyped-def]
        heard.append(text)
        raise OSError("down")

    async def backup(text, cfg):  # type: ignore[no-untyped-def]
        heard.append(text)
        return b"ID3backup"

    app = create_app(BACKUP_ENV, session_factory=FakeSession, tts=neural, tts_backup=backup)
    client = TestClient(app)
    login(client)
    res = client.post("/api/speak", json={"text": f"Your key is {FAKE_KEY}, keep it safe."})
    assert res.status_code == 200
    assert len(heard) == 2
    assert all(FAKE_KEY not in t and "a secret I won't read out" in t for t in heard)
    assert all("keep it safe" in t for t in heard)  # the rest is still spoken
    # Text that is nothing but a credential has nothing left worth sending.
    assert client.post("/api/speak", json={"text": FAKE_KEY}).status_code == 200


def test_transcription_hint_never_carries_a_credential() -> None:
    from max_core.gateway import ChatMessage

    seen: list[str] = []

    async def fake_stt(audio: bytes, content_type: str, cfg) -> str:  # type: ignore[no-untyped-def]
        seen.append(cfg.prompt)
        return "ok"

    class Sess(FakeSession):
        history = [ChatMessage("assistant", f"Set OPENAI_API_KEY={FAKE_KEY} then restart?")]

    sess = Sess()
    env = {**BACKUP_ENV, "MAX_STT_REPLY_CONTEXT": "yes"}
    client = TestClient(create_app(env, session_factory=lambda: sess, transcriber=fake_stt))
    login(client)
    client.get("/api/state")
    client.post("/api/transcribe", content=b"x" * 500, headers={"content-type": "audio/webm"})
    assert seen and FAKE_KEY not in seen[0] and "then restart" in seen[0]


def test_web_orb_includes_closeout_ui_and_endpoints(tmp_path: Path) -> None:
    saved_notes: list[str] = []

    class CloseoutSess(FakeSession):
        def end_of_day_draft(self, owner_words: str, env=None) -> str:  # type: ignore[no-untyped-def]
            return f"Done today:\n- {owner_words or 'nothing mentioned'}\n\nStill open:\n- none"

        def save_end_of_day(self, draft: str, env=None) -> bool:  # type: ignore[no-untyped-def]
            saved_notes.append(draft)
            return True

    app = create_app(
        {"MAX_WEB_PASSCODE": PASS, "MAX_WEB_INSECURE_COOKIE": "yes", "MAX_DATA_DIR": str(tmp_path)},
        session_factory=CloseoutSess,
        tts=fake_tts,
    )
    client = TestClient(app)
    html = client.get("/").text
    assert 'id="closeout-toggle"' in html
    assert 'id="closeout-panel"' in html
    assert 'id="closeout-save"' in html
    js = client.get("/static/orb.js").text
    assert "/api/closeout" in js and "/api/closeout/save" in js and "/closeout" in js

    login(client)
    draft_res = client.post("/api/closeout", json={"text": "Finished PR review"})
    assert draft_res.status_code == 200
    draft = draft_res.json()["draft"]
    assert "Finished PR review" in draft
    assert not saved_notes

    save_res = client.post("/api/closeout/save", json={"text": draft})
    assert save_res.status_code == 200
    assert save_res.json() == {"saved": True}
    assert saved_notes == [draft]
