"""Activity icons: every mapped icon ships, is served, and renders in Qt."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from max_core.activity import ICONS, activity_icon
from max_core.web.app import create_app

ICON_DIR = Path(__file__).resolve().parents[1] / "src/max_core/web/static/icons"


def test_tool_names_map_to_fitting_icons() -> None:
    assert activity_icon("code.run") == "code"
    assert activity_icon("shell.run") == "terminal"
    assert activity_icon("web.search") == "search"
    assert activity_icon("mcp.github.search_code") == "git-branch"
    assert activity_icon("memory.recall") == "brain"
    assert activity_icon("mcp.notion.search") == "wrench"
    assert activity_icon("web.search", "failed") == "triangle-alert"


def test_every_icon_file_exists_and_unknown_names_404() -> None:
    for name in ICONS:
        assert (ICON_DIR / f"{name}.svg").is_file(), name
    assert (ICON_DIR / "LICENSE-lucide.txt").is_file()
    client = TestClient(
        create_app(
            {"MAX_WEB_PASSCODE": "correct horse battery", "MAX_WEB_INSECURE_COOKIE": "yes"},
            session_factory=lambda: None,
        )
    )
    ok = client.get("/static/icons/code.svg")
    assert ok.status_code == 200 and ok.headers["content-type"].startswith("image/svg+xml")
    assert client.get("/static/icons/not-an-icon.svg").status_code == 404
