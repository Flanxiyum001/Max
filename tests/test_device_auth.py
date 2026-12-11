"""Issue #33 slice: device-bound web sessions and passkey step-up.

A tiny software authenticator produces real WebAuthn registration and assertion
responses (P-256, "none" attestation), so verification runs through the real
py_webauthn checks: challenge, origin, RP ID, user verification, signature and
sign count. No real device is involved; real-device tests remain open.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
from pathlib import Path
from typing import Any

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from max_core.web.device_auth import DeviceAuthError, Passkeys, SessionRegistry

ORIGIN = "https://max.example.test"
PASS = "correct horse battery"


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SoftAuthenticator:
    def __init__(self, origin: str = ORIGIN, rp_id: str = "max.example.test") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = b"soft-credential-0001"
        self.origin = origin
        self.rp_id = rp_id
        self.count = 0
        self.user_verified = True

    def _client_data(self, kind: str, challenge: str) -> bytes:
        return json.dumps(
            {"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}
        ).encode()

    def _flags(self, attested: bool) -> int:
        return 0x01 | (0x04 if self.user_verified else 0) | (0x40 if attested else 0)

    def register(self, options: dict[str, Any]) -> dict[str, Any]:
        numbers = self.key.public_key().public_numbers()
        cose = cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big"),
            }
        )
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + bytes([self._flags(True)])
            + struct.pack(">I", self.count)
            + bytes(16)
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + cose
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(self._client_data("webauthn.create", options["challenge"])),
                "attestationObject": b64(attestation),
            },
        }

    def assert_(self, options: dict[str, Any]) -> dict[str, Any]:
        self.count += 1
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + bytes([self._flags(False)])
            + struct.pack(">I", self.count)
        )
        client_data = self._client_data("webauthn.get", options["challenge"])
        signature = self.key.sign(
            auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "authenticatorData": b64(auth_data),
                "signature": b64(signature),
                "userHandle": b64(b"max-owner"),
            },
        }


# --- sessions -----------------------------------------------------------------


def test_session_cookie_needs_server_record_and_signature(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path, b"k" * 32, 3600)
    token = registry.create("Mozilla/5.0 (iPhone; CPU iPhone OS) Safari/605.1")
    session_id = registry.check(token)
    assert session_id is not None
    stored = (tmp_path / "web-sessions.json").read_text()
    assert session_id not in stored  # only a hash is kept
    assert registry.list(session_id)[0]["label"] == "iPhone Safari"
    assert registry.list(session_id)[0]["current"] is True

    sid, expires, sig = token.split(".")
    assert registry.check(f"{sid}.{int(expires) + 999}.{sig}") is None  # extended expiry
    assert registry.check(f"other.{expires}.{sig}") is None
    assert SessionRegistry(tmp_path, b"x" * 32, 3600).check(token) is None  # other secret
    assert registry.check(token, now=int(expires) + 1) is None  # expired

    registry.revoke(registry.list()[0]["id"])
    assert registry.check(token) is None  # revoked: the signed cookie alone is not enough


def test_revoke_all_and_session_cap(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path, b"k" * 32, 3600)
    tokens = [registry.create() for _ in range(25)]
    assert registry.check(tokens[0]) is None  # oldest dropped beyond the cap
    assert registry.check(tokens[-1]) is not None
    assert registry.revoke_all() == 20
    assert all(registry.check(t) is None for t in tokens)


# --- passkeys -----------------------------------------------------------------


def test_origin_must_be_exact_https(tmp_path: Path) -> None:
    for bad in ("", "http://max.example.test", "https://max.example.test/path", "javascript:x"):
        assert not Passkeys(tmp_path, {"MAX_WEB_ORIGIN": bad}).configured
    assert Passkeys(tmp_path, {"MAX_WEB_ORIGIN": "http://localhost:8765"}).rp_id == "localhost"
    with pytest.raises(DeviceAuthError, match="passkeys_not_configured"):
        Passkeys(tmp_path, {}).registration_options("s")


def _registered(tmp_path: Path, auth: SoftAuthenticator) -> Passkeys:
    keys = Passkeys(tmp_path, {"MAX_WEB_ORIGIN": ORIGIN})
    assert not keys.required()
    options = json.loads(keys.registration_options("sess-1"))
    assert options["authenticatorSelection"]["userVerification"] == "required"
    keys.register("sess-1", auth.register(options), "Windows Chrome/1")
    assert keys.required()
    return keys


def test_stepup_is_bound_single_use_and_counts_signatures(tmp_path: Path) -> None:
    auth = SoftAuthenticator()
    keys = _registered(tmp_path, auth)
    options = json.loads(keys.stepup_options("sess-1", "job-1", "appr-1"))
    assertion = auth.assert_(options)
    # Bound to session, job and approval: any mismatch fails and burns the challenge.
    for args in (("sess-2", "job-1", "appr-1"),):
        with pytest.raises(DeviceAuthError, match="passkey_challenge_invalid"):
            keys.verify_stepup(*args, assertion)
    options = json.loads(keys.stepup_options("sess-1", "job-1", "appr-1"))
    assertion = auth.assert_(options)
    with pytest.raises(DeviceAuthError, match="passkey_challenge_invalid"):
        keys.verify_stepup("sess-1", "job-1", "appr-OTHER", assertion)
    options = json.loads(keys.stepup_options("sess-1", "job-1", "appr-1"))
    assertion = auth.assert_(options)
    keys.verify_stepup("sess-1", "job-1", "appr-1", assertion)
    with pytest.raises(DeviceAuthError, match="passkey_challenge_invalid"):
        keys.verify_stepup("sess-1", "job-1", "appr-1", assertion)  # replay
    assert keys.credentials()[0]["sign_count"] == auth.count


def test_stepup_rejects_wrong_origin_missing_uv_and_cloned_counter(tmp_path: Path) -> None:
    auth = SoftAuthenticator()
    keys = _registered(tmp_path, auth)

    def attempt() -> None:
        options = json.loads(keys.stepup_options("sess-1", "j", "a"))
        keys.verify_stepup("sess-1", "j", "a", auth.assert_(options))

    attempt()
    auth.origin = "https://evil.example.test"
    with pytest.raises(DeviceAuthError, match="passkey_rejected"):
        attempt()
    auth.origin = ORIGIN
    auth.user_verified = False
    with pytest.raises(DeviceAuthError, match="passkey_rejected"):
        attempt()
    auth.user_verified = True
    auth.count = 0  # a cloned authenticator replays an old counter
    with pytest.raises(DeviceAuthError, match="passkey_rejected"):
        attempt()


# --- web app ------------------------------------------------------------------


class _Job:
    def __init__(self) -> None:
        self.status = "approval"
        self.approval = {"id": "appr-1", "tool": "notes.add"}
        self._approval_lock = threading.Lock()
        self._event = threading.Event()
        self._allowed: bool | None = None


def _client(tmp_path: Path, **extra: str) -> TestClient:
    from max_core.web.app import create_app

    env = {
        "MAX_WEB_PASSCODE": PASS,
        "MAX_WEB_INSECURE_COOKIE": "yes",
        "MAX_DATA_DIR": str(tmp_path),
        "MAX_WEB_ORIGIN": ORIGIN,
        **extra,
    }
    return TestClient(create_app(env, session_factory=lambda: None), base_url=ORIGIN)


def _jobs(client: TestClient) -> dict[str, Any]:
    for route in client.app.routes:  # type: ignore[attr-defined]
        if getattr(route, "path", "") == "/api/job/{job_id}/approve":
            closure = route.endpoint.__closure__  # type: ignore[attr-defined]
            for cell in closure or ():
                if isinstance(cell.cell_contents, dict):
                    return cell.cell_contents  # type: ignore[no-any-return]
    raise AssertionError("jobs dict not found")


def test_logout_and_revoke_all_end_sessions_server_side(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client.post("/api/login", json={"passcode": PASS})
    stolen = client.cookies.get("max_web")
    assert client.get("/api/security").status_code == 200
    client.post("/api/logout")
    other = _client(tmp_path)
    other.cookies.set("max_web", str(stolen))
    assert other.get("/api/security").status_code == 401  # copied cookie is dead too

    client.post("/api/login", json={"passcode": PASS})
    phone = _client(tmp_path)
    phone.post("/api/login", json={"passcode": PASS})
    assert len(client.get("/api/security").json()["sessions"]) == 2
    client.post("/api/sessions/revoke-all")
    assert phone.get("/api/security").status_code == 401


def test_allowing_needs_bound_passkey_once_registered_denying_never(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client.post("/api/login", json={"passcode": PASS})
    auth = SoftAuthenticator()
    options = client.post("/api/passkeys/register/options").json()
    assert (
        client.post(
            "/api/passkeys/register", json={"credential": auth.register(options)}
        ).status_code
        == 200
    )
    # A second passkey can't be added just by holding a session.
    assert client.post("/api/passkeys/register/options").status_code == 409

    jobs = _jobs(client)
    jobs["job-1"] = job = _Job()
    body = {"allow": True, "approval_id": "appr-1"}
    assert client.post("/api/job/job-1/approve", json=body).json()["detail"] == "passkey_required"

    options = client.post("/api/job/job-1/stepup").json()
    assertion = auth.assert_(options)
    ok = client.post("/api/job/job-1/approve", json={**body, "passkey": assertion})
    assert ok.json() == {"ok": True} and job._allowed is True

    jobs["job-2"] = deny_job = _Job()
    no = client.post("/api/job/job-2/approve", json={"allow": False, "approval_id": "appr-1"})
    assert no.json() == {"ok": True} and deny_job._allowed is False


def test_forced_passkey_without_origin_fails_closed(tmp_path: Path) -> None:
    client = _client(tmp_path, MAX_WEB_ORIGIN="", MAX_WEB_PASSKEY_REQUIRED="yes")
    client.post("/api/login", json={"passcode": PASS})
    _jobs(client)["job-1"] = _Job()
    response = client.post("/api/job/job-1/approve", json={"allow": True, "approval_id": "appr-1"})
    assert response.status_code == 403
    assert response.json()["detail"] == "passkey_required_but_not_configured"
