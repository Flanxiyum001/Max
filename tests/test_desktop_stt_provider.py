"""Windows app speech-to-text uses the chat provider (FreeLLMAPI) like the web orb."""

from __future__ import annotations

from max_core.voice.desktop_stt import desktop_stt_from_environment

CHAT = {
    "MAX_TRIAL_ENDPOINT": "http://127.0.0.1:3001/v1/chat/completions",
    "MAX_TRIAL_API_KEY": "freellm-token-123456",
}


def test_stt_follows_chat_provider_and_its_key() -> None:
    stt = desktop_stt_from_environment(env=dict(CHAT, MAX_OPENAI_API_KEY="stale-openai-key"))
    assert stt._endpoint == "http://127.0.0.1:3001/v1/audio/transcriptions"
    assert stt._api_key == "freellm-token-123456"
    assert stt._model == "whisper-large-v3"


def test_explicit_stt_settings_still_win() -> None:
    stt = desktop_stt_from_environment(
        env=dict(
            CHAT,
            MAX_STT_ENDPOINT="https://stt.example.test/v1/audio/transcriptions",
            MAX_STT_API_KEY="stt-key-abcdef",
            MAX_STT_MODEL="whisper-1",
        )
    )
    assert stt._endpoint == "https://stt.example.test/v1/audio/transcriptions"
    assert stt._api_key == "stt-key-abcdef"
    assert stt._model == "whisper-1"
