"""Opt-in, bounded, metadata-only turn and provider-attempt routing statistics."""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from max_core.gateway import Gateway, GatewayError, GatewayRequest, GatewayResponse, HTTPAdapter
from max_core.gateway.contracts import InferenceDestination, ModelSpec, StreamEvent, TokenUsage
from max_core.gateway.normalize import actual_cost

MAX_ROUTES = 64
SAMPLES_PER_ROUTE = 200
_KIND = re.compile(r"^[a-z_]{1,20}$")
_CODES = frozenset(
    {
        "auth_failure",
        "budget_exceeded",
        "cloud_sensitive_content_blocked",
        "empty_response",
        "exception",
        "invalid_request",
        "invalid_tool_proposal",
        "malformed_provider_response",
        "model_mismatch",
        "no_eligible_provider",
        "provider_error",
        "provider_unavailable",
        "rate_limited",
        "response_too_large",
        "stream_interrupted",
        "stream_too_large",
        "timeout",
        "unknown",
        "other",
        "unsupported_capability",
    }
)
_ATTEMPT_OUTCOMES = frozenset({"completed", "denied", "error", "cancelled"})


def enabled(env: Mapping[str, str]) -> bool:
    return env.get("MAX_ROUTE_STATS", "").strip().lower() in {"on", "yes", "1", "true"}


@dataclass(frozen=True)
class RouteKey:
    provider: str
    model: str
    kind: str
    local: bool

    @classmethod
    def from_spec(cls, spec: ModelSpec, kind: str) -> RouteKey:
        # A loopback proxy may forward to a cloud provider.
        return cls(
            spec.provider_id,
            spec.model_id,
            kind,
            spec.inference_destination == InferenceDestination.VERIFIED_LOCAL,
        )

    def label(self) -> str:
        where = "local" if self.local else "cloud"
        return f"{self.provider}/{self.model} [{self.kind}, {where}]"


@dataclass
class _Route:
    outcomes: dict[str, int] = field(default_factory=dict)
    elapsed: deque[float] = field(default_factory=lambda: deque(maxlen=SAMPLES_PER_ROUTE))
    attempts: dict[str, int] = field(default_factory=dict)
    attempt_elapsed: deque[float] = field(default_factory=lambda: deque(maxlen=SAMPLES_PER_ROUTE))
    first_text: deque[float] = field(default_factory=lambda: deque(maxlen=SAMPLES_PER_ROUTE))
    input_tokens: int = 0
    input_samples: int = 0
    output_tokens: int = 0
    output_samples: int = 0
    estimated_cost: Decimal = Decimal(0)
    cost_samples: int = 0
    redactions_blocked: int = 0
    redactions_tokenized: int = 0


