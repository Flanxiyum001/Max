"""A Dot conversation reopens without tools or cross-chat state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from max_core.assistant_chat import AssistantChatService
from max_core.local_config import load_desktop_config
from max_core.native_desktop.dot_chat import DotConversation


def _factory(tmp_path: Path, queries: list[dict[str, Any]], answer: str = "A reply."):
    config = load_desktop_config(
        env={
            "MAX_LLM_PROVIDER": "openai",
            "OPENAI_API_KEY": "sk-synthetic-key-0123456789abcdef",
        },
        data_dir=tmp_path,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [
                    {"message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
        )

    return lambda: AssistantChatService(config, transport=httpx.MockTransport(respond))


def test_reopen_replays_plain_turns_but_not_tools_or_other_chat(tmp_path: Path) -> None:
    queries: list[dict[str, Any]] = []
    make = _factory(tmp_path, queries)
    assert make().send_message("Overview-only context").ok
    path = tmp_path / "dot.sqlite3"
    assert DotConversation(make, path).send("Remember the blue notebook").saved
    reopened = DotConversation(make, path)
    assert reopened.transcript() == (("Remember the blue notebook", "A reply."),)
    assert reopened.send("Where was I?").saved
    messages = [(m["role"], m["content"]) for m in queries[-1]["messages"] if m["role"] != "system"]
    assert messages == [
        ("user", "Remember the blue notebook"),
        ("assistant", "A reply."),
        ("user", "Where was I?"),
    ]
    assert not queries[-1].get("tools")
    reopened.clear()
    assert DotConversation(make, path).transcript() == ()
    assert reopened.send("New thread").saved
    assert "blue notebook" not in json.dumps(queries[-1])


def test_secrets_in_user_or_provider_text_never_persist(tmp_path: Path) -> None:
    queries: list[dict[str, Any]] = []
    make = _factory(tmp_path, queries)
    path = tmp_path / "dot.sqlite3"
    dot = DotConversation(make, path)
    assert not dot.send("github_pat_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789").saved
    assert not queries
    assert dot.transcript() == ()
    secret_reply = DotConversation(
        _factory(tmp_path, queries, "github_pat_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"), path
    ).send("What did you find?")
    assert not secret_reply.saved and not secret_reply.result.ok
    assert "github_pat_" not in secret_reply.result.reply
    assert dot.transcript() == ()


def test_inflight_reply_cannot_restore_cleared_history(tmp_path: Path) -> None:
    queries: list[dict[str, Any]] = []
    make = _factory(tmp_path, queries)
    path = tmp_path / "dot.sqlite3"
    other = DotConversation(make, path)
    assert other.send("Old context").saved

    def make_after_clear() -> AssistantChatService:
        other.clear()
        return make()

    assert not DotConversation(make_after_clear, path).send("Old turn").saved
    assert other.transcript() == ()


def test_dot_conversation_injects_read_only_memory_and_profile_without_tools(
    tmp_path: Path,
) -> None:
    from max_core.assistant_tools import AssistantStore
    from max_core.profile import OwnerProfile

    AssistantStore(tmp_path).remember("Owner drinks oolong tea")
    OwnerProfile(tmp_path).update("name", "set", "Aarav")

    queries: list[dict[str, Any]] = []
    make = _factory(tmp_path, queries)
    dot = DotConversation(make, tmp_path / "dot.sqlite3", data_dir=tmp_path)
    reply = dot.send("What tea do I drink?")
    assert reply.saved and reply.result.ok
    assert not queries[-1].get("tools")
    system_text = "\n".join(m["content"] for m in queries[-1]["messages"] if m["role"] == "system")
    assert "Aarav" in system_text
    assert "Owner drinks oolong tea" in system_text
    non_system = [
        (m["role"], m["content"]) for m in queries[-1]["messages"] if m["role"] != "system"
    ]
    assert non_system == [("user", "What tea do I drink?")]
