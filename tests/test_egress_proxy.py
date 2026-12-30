"""Tests for M16 Stage 4 EgressTokenizationProxy, StreamingEgressGuard, and redaction telemetry."""

from __future__ import annotations

from max_core.gateway.contracts import ChatMessage
from max_core.gateway.egress_proxy import (
    EgressTokenizationProxy,
    StreamingEgressGuard,
    tokenization_enabled,
)
from max_core.route_stats import RouteKey, RouteStats


def test_tokenization_opt_in_flag() -> None:
    assert tokenization_enabled({}) is False
    assert tokenization_enabled({"MAX_EGRESS_TOKENIZE": "no"}) is False
    assert tokenization_enabled({"MAX_EGRESS_TOKENIZE": "yes"}) is True


def test_egress_tokenization_proxy_replaces_and_restores_ephemerally() -> None:
    proxy = EgressTokenizationProxy()
    secret = "sk-proj-synthetic1234567890abcdef"
    msgs = [
        ChatMessage("user", f"My key is {secret} and again {secret}"),
        ChatMessage("assistant", "ok"),
    ]
    tokenized = proxy.tokenize_messages(msgs)
    assert tokenized.redaction_count == 2
    assert secret not in tokenized.messages[0].content
    assert "[MAX_SECRET_1]" in tokenized.messages[0].content
    assert tokenized.restore("Use [MAX_SECRET_1] locally") == f"Use {secret} locally"
    assert secret not in repr(tokenized)
    tokenized.clear()
    assert tokenized.restore("Use [MAX_SECRET_1] locally") == "Use [MAX_SECRET_1] locally"


def test_streaming_egress_guard_catches_split_credential() -> None:
    guard = StreamingEgressGuard()
    assert guard.inspect_delta("Here is a token: sk-proj-syn") is False
    assert guard.inspect_delta("thetic1234567890abcdef") is True
    guard.reset()
    assert guard.inspect_delta("Normal text only.") is False


def test_route_stats_records_redaction_counts_without_secrets() -> None:
    stats = RouteStats()
    key = RouteKey("p", "m", "chat", False)
    stats.record_redaction(key, blocked=1, tokenized=2)
    snap = stats.summary()
    attempts = snap["routes"][0]["provider_attempts"]
    assert attempts["redactions_blocked"] == 1
    assert attempts["redactions_tokenized"] == 2