def _percentile(values: deque[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return round(ordered[index], 3)


def _elapsed(value: float) -> float | None:
    return max(0.0, min(value, 3600.0)) if math.isfinite(value) else None


def outcome_class(stopped_reason: str, error_code: str | None) -> str:
    if stopped_reason in {"answered", "step_limit"}:
        return stopped_reason
    code = error_code or "unknown"
    return "error:" + (code if code in _CODES else "other")


def _safe_key(key: RouteKey) -> RouteKey:
    if not _KIND.fullmatch(key.kind):
        return RouteKey(key.provider, key.model, "other", key.local)
    return key


def _count(value: int | None) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


class RouteStats:
    def __init__(self) -> None:
        self._routes: dict[RouteKey, _Route] = {}
        self._lock = threading.Lock()
        self._dropped = 0
        self._generation = 0

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def _route(self, key: RouteKey, generation: int | None) -> _Route | None:
        # Called with lock held; in-flight work cannot restore cleared telemetry.
        if generation is not None and generation != self._generation:
            return None
        key = _safe_key(key)
        route = self._routes.get(key)
        if route is None:
            if len(self._routes) >= MAX_ROUTES:
                self._dropped += 1
                return None
            route = self._routes[key] = _Route()
        return route

    def record(
        self,
        key: RouteKey,
        outcome: str,
        elapsed_seconds: float,
        *,
        generation: int | None = None,
    ) -> None:
        if outcome not in {"answered", "step_limit"}:
            outcome = outcome_class("model_failed", outcome.removeprefix("error:"))
        with self._lock:
            route = self._route(key, generation)
            if route is None:
                return
            route.outcomes[outcome] = route.outcomes.get(outcome, 0) + 1
            elapsed = _elapsed(elapsed_seconds)
            if elapsed is not None:
                route.elapsed.append(elapsed)

    def record_attempt(
        self,
        key: RouteKey,
        outcome: str,
        elapsed_seconds: float,
        *,
        generation: int,
        usage: TokenUsage | None = None,
        estimated_cost: Decimal | None = None,
        first_text: float | None = None,
    ) -> None:
        if outcome not in _ATTEMPT_OUTCOMES:
            outcome = "error"
        with self._lock:
            route = self._route(key, generation)
            if route is None:
                return
            route.attempts[outcome] = route.attempts.get(outcome, 0) + 1
            elapsed = _elapsed(elapsed_seconds)
            if elapsed is not None:
                route.attempt_elapsed.append(elapsed)
            if first_text is not None and (first := _elapsed(first_text)) is not None:
                route.first_text.append(first)
            if usage is not None:
                if (count := _count(usage.input_tokens)) is not None:
                    route.input_tokens += count
                    route.input_samples += 1
                if (count := _count(usage.output_tokens)) is not None:
                    route.output_tokens += count
                    route.output_samples += 1
            if (
                estimated_cost is not None
                and estimated_cost.is_finite()
                and 0 <= estimated_cost <= Decimal("1000000000000")
            ):
                route.estimated_cost += estimated_cost
                route.cost_samples += 1

    def summary(self) -> dict[str, Any]:
        with self._lock:
            routes: list[dict[str, Any]] = []
            for key, route in self._routes.items():
                calls = sum(route.outcomes.values())
                ok = route.outcomes.get("answered", 0)
                attempts = sum(route.attempts.values())
                routes.append(
                    {
                        "route": key.label(),
                        "provider": key.provider,
                        "model": key.model,
                        "kind": key.kind,
                        "local": key.local,
                        "calls": calls,
                        "answered_rate": round(ok / calls, 3) if calls else None,
                        "outcomes": dict(sorted(route.outcomes.items())),
                        "p50_seconds": _percentile(route.elapsed, 0.5),
                        "p95_seconds": _percentile(route.elapsed, 0.95),
                        "timed_samples": len(route.elapsed),
                        # Legacy turn schema: these are not derived from turn counts.
                        "tokens": "unknown",
                        "cost_usd": "unknown",
                        "provider_attempts": {
                            "count": attempts,
                            "outcomes": dict(sorted(route.attempts.items())),
                            "p50_seconds": _percentile(route.attempt_elapsed, 0.5),
                            "p95_seconds": _percentile(route.attempt_elapsed, 0.95),
                            "timed_samples": len(route.attempt_elapsed),
                            "first_text_p50_seconds": _percentile(route.first_text, 0.5),
                            "first_text_p95_seconds": _percentile(route.first_text, 0.95),
                            "first_text_samples": len(route.first_text),
                            "reported_input_tokens": route.input_tokens
                            if route.input_samples
                            else None,
                            "input_usage_samples": route.input_samples,
                            "reported_output_tokens": route.output_tokens
                            if route.output_samples
                            else None,
                            "output_usage_samples": route.output_samples,
                            "estimated_cost_usd": str(route.estimated_cost)
                            if route.cost_samples
                            else None,
                            "cost_samples": route.cost_samples,
                            "redactions_blocked": route.redactions_blocked,
                            "redactions_tokenized": route.redactions_tokenized,
                        },
                    }
                )
            routes.sort(key=lambda r: (-int(r["calls"]), str(r["route"])))
            return {
                "routes": routes,
                "routes_not_tracked": self._dropped,
                "note": (
                    "Metadata only, in memory. Usage and estimated cost cover reported samples "
                    "only, not actual billing. Turn and provider-attempt counts differ."
                ),
            }

    def record_redaction(
        self,
        key: RouteKey,
        *,
        blocked: int = 0,
        tokenized: int = 0,
        generation: int | None = None,
    ) -> None:
        if blocked <= 0 and tokenized <= 0:
            return
        with self._lock:
            route = self._route(key, generation)
            if route is None:
                return
            if blocked > 0:
                route.redactions_blocked += blocked
            if tokenized > 0:
                route.redactions_tokenized += tokenized

    def clear(self) -> None:
        with self._lock:
            self._routes.clear()
            self._dropped = 0
            self._generation += 1


class ObservedGateway(Gateway):
    """One configured route, same admission and HTTP behavior as Gateway.

    This wrapper is attached only by the host when opt-in is enabled. It never
    stores request text, response text, endpoints, provider errors or credentials in stats.
    """

    def __init__(
        self,
        spec: ModelSpec,
        adapter: HTTPAdapter,
        stats: RouteStats,
        kind: str,
    ) -> None:
        super().__init__((spec,), adapter)
        self._observed_spec = spec
        self._stats = stats
        self._key = RouteKey.from_spec(spec, kind)

    async def complete(self, request: GatewayRequest) -> GatewayResponse:
        generation = self._stats.generation()
        started = time.monotonic()
        outcome = "error"
        result: GatewayResponse | None = None
        try:
            result = await super().complete(request)
            outcome = "completed"
            return result
        except GatewayError as exc:
            if exc.code in {"no_eligible_provider", "cloud_sensitive_content_blocked"}:
                outcome = "denied"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self._stats.record_attempt(
                self._key,
                outcome,
                time.monotonic() - started,
                generation=generation,
                usage=result.usage if result is not None else None,
                estimated_cost=result.estimated_cost_usd if result is not None else None,
            )

    async def stream(self, request: GatewayRequest) -> AsyncIterator[StreamEvent]:
        generation = self._stats.generation()
        started = time.monotonic()
        outcome = "error"
        usage: TokenUsage | None = None
        first_text: float | None = None
        completed = False
        upstream = cast(AsyncGenerator[StreamEvent, None], super().stream(request))
        try:
            async for event in upstream:
                if event.kind == "content_delta" and event.text and first_text is None:
                    first_text = time.monotonic() - started
                if event.kind == "usage":
                    usage = event.usage
                if event.kind == "complete":
                    completed = True
                yield event
            outcome = "completed" if completed else "error"
        except GatewayError as exc:
            if exc.code in {"no_eligible_provider", "cloud_sensitive_content_blocked"}:
                outcome = "denied"
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        finally:
            try:
                await upstream.aclose()
            finally:
                self._stats.record_attempt(
                    self._key,
                    outcome,
                    time.monotonic() - started,
                    generation=generation,
                    usage=usage,
                    estimated_cost=actual_cost(self._observed_spec, usage),
                    first_text=first_text,
                )


class Timer:
    """Monotonic, so clock changes don't matter."""

    def __init__(self) -> None:
        self._start = time.monotonic()
        self.seconds = 0.0

    def __enter__(self) -> Timer:
        self._start = time.monotonic()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.seconds = time.monotonic() - self._start


__all__ = ["ObservedGateway", "RouteKey", "RouteStats", "Timer", "enabled", "outcome_class"]
