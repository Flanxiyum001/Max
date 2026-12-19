from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from max_core.assistant_session import AssistantSession, SessionOptions
from max_core.gateway import InferenceDestination
from max_core.live_assist import LiveAssist
from max_core.screen_vision import encode_png
from max_core.tools import ToolError, ToolImage, ToolRisk


class Desktop:
    def __init__(self) -> None:
        self.rgb = b"\0\0\0" * 6
        self.window = "window one"
        self.now = 0.0
        self.actions: list[dict[str, Any]] = []

    def capture(self) -> tuple[bytes, int, int, int, int]:
        return encode_png(3, 2, self.rgb), 3, 2, 6, 4

    def action(self, args: Mapping[str, Any]) -> str:
        self.actions.append(dict(args))
        return "input sent"

    def assist(self) -> LiveAssist:
        return LiveAssist(
            capture=self.capture,
            foreground=lambda: self.window,
            click_action=self.action,
            type_action=self.action,
            clock=lambda: self.now,
        )


def observe(assist: LiveAssist) -> str:
    result = assist.observe({})
    assert isinstance(result, ToolImage)
    assert len(result.images) == 1
    return str(json.JSONDecoder().raw_decode(str(result).split(": ", 1)[1])[0]["frame"])


def test_click_maps_image_coordinates_and_consumes_token() -> None:
    desktop = Desktop()
    assist = desktop.assist()
    token = observe(assist)
    args = {"frame": token, "x": 2, "y": 1}
    assert "unverified" in assist.click(args)
    assert desktop.actions == [{"x": 4, "y": 2, "button": "left", "clicks": 1}]
    with pytest.raises(ToolError, match="live_frame_expired"):
        assist.click(args)
    assert len(desktop.actions) == 1


@pytest.mark.parametrize("change", ["window", "pixels", "expiry", "wrong_token", "bounds"])
def test_stale_or_invalid_click_fails_closed(change: str) -> None:
    desktop = Desktop()
    assist = desktop.assist()
    token = observe(assist)
    if change == "window":
        desktop.window = "window two"
    elif change == "pixels":
        desktop.rgb = b"\xff\x00\x00" * 6
    elif change == "expiry":
        desktop.now = 60.0
    elif change == "wrong_token":
        token = "wrong"
    with pytest.raises(ToolError):
        assist.click({"frame": token, "x": 3 if change == "bounds" else 1, "y": 1})
    assert not desktop.actions


def test_type_requires_fresh_frame_and_single_printable_line() -> None:
    desktop = Desktop()
    assist = desktop.assist()
    token = observe(assist)
    with pytest.raises(ToolError, match="live_text_invalid"):
        assist.enter_text({"frame": token, "text": "hello\nworld"})
    assert not desktop.actions
    assert "unverified" in assist.enter_text({"frame": observe(assist), "text": "Hello"})
    assert desktop.actions == [{"text": "Hello"}]


def test_capture_focus_change_is_rejected() -> None:
    desktop = Desktop()

    def capture() -> tuple[bytes, int, int, int, int]:
        desktop.window = "other window"
        return desktop.capture()

    assist = LiveAssist(capture=capture, foreground=lambda: desktop.window)
    with pytest.raises(ToolError, match="live_window_changed"):
        assist.observe({})


def test_all_live_tools_are_explicit_approval_only() -> None:
    tools = tuple(Desktop().assist().registry())
    assert {tool.name for tool in tools} == {"live.observe", "live.click", "live.type_text"}
    assert all(tool.risk == ToolRisk.EFFECTFUL for tool in tools)


def test_new_observation_invalidates_older_token() -> None:
    desktop = Desktop()
    assist = desktop.assist()
    old = observe(assist)
    assert observe(assist) != old
    with pytest.raises(ToolError, match="live_frame_expired"):
        assist.click({"frame": old, "x": 0, "y": 0})
    assert not desktop.actions


@pytest.mark.parametrize(
    ("host_tools", "destination", "vision"),
    [
        (False, InferenceDestination.VERIFIED_LOCAL, True),
        (True, InferenceDestination.CLOUD, True),
        (True, InferenceDestination.UNKNOWN, True),
        (True, InferenceDestination.VERIFIED_LOCAL, False),
    ],
)
def test_live_unavailable_without_local_host_vision(
    host_tools: bool, destination: InferenceDestination, vision: bool
) -> None:
    session = AssistantSession.__new__(AssistantSession)
    session.options = SessionOptions(Path("."), None, False, False, False, host_tools=host_tools)
    session.settings = SimpleNamespace(  # type: ignore[assignment]
        spec=SimpleNamespace(
            inference_destination=destination,
            capabilities={"text", "vision"} if vision else {"text"},
        )
    )
    result = session.ask("/live open Settings", approve=lambda *_: True)
    assert result.error_code == "live_unavailable"
    assert result.steps == []
