"""M16 Stage 4: Opt-in request-bound egress redaction/tokenization proxy & streaming guard.

Default policy remains deny-before-egress for cloud requests containing recognized
high-confidence credentials. Only when explicitly opted in per-request (or via
``MAX_EGRESS_TOKENIZE=yes``) does ``EgressTokenizationProxy`` replace recognized
secrets with ephemeral request-scoped placeholders (``[MAX_SECRET_1]``, ...).
Token maps live strictly in memory for the single request lifecycle and are
never persisted, logged, or returned in telemetry.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from max_core.gateway.contracts import ChatMessage
from max_core.gateway.privacy_guard import _CREDENTIAL_MARKERS


def tokenization_enabled(env: Mapping[str, str] | None = None) -> bool:
    raw = (env or {}).get("MAX_EGRESS_TOKENIZE", "").strip().lower()
    return raw in {"on", "yes", "1", "true"}


@dataclass(slots=True, repr=False)
class TokenizedRequest:
    """Ephemeral, request-bound tokenized messages and restore map."""

    messages: tuple[ChatMessage, ...]
    redaction_count: int
    _tokens: dict[str, str] = field(default_factory=dict, repr=False)

    def restore(self, text: str) -> str:
        """Restore placeholders locally for owner display; never call before cloud egress."""
        if not text or not self._tokens:
            return text
        out = text
        for placeholder, secret in self._tokens.items():
            out = out.replace(placeholder, secret)
        return out

    def clear(self) -> None:
        self._tokens.clear()


class EgressTokenizationProxy:
    """Stateless-across-requests proxy that tokenizes recognized secrets per request."""

    def __init__(self, *, max_tokens: int = 32) -> None:
        if max_tokens < 1:
            raise ValueError("invalid_max_tokens")
        self._max_tokens = max_tokens

    def tokenize_messages(self, messages: Sequence[ChatMessage]) -> TokenizedRequest:
        reverse_map: dict[str, str] = {}
        token_map: dict[str, str] = {}
        count = 0
        out_messages: list[ChatMessage] = []

        def _replace(match_text: str) -> str:
            nonlocal count
            count += 1
            existing = reverse_map.get(match_text)
            if existing is not None:
                return existing
            if len(token_map) >= self._max_tokens:
                return "[secret withheld]"
            placeholder = f"[MAX_SECRET_{len(token_map) + 1}]"
            reverse_map[match_text] = placeholder
            token_map[placeholder] = match_text
            return placeholder

        for msg in messages:
            content = msg.content
            for pattern in _CREDENTIAL_MARKERS:
                content = pattern.sub(lambda m: _replace(m.group(0)), content)
            out_messages.append(
                ChatMessage(
                    role=msg.role,
                    content=content,
                    tool_call_id=msg.tool_call_id,
                    tool_calls=msg.tool_calls,
                )
            )

        return TokenizedRequest(
            messages=tuple(out_messages),
            redaction_count=count,
            _tokens=token_map,
        )


class StreamingEgressGuard:
    """Sliding-window guard that catches credentials split across streaming chunks."""

    def __init__(self, *, window_chars: int = 256) -> None:
        if window_chars < 64:
            raise ValueError("invalid_window_chars")
        self._window_chars = window_chars
        self._tail = ""

    def inspect_delta(self, delta: str) -> bool:
        """Return True if a high-confidence credential is detected across recent deltas."""
        if not delta:
            return False
        combined = self._tail + delta
        for pattern in _CREDENTIAL_MARKERS:
            if pattern.search(combined) is not None:
                self._tail = ""
                return True
        self._tail = combined[-self._window_chars :]
        return False

    def reset(self) -> None:
        self._tail = ""
