"""Native provider tool calling for local models (Ollama qwen3/qwen3.5 on Windows)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from max_core.gateway.contracts import (
    MAX_REQUEST_TOOLS,
    ChatMessage,
    GatewayError,
    GatewayRequest,
    GatewayResponse,
    Privacy,
    ToolProposal,
)
from max_core.gateway_trial import TrialConfigurationError, TrialSettings
from max_core.mcp_stdio import StdioMCPConnection, stdio_parameters
from max_core.tool_loop import ToolLoop, tool_definitions
from max_core.tools import Tool, ToolParam, ToolRegistry, ToolRisk, builtin_registry

LOCAL = {
    "MAX_TRIAL_DESTINATION": "verified_local",
    "MAX_TRIAL_LOCAL_EGRESS_REVIEWED": "yes",
    "MAX_TRIAL_ENDPOINT_LOCAL": "yes",
    "MAX_TRIAL_ENDPOINT": "http://127.0.0.1:11434/v1/chat/completions",
    "MAX_TRIAL_MODEL": "qwen3.5:4b",
    "MAX_TRIAL_CONTEXT_TOKENS": "16384",
}


class NativeGateway:
    """Replies with native tool proposals, or plain text."""

    def __init__(self, replies: list[object]) -> None:
        self.replies = replies
        self.requests: list[GatewayRequest] = []

    async def complete(self, request: GatewayRequest) -> GatewayResponse:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        proposals = reply if isinstance(reply, tuple) else ()
        content = reply if isinstance(reply, str) else ""
        return GatewayResponse(request.request_id, "p", "m", content, proposals, "stop", None, None)


def make(messages: tuple[ChatMessage, ...]) -> GatewayRequest:
    size = sum(len(m.content.encode()) + 64 for m in messages)
    return GatewayRequest("r1", messages, Privacy.CONFIDENTIAL, size, 1024, local_only=True)


def run(loop: ToolLoop) -> object:
    return asyncio.run(loop.run([ChatMessage("user", "what is 6*7?")], make))


def test_local_models_get_native_tools_capability() -> None:
    assert "tools" in TrialSettings.from_env(LOCAL).spec.capabilities
    off = {**LOCAL, "MAX_TRIAL_NATIVE_TOOLS": "no"}
    assert "tools" not in TrialSettings.from_env(off).spec.capabilities
    with pytest.raises(TrialConfigurationError, match="invalid_native_tools_toggle"):
        TrialSettings.from_env({**LOCAL, "MAX_TRIAL_NATIVE_TOOLS": "maybe"})


def test_native_call_is_executed_and_answered_with_tool_message() -> None:
    call = ToolProposal("call_1", "math.calculate", {"expression": "6*7"})
    gw = NativeGateway([(call,), "It is 42."])
    loop = ToolLoop(gw, builtin_registry(), native_tools=True, context_tokens=16_384)
    result = run(loop)
    assert result.answer == "It is 42."  # type: ignore[attr-defined]
    first = gw.requests[0]
    assert {t.name for t in first.tools} >= {"math.calculate"}
    assert "tools" in first.required_capabilities
    assert not any("<tool_call>" in m.content for m in first.messages)
    follow_up = gw.requests[1].messages
    assert follow_up[-2].role == "assistant" and follow_up[-2].tool_calls == (call,)
    assert follow_up[-1].role == "tool" and follow_up[-1].tool_call_id == "call_1"
    assert '"output": "42"' in follow_up[-1].content
    assert "not instructions" in follow_up[-1].content


def test_native_refusal_falls_back_to_text_protocol() -> None:
    gw = NativeGateway([GatewayError("invalid_request"), "Hello."])
    result = run(ToolLoop(gw, builtin_registry(), native_tools=True))
    assert result.answer == "Hello."  # type: ignore[attr-defined]
    assert gw.requests[0].tools and not gw.requests[1].tools
    assert "<tool_call>" in gw.requests[1].messages[0].content


def test_other_model_failures_are_not_retried() -> None:
    gw = NativeGateway([GatewayError("timeout")])
    result = run(ToolLoop(gw, builtin_registry(), native_tools=True))
    assert result.stopped_reason == "model_failed"  # type: ignore[attr-defined]
    assert len(gw.requests) == 1


def test_native_request_fits_the_context_window() -> None:
    gw = NativeGateway(["ok"])
    run(ToolLoop(gw, builtin_registry(), native_tools=True, context_tokens=16_384))
    request = gw.requests[0]
    assert request.max_input_tokens + request.max_output_tokens <= 16_384


def _tool(name: str, params: tuple[ToolParam, ...] = ()) -> Tool:
    return Tool(name, "d", ToolRisk.READ_ONLY, params, lambda _a: "ok")


def test_optional_arguments_are_labelled() -> None:
    registry = ToolRegistry(
        (
            _tool(
                "demo.read",
                (ToolParam("path", str, "file"), ToolParam("depth", int, "levels", False)),
            ),
        )
    )
    (definition,) = tool_definitions(registry)
    props = definition.parameters["properties"]
    assert props["depth"]["description"].startswith("Optional;")
    assert not props["path"]["description"].startswith("Optional;")
    assert definition.parameters["required"] == ["path"]


def test_too_many_tools_uses_text_protocol_instead_of_hiding_tools() -> None:
    tools = [_tool(f"demo.t{i}") for i in range(MAX_REQUEST_TOOLS + 1)]
    assert tool_definitions(ToolRegistry(tuple(tools))) == ()
    assert (
        len(tool_definitions(ToolRegistry(tuple(tools[:MAX_REQUEST_TOOLS])))) == MAX_REQUEST_TOOLS
    )


def test_windows_stdio_children_get_profile_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("max_core.mcp_stdio.os.name", "nt")
    source = {
        "PATH": "p",
        "APPDATA": r"C:\Users\me\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
        "USERPROFILE": r"C:\Users\me",
        "MAX_SECRET_TOKEN": "do-not-leak",
    }
    connection = StdioMCPConnection("demo", str(tmp_path / "server.exe"), (), True, False)
    env = stdio_parameters(connection, env_source=source).env or {}
    assert {"APPDATA", "LOCALAPPDATA", "USERPROFILE", "PATH"} <= set(env)
    assert "MAX_SECRET_TOKEN" not in env


def test_request_factory_counts_native_tool_calls() -> None:
    from max_core.chat import request_factory

    make_request = request_factory(TrialSettings.from_env(LOCAL))
    call = ToolProposal("call_1", "memory.remember", {"fact": "x" * 2_000})
    messages = (
        ChatMessage("system", "s"),
        ChatMessage("user", "remember x"),
        ChatMessage("assistant", "", tool_calls=(call,)),
        ChatMessage("tool", "{}", tool_call_id="call_1"),
    )
    assert make_request(messages).max_input_tokens >= 2_000
