"""Opt-in, metadata-only routing statistics (issue #40, first slice).

Answers "which model route is fast and reliable for which kind of request?"
without storing anything the owner said. Off unless ``MAX_ROUTE_STATS=on``.

Per route (provider id + model id + request kind + local/cloud) it keeps, in
memory only:

- outcome counts: ``answered``, ``step_limit`` and ``error:<code>`` where the
  code is a fixed gateway code (anything else becomes ``error:other``);
- end-to-end elapsed time for the last 200 calls, reported as p50 / p95;
- tokens and cost as ``"unknown"``: the current loop doesn't report measured
  usage, and an invented number would be worse than none. Time to first
  streamed text or audio isn't recorded either, because this path doesn't
  stream.

No prompts, answers, tool arguments, error bodies or personal data are kept.
At most 64 routes; restarting MAX or ``clear()`` drops everything. There is no
shadow routing here: nothing is ever sent to a second model.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

MAX_ROUTES = 64
SAMPLES_PER_ROUTE = 200
_CODE = re.compile(r"^[a-z0-9_]{1,40}$")
_KIND = re.compile(r"^[a-z_]{1,20}$")


def enabled(env: Mapping[str, str]) -> bool:
    return env.get("MAX_ROUTE_STATS", "").strip().lower() in {"on", "yes", "1", "true"}


@dataclass(frozen=True)
class RouteKey:
    provider: str
    model: str
    kind: str
    local: bool

    def label(self) -> str:
        where = "local" if self.local else "cloud"
        return f"{self.provider}/{self.model} [{self.kind}, {where}]"


@dataclass
class _Route:
    outcomes: dict[str, int] = field(default_factory=dict)
    elapsed: deque[float] = field(default_factory=lambda: deque(maxlen=SAMPLES_PER_ROUTE))


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def outcome_class(stopped_reason: str, error_code: str | None) -> str:
    if stopped_reason in {"answered", "step_limit"}:
        return stopped_reason
    code = error_code or "unknown"
    return "error:" + (code if _CODE.fullmatch(code) else "other")


class RouteStats:
    def __init__(self) -> None:
        self._routes: dict[RouteKey, _Route] = {}
        self._lock = threading.Lock()
        self._dropped = 0

    def record(self, key: RouteKey, outcome: str, elapsed_seconds: float) -> None:
        if not _KIND.fullmatch(key.kind):
            key = RouteKey(key.provider, key.model, "other", key.local)
        with self._lock:
            route = self._routes.get(key)
            if route is None:
                if len(self._routes) >= MAX_ROUTES:
                    self._dropped += 1
                    return
                route = self._routes[key] = _Route()
            route.outcomes[outcome] = route.outcomes.get(outcome, 0) + 1
            route.elapsed.append(max(0.0, min(float(elapsed_seconds), 3600.0)))

    def summary(self) -> dict[str, Any]:
        with self._lock:
            routes: list[dict[str, Any]] = []
            for key, route in self._routes.items():
                calls = sum(route.outcomes.values())
                ok = route.outcomes.get("answered", 0)
                times = list(route.elapsed)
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
                        "p50_seconds": round(_percentile(times, 0.5), 3) if times else None,
                        "p95_seconds": round(_percentile(times, 0.95), 3) if times else None,
                        "timed_samples": len(times),
                        "tokens": "unknown",
                        "cost_usd": "unknown",
                    }
                )
            routes.sort(key=lambda r: (-int(r["calls"]), str(r["route"])))
            return {
                "routes": routes,
                "routes_not_tracked": self._dropped,
                "note": "Metadata only, in memory, since MAX started. Small samples are noisy.",
            }

    def clear(self) -> None:
        with self._lock:
            self._routes.clear()
            self._dropped = 0


class Timer:
    """``with Timer() as t: ...`` then ``t.seconds``; monotonic, so clock changes don't matter."""

    def __init__(self) -> None:
        self._start = time.monotonic()
        self.seconds = 0.0

    def __enter__(self) -> Timer:
        self._start = time.monotonic()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.seconds = time.monotonic() - self._start


__all__ = ["RouteKey", "RouteStats", "Timer", "enabled", "outcome_class"]
