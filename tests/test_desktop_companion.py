"""Windows app: local connection service shared with the Qt chat session."""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from max_core.web.mcp_hub import public_base_url


def test_loopback_base_url_only_on_127_0_0_1() -> None:
    assert public_base_url({"MAX_MCP_PUBLIC_URL": "http://127.0.0.1:8765"}) == (
        "http://127.0.0.1:8765"
    )
    assert public_base_url({"MAX_MCP_PUBLIC_URL": "http://example.com"}) is None
    assert public_base_url({"MAX_MCP_PUBLIC_URL": "http://localhost.evil.test:80"}) is None


def test_companion_serves_connections_and_login_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from max_core.native_desktop.companion import DesktopCompanion

    monkeypatch.chdir(tmp_path)
    companion = DesktopCompanion({"MAX_DATA_DIR": str(tmp_path), "MAX_DESKTOP_PORT": "18765"})
    assert companion.hub.configured  # can run OAuth with a loopback callback
    assert companion.hub.github.can_self_register
    assert companion.start()
    try:
        with httpx.Client(base_url=companion.origin, follow_redirects=False) as client:
            for _ in range(50):
                try:
                    if client.get("/healthz").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            assert client.get("/api/state").json().get("authed") is False
            bad = client.get("/api/login/link?token=" + "x" * 43)
            assert bad.status_code == 303 and "max_session" not in str(bad.headers)
            ok = client.get(companion.connect_url().removeprefix(companion.origin))
            assert ok.status_code == 303 and ok.headers["location"] == "/?apps=open"
            assert client.get("/api/state").json()["authed"] is True
    finally:
        companion.stop()
    # The vault key persists per PC so connections survive restarts.
    assert (tmp_path / "web-secret.txt").read_text().strip() == companion.env["MAX_WEB_SECRET"]


def test_login_link_disabled_without_token() -> None:
    from fastapi.testclient import TestClient

    from max_core.web.app import create_app

    client = TestClient(
        create_app(
            {"MAX_WEB_PASSCODE": "correct horse battery", "MAX_WEB_INSECURE_COOKIE": "yes"},
            session_factory=lambda: None,
        ),
        follow_redirects=False,
    )
    assert client.get("/api/login/link?token=").headers["location"] == "/"
    assert client.get("/api/state").json()["authed"] is False
