"""Device-bound web sessions and passkey step-up for the web orb (issue #33, first slice).

Sessions
    Each login creates a server-side session record (one per browser/device).
    The cookie carries ``<session id>.<expiry>.<hmac>``; the server keeps only a
    SHA-256 of the session id, so the stored file can't be replayed as a
    cookie. Logging out deletes the record, and the owner can list and revoke
    any session (a lost phone) or all of them at once.

Passkeys (WebAuthn)
    With ``MAX_WEB_ORIGIN`` set (the exact https origin of the orb), the owner can
    register passkeys from a logged-in session. Once at least one passkey exists,
    or ``MAX_WEB_PASSKEY_REQUIRED=yes``, *allowing* an effectful action needs a
    fresh passkey assertion with user verification. The challenge is single-use,
    expires after two minutes and is bound to the session, the job and the
    approval id, so it can't approve anything else. Saying "yes" by voice or text
    never counts. Denying never needs a passkey.

Verification uses the vetted ``webauthn`` (py_webauthn) library. Passkey public
keys and sign counts live in ``web-passkeys.json`` (no secrets); session hashes
in ``web-sessions.json`` (never synced).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SESSIONS_FILE = "web-sessions.json"
PASSKEYS_FILE = "web-passkeys.json"
MAX_SESSIONS = 20
MAX_PASSKEYS = 10
CHALLENGE_SECONDS = 120
_LAST_SEEN_STEP = 300


class DeviceAuthError(Exception):
    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


def _read(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _write(path: Path, items: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(items, indent=1), encoding="utf-8")
    tmp.replace(path)


def _label(user_agent: str) -> str:
    ua = user_agent.lower()
    device = next(
        (name for key, name in (("iphone", "iPhone"), ("ipad", "iPad"), ("android", "Android"),
                                ("windows", "Windows"), ("mac os", "Mac"), ("linux", "Linux"))
         if key in ua),
        "Browser",
    )  # fmt: skip
    browser = next(
        (name for key, name in (("edg/", "Edge"), ("chrome/", "Chrome"), ("firefox/", "Firefox"),
                                ("safari/", "Safari")) if key in ua),
        "",
    )  # fmt: skip
    return f"{device} {browser}".strip()


class SessionRegistry:
    """Server-side sessions; the cookie alone is never enough."""

    def __init__(self, data_dir: Path, secret: bytes, lifetime: int) -> None:
        self._path = Path(data_dir) / SESSIONS_FILE
        self._secret = secret
        self._lifetime = lifetime
        self._lock = threading.Lock()

    def _sign(self, session_id: str, expires: str) -> str:
        return hmac.new(self._secret, f"{session_id}|{expires}".encode(), "sha256").hexdigest()

    def create(self, user_agent: str = "", now: float | None = None) -> str:
        now = time.time() if now is None else now
        session_id = secrets.token_urlsafe(24)
        expires = str(int(now) + self._lifetime)
        with self._lock:
            items = [i for i in _read(self._path) if i.get("expires", 0) > now]
            items.append(
                {
                    "hash": _hash(session_id),
                    "id": _hash(session_id)[:12],
                    "label": _label(user_agent),
                    "created": int(now),
                    "last_seen": int(now),
                    "expires": int(expires),
                }
            )
            _write(self._path, items[-MAX_SESSIONS:])  # oldest sessions drop off
        return f"{session_id}.{expires}.{self._sign(session_id, expires)}"

    def check(self, token: str, now: float | None = None) -> str | None:
        """The session id behind a valid, unrevoked, unexpired cookie, else None."""
        now = time.time() if now is None else now
        session_id, _, rest = token.partition(".")
        expires, _, sig = rest.partition(".")
        if not session_id or not expires.isdigit() or int(expires) < now:
            return None
        if not hmac.compare_digest(sig, self._sign(session_id, expires)):
            return None
        digest = _hash(session_id)
        with self._lock:
            items = _read(self._path)
            for item in items:
                if item.get("hash") == digest:
                    if now - item.get("last_seen", 0) > _LAST_SEEN_STEP:
                        item["last_seen"] = int(now)
                        _write(self._path, items)
                    return session_id
        return None

    def list(self, current: str | None = None) -> list[dict[str, Any]]:
        mine = _hash(current) if current else None
        with self._lock:
            return [
                {
                    "id": i["id"],
                    "label": i.get("label", "Browser"),
                    "created": i.get("created"),
                    "last_seen": i.get("last_seen"),
                    "current": i.get("hash") == mine,
                }
                for i in _read(self._path)
                if i.get("expires", 0) > time.time()
            ]

    def revoke(self, short_id: str) -> bool:
        with self._lock:
            items = _read(self._path)
            kept = [i for i in items if i.get("id") != short_id]
            if len(kept) == len(items):
                return False
            _write(self._path, kept)
            return True

    def revoke_session(self, session_id: str) -> None:
        digest = _hash(session_id)
        with self._lock:
            _write(self._path, [i for i in _read(self._path) if i.get("hash") != digest])

    def revoke_all(self) -> int:
        with self._lock:
            count = len(_read(self._path))
            _write(self._path, [])
            return count


@dataclass(frozen=True)
class _Pending:
    challenge: bytes
    session_hash: str
    purpose: str  # "register" or "stepup:<job id>:<approval id>"
    expires: float


class Passkeys:
    """WebAuthn registration and approval step-up, verified by py_webauthn."""

    def __init__(self, data_dir: Path, env: Mapping[str, str]) -> None:
        self._path = Path(data_dir) / PASSKEYS_FILE
        origin = env.get("MAX_WEB_ORIGIN", "").strip().rstrip("/")
        parts = urlsplit(origin)
        local = parts.hostname in {"localhost", "127.0.0.1"}
        ok = (
            (parts.scheme == "https" or (parts.scheme == "http" and local))
            and parts.hostname
            and not parts.path
            and not parts.username
        )
        self.origin = origin if ok else ""
        self.rp_id = (parts.hostname or "") if ok else ""
        self._force = env.get("MAX_WEB_PASSKEY_REQUIRED", "").strip().lower() in {
            "yes",
            "1",
            "true",
        }
        self._pending: dict[str, _Pending] = {}
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.origin)

    def credentials(self) -> list[dict[str, Any]]:
        return _read(self._path)

    def required(self) -> bool:
        return self._force or bool(self.credentials())

    def _issue(self, session_id: str, purpose: str) -> bytes:
        if not self.configured:
            raise DeviceAuthError("passkeys_not_configured", 404)
        challenge = secrets.token_bytes(32)
        now = time.time()
        with self._lock:
            self._pending = {k: p for k, p in self._pending.items() if p.expires > now}
            self._pending[_b64(challenge)] = _Pending(
                challenge, _hash(session_id), purpose, now + CHALLENGE_SECONDS
            )
        return challenge

    def _take(self, credential: Mapping[str, Any], session_id: str, purpose: str) -> bytes:
        """Find and consume the challenge the browser signed; single use."""
        try:
            client_data = json.loads(_unb64(str(credential["response"]["clientDataJSON"])))
            key = str(client_data["challenge"])
        except (KeyError, TypeError, ValueError):
            raise DeviceAuthError("invalid_passkey_response") from None
        with self._lock:
            pending = self._pending.pop(key, None)
        if (
            pending is None
            or pending.expires < time.time()
            or pending.session_hash != _hash(session_id)
            or pending.purpose != purpose
        ):
            raise DeviceAuthError("passkey_challenge_invalid", 403)
        return pending.challenge

    def registration_options(self, session_id: str) -> str:
        from webauthn import generate_registration_options, options_to_json
        from webauthn.helpers.structs import (
            AuthenticatorSelectionCriteria,
            PublicKeyCredentialDescriptor,
            ResidentKeyRequirement,
            UserVerificationRequirement,
        )

        if len(self.credentials()) >= MAX_PASSKEYS:
            raise DeviceAuthError("too_many_passkeys", 409)
        options = generate_registration_options(
            rp_id=self.rp_id,
            rp_name="MAX",
            user_name="owner",
            user_id=b"max-owner",
            challenge=self._issue(session_id, "register"),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=_unb64(c["id"])) for c in self.credentials()
            ],
        )
        return options_to_json(options)

    def register(self, session_id: str, credential: Mapping[str, Any], user_agent: str) -> str:
        from webauthn import verify_registration_response

        challenge = self._take(credential, session_id, "register")
        try:
            verified = verify_registration_response(
                credential=dict(credential),
                expected_challenge=challenge,
                expected_rp_id=self.rp_id,
                expected_origin=self.origin,
                require_user_verification=True,
            )
        except Exception:
            raise DeviceAuthError("passkey_rejected", 403) from None
        credential_id = _b64(verified.credential_id)
        with self._lock:
            items = [c for c in _read(self._path) if c.get("id") != credential_id]
            items.append(
                {
                    "id": credential_id,
                    "public_key": _b64(verified.credential_public_key),
                    "sign_count": verified.sign_count,
                    "label": _label(user_agent),
                    "created": int(time.time()),
                }
            )
            _write(self._path, items)
        return credential_id

    def remove(self, credential_id: str) -> bool:
        with self._lock:
            items = _read(self._path)
            kept = [c for c in items if c.get("id") != credential_id]
            if len(kept) == len(items):
                return False
            _write(self._path, kept)
            return True

    def stepup_options(self, session_id: str, job_id: str, approval_id: str) -> str:
        from webauthn import generate_authentication_options, options_to_json
        from webauthn.helpers.structs import (
            PublicKeyCredentialDescriptor,
            UserVerificationRequirement,
        )

        creds = self.credentials()
        if not creds:
            raise DeviceAuthError("no_passkey_registered", 409)
        options = generate_authentication_options(
            rp_id=self.rp_id,
            challenge=self._issue(session_id, f"stepup:{job_id}:{approval_id}"),
            allow_credentials=[PublicKeyCredentialDescriptor(id=_unb64(c["id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return options_to_json(options)

    def verify_stepup(
        self, session_id: str, job_id: str, approval_id: str, credential: Mapping[str, Any]
    ) -> None:
        from webauthn import verify_authentication_response

        challenge = self._take(credential, session_id, f"stepup:{job_id}:{approval_id}")
        credential_id = str(credential.get("id", ""))
        with self._lock:
            items = _read(self._path)
            stored = next((c for c in items if c.get("id") == credential_id), None)
            if stored is None:
                raise DeviceAuthError("unknown_passkey", 403)
            try:
                verified = verify_authentication_response(
                    credential=dict(credential),
                    expected_challenge=challenge,
                    expected_rp_id=self.rp_id,
                    expected_origin=self.origin,
                    credential_public_key=_unb64(stored["public_key"]),
                    credential_current_sign_count=int(stored.get("sign_count", 0)),
                    require_user_verification=True,
                )
            except Exception:
                raise DeviceAuthError("passkey_rejected", 403) from None
            stored["sign_count"] = verified.new_sign_count
            stored["last_used"] = int(time.time())
            _write(self._path, items)


__all__ = ["DeviceAuthError", "Passkeys", "SessionRegistry"]
