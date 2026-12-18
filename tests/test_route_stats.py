"""Issue #40: opt-in, metadata-only route statistics."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from max_core.route_stats import (
    MAX_ROUTES,
    RouteKey,
    RouteStats,
    enabled,
    outcome_class,
)

KEY = RouteKey("freellmapi", "llama-3.3-70b", "chat", False)


def test_off_by_default() -> None:
    assert not enabled({})
    assert enabled({"MAX_ROUTE_STATS": "on"})


def test_outcomes_only_keep_fixed_codes() -> None:
    assert outcome_class("answered", None) == "answered"
    assert outcome_class("step_limit", None) == "step_limit"
    assert outcome_class("model_failed", "rate_limited") == "error:rate_limited"
    assert outcome_class("model_failed", "HTTP 500: {secret body}") == "error:other"
    assert outcome_class("model_failed", None) == "error:unknown"


def test_percentiles_counts_and_unknown_usage() -> None:
    stats = RouteStats()
    for i in range(1, 101):
        stats.record(KEY, "answered" if i % 10 else "error:timeout", i / 10)
    (route,) = stats.summary()["routes"]
    assert route["calls"] == 100 and route["answered_rate"] == 0.9
    assert route["outcomes"] == {"answered": 90, "error:timeout": 10}
    assert route["p50_seconds"] == pytest.approx(5.0, abs=0.11)
    assert route["p95_seconds"] == pytest.approx(9.5, abs=0.11)
    assert route["tokens"] == "unknown" and route["cost_usd"] == "unknown"
    assert route["route"] == "freellmapi/llama-3.3-70b [chat, cloud]"


def test_storage_is_bounded() -> None:
    stats = RouteStats()
    for _ in range(300):
        stats.record(KEY, "answered", 1.0)
    assert stats.summary()["routes"][0]["timed_samples"] == 200
    for i in range(MAX_ROUTES + 5):
        stats.record(RouteKey("p", f"m{i}", "chat", True), "answered", 1.0)
    summary = stats.summary()
    assert len(summary["routes"]) == MAX_ROUTES
    assert summary["routes_not_tracked"] == 6
    stats.clear()
    assert stats.summary()["routes"] == []


def test_spoofed_kind_is_normalised() -> None:
    stats = RouteStats()
    stats.record(RouteKey("p", "m", "chat; DROP", False), "answered", 1.0)
    assert stats.summary()["routes"][0]["kind"] == "other"


def _session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_on: bool, answer: str):  # type: ignore[no-untyped-def]
    from max_core.assistant_session import AssistantSession, SessionOptions
    from max_core.gateway_trial import TrialSettings
    from tests.test_assistant_tools import CLOUD_ENV

    if env_on:
        monkeypatch.setenv("MAX_ROUTE_STATS", "on")
    else:
        monkeypatch.delenv("MAX_ROUTE_STATS", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "x", "model": body["model"],
            "choices": [{"message": {"role": "assistant", "content": answer},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})  # fmt: skip

    return AssistantSession(
        TrialSettings.from_env(dict(CLOUD_ENV)),
        SessionOptions(tmp_path, None, False, False, False),
        transport=httpx.MockTransport(handler),
    )


def test_session_records_metadata_but_never_text(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    session = _session(tmp_path, monkeypatch, True, "The answer is PRIVATE-REPLY-42")
    try:
        session.ask("my bank PIN question PRIVATE-PROMPT-7")
        summary = session.route_stats_summary()
    finally:
        session.close()
    assert summary is not None
    (route,) = summary["routes"]
    assert route["calls"] == 1 and route["outcomes"] == {"answered": 1}
    assert route["p50_seconds"] is not None and route["local"] is False
    attempts = route["provider_attempts"]
    assert attempts["count"] >= 1
    assert attempts["reported_input_tokens"] >= 1
    assert attempts["reported_output_tokens"] >= 1
    dumped = json.dumps(summary)
    assert "PRIVATE" not in dumped and "PIN" not in dumped


def test_session_off_records_nothing(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    session = _session(tmp_path, monkeypatch, False, "hi")
    try:
        session.ask("hello")
        assert session.route_stats is None and session.route_stats_summary() is None
    finally:
        session.close()


def test_web_endpoint_requires_login_and_reports_disabled() -> None:
    from fastapi.testclient import TestClient

    from max_core.web.app import create_app

    client = TestClient(
        create_app(
            {"MAX_WEB_PASSCODE": "correct horse battery", "MAX_WEB_INSECURE_COOKIE": "yes"},
            session_factory=lambda: None,
        )
    )
    assert client.get("/api/route-stats").status_code == 401
    client.post("/api/login", json={"passcode": "correct horse battery"})
    assert client.get("/api/route-stats").json() == {"enabled": False, "routes": []}
    assert client.post("/api/route-stats/clear").json() == {"ok": True}
