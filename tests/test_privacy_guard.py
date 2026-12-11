"""Issue #41: local redaction for voice egress (synthetic credentials only)."""

from __future__ import annotations

import pytest

from max_core.gateway import ChatMessage
from max_core.gateway.privacy_guard import (
    contains_high_confidence_secret,
    redact_high_confidence_secrets,
)
from max_core.voice.speakable import speakable

SAMPLES = [
    "ghp_" + "a" * 36,
    "sk-proj-" + "B" * 24,
    "AKIA" + "C" * 16,
    "Authorization: Bearer " + "d" * 24,
    "export STRIPE_API_KEY=" + "e" * 20,
    "-----BEGIN OPENSSH PRIVATE KEY-----",
]


@pytest.mark.parametrize("secret", SAMPLES)
def test_every_detected_credential_is_redacted(secret: str) -> None:
    text, count = redact_high_confidence_secrets(f"before {secret} after")
    assert count >= 1
    assert not contains_high_confidence_secret([ChatMessage("user", text)])
    assert text.startswith("before") and text.endswith("after")


def test_plain_text_is_untouched() -> None:
    plain = "Call Asha at 5, the meeting id is 42, token bucket size 16."
    assert redact_high_confidence_secrets(plain) == (plain, 0)
    assert redact_high_confidence_secrets("") == ("", 0)
    assert redact_high_confidence_secrets(None) == ("", 0)  # type: ignore[arg-type]


@pytest.mark.parametrize("secret", SAMPLES)
def test_desktop_voice_never_reads_a_credential(secret: str) -> None:
    spoken = speakable(f"Done. Your new key is {secret}. Store it somewhere safe.")
    assert "a secret I won't read out" in spoken
    assert "Store it somewhere safe" in spoken
    assert not contains_high_confidence_secret([ChatMessage("user", spoken)])
