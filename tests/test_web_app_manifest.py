"""The web orb is installable as a Windows/desktop app window."""

from __future__ import annotations

from fastapi.testclient import TestClient

from max_core.web.app import create_app

ENV = {"MAX_WEB_PASSCODE": "correct horse battery", "MAX_WEB_INSECURE_COOKIE": "yes"}


def test_manifest_and_icon_are_served_and_linked() -> None:
    client = TestClient(create_app(ENV, session_factory=lambda: None))
    manifest = client.get("/static/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    data = manifest.json()
    assert data["display"] == "standalone" and data["start_url"] == "/"
    icon = client.get("/static/icon.svg")
    assert icon.status_code == 200 and icon.headers["content-type"].startswith("image/svg+xml")
    page = client.get("/").text
    assert 'rel="manifest" href="/static/manifest.webmanifest"' in page
    assert client.get("/static/app.py").status_code == 404
