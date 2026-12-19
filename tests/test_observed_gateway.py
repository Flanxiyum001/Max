"""Provider telemetry, using mock HTTP and no live provider requests."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from max_core.gateway import (
    ChatMessage,
    Dialect,
    GatewayError,
    GatewayRequest,
    HTTPAdapter,
    InferenceDestination,
    ModelSpec,
    Privacy,
)
from max_core.route_stats import ObservedGateway, RouteKey, RouteStats

SPEC = ModelSpec(
    "proxy",
    "test",
    Dialect.OPENAI_CHAT,
    "http://localhost:9999/v1/chat/completions",
    True,
    4096,
    InferenceDestination.CLOUD,
    input_usd_per_million=Decimal(1),
    output_usd_per_million=Decimal(2),
    api_key="synthetic-key",
)
REQUEST = GatewayRequest(
    "fixture",
    (ChatMessage("user", "private-message"),),
    Privacy.PUBLIC,
    100,
    100,
    max_cost_usd=Decimal("0.05"),
    cloud_allowed=True,
)


def payload(*, report_usage: bool) -> dict:
    result = {
        "model": "test",
        "choices": [
            {"message": {"role": "assistant", "content": "private-answer"}, "finish_reason": "stop"}
        ],
    }
    if report_usage:
        result["usage"] = {"prompt_tokens": 20, "completion_tokens": 10}
    return result


def test_reports_actual_available_usage_and_proxy_destination_not_endpoint() -> None:
    stats = RouteStats()
    responses = iter((payload(report_usage=True), payload(report_usage=False)))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=next(responses)))
        ) as client:
            gateway = ObservedGateway(SPEC, HTTPAdapter(client), stats, "chat")
            await gateway.complete(REQUEST)
            await gateway.complete(REQUEST)

    asyncio.run(run())
    (route,) = stats.summary()["routes"]
    assert route["local"] is False
    attempts = route["provider_attempts"]
    assert attempts["count"] == 2 and attempts["outcomes"] == {"completed": 2}
    assert attempts["reported_input_tokens"] == 20 and attempts["input_usage_samples"] == 1
    assert attempts["reported_output_tokens"] == 10 and attempts["output_usage_samples"] == 1
    assert Decimal(attempts["estimated_cost_usd"]) == Decimal("0.00004")
    assert attempts["cost_samples"] == 1 and attempts["first_text_samples"] == 0
    dump = json.dumps(stats.summary())
    for secret in ("private-message", "private-answer", "synthetic-key", "localhost"):
        assert secret not in dump


def test_denied_route_never_calls_provider() -> None:
    stats = RouteStats()

    def forbidden(_: httpx.Request) -> httpx.Response:
        pytest.fail("denied request reached provider")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
            gateway = ObservedGateway(SPEC, HTTPAdapter(client), stats, "chat")
            with pytest.raises(GatewayError, match="no_eligible_provider"):
                await gateway.complete(replace(REQUEST, cloud_allowed=False))

    asyncio.run(run())
    attempts = stats.summary()["routes"][0]["provider_attempts"]
    assert attempts["outcomes"] == {"denied": 1}
    assert attempts["reported_input_tokens"] is None
    assert attempts["estimated_cost_usd"] is None


def test_stream_measures_first_text_and_terminal_usage() -> None:
    stats = RouteStats()
    frames = [
        {"model": "test", "choices": [{"delta": {"content": "hello"}, "finish_reason": None}]},
        {"model": "test", "choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"model": "test", "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    ]
    data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    text=data,
                    headers={"content-type": "text/event-stream"},
                )
            )
        ) as client:
            gateway = ObservedGateway(SPEC, HTTPAdapter(client), stats, "chat")
            events = [event async for event in gateway.stream(REQUEST)]
            assert events[-1].kind == "complete"

    asyncio.run(run())
    attempts = stats.summary()["routes"][0]["provider_attempts"]
    assert attempts["outcomes"] == {"completed": 1}
    assert attempts["reported_input_tokens"] == 10
    assert attempts["first_text_samples"] == 1
    assert attempts["first_text_p50_seconds"] is not None


def test_clear_fences_inflight_attempt_and_turn() -> None:
    stats = RouteStats()
    key = RouteKey.from_spec(SPEC, "chat")
    generation = stats.generation()
    stats.clear()
    stats.record(key, "answered", 1, generation=generation)
    stats.record_attempt(key, "completed", 1, generation=generation)
    assert stats.summary()["routes"] == []


def test_error_codes_cannot_expand_telemetry_or_store_arbitrary_text() -> None:
    stats = RouteStats()
    key = RouteKey.from_spec(SPEC, "chat")
    for i in range(300):
        stats.record(key, f"error:secret_{i}", 1)
    assert stats.summary()["routes"][0]["outcomes"] == {"error:other": 300}


def test_stream_close_is_not_reported_as_success() -> None:
    stats = RouteStats()
    frames = [
        {"model": "test", "choices": [{"delta": {"content": "hello"}, "finish_reason": None}]},
        {"model": "test", "choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, text=data, headers={"content-type": "text/event-stream"}
                )
            )
        ) as client:
            gateway = ObservedGateway(SPEC, HTTPAdapter(client), stats, "chat")
            stream = gateway.stream(REQUEST)
            await anext(stream)
            await stream.aclose()  # type: ignore[attr-defined]

    asyncio.run(run())
    attempts = stats.summary()["routes"][0]["provider_attempts"]
    assert attempts["outcomes"] == {"cancelled": 1}
    assert attempts["reported_input_tokens"] is None
