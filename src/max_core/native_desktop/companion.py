"""Local connection service for the Windows app.

Runs MAX's web connection endpoints privately on 127.0.0.1 so the Qt app gets
the same one-click app connections as the web orb (GitHub and the MCP apps).
The Qt chat session and this service share ONE hub, so anything connected in
the browser is immediately usable by voice in the Qt window. Credentials stay
in the encrypted vault in MAX's data folder on this PC, so they survive restarts.
"""

from __future__ import annotations

import logging
import os
import secrets
import socket
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

log = logging.getLogger("max_core.desktop.companion")

DEFAULT_PORT = 8765


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _web_secret(data_dir: Path) -> str:
    """Stable per-PC secret: it is the vault's encryption key, so it must persist."""
    path = data_dir / "web-secret.txt"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if len(value) >= 32:
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    data_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


class DesktopCompanion:
    """Owns the shared hub and the local server thread."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        from max_core.assistant_session import default_data_dir, merged_environment
        from max_core.web.github_connect import WebGitHubConnector
        from max_core.web.mcp_hub import WebMCPHub
        from max_core.web.mcp_vault import MCPCredentialVault

        base_env = merged_environment(env)
        raw_port = base_env.get("MAX_DESKTOP_PORT", "")
        self.port = int(raw_port) if raw_port.isdigit() else DEFAULT_PORT
        self.origin = f"http://127.0.0.1:{self.port}"
        self._login_token = secrets.token_urlsafe(32)
        self.env: dict[str, str] = dict(base_env)
        self.env.update(
            {
                "MAX_WEB_PASSCODE": secrets.token_urlsafe(24),
                "MAX_WEB_SECRET": _web_secret(default_data_dir(base_env)),
                "MAX_WEB_INSECURE_COOKIE": "yes",
                "MAX_WEB_LOGIN_TOKEN": self._login_token,
                "MAX_MCP_PUBLIC_URL": self.origin,
            }
        )
        self.env.pop("RENDER_EXTERNAL_URL", None)
        vault = MCPCredentialVault(self.env)
        github = WebGitHubConnector(self.env, vault=vault)
        self.hub = WebMCPHub(self.env, github_connector=github, vault=vault)
        self._server: Any = None
        self.session_provider: Any = lambda: None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        """Start serving; returns False (and the app carries on) if the port is taken."""
        if self._thread is not None:
            return True
        if not _port_free(self.port):
            log.warning("desktop companion: port %s busy; app connections unavailable", self.port)
            return False
        import uvicorn

        from max_core.web.app import create_app

        app = create_app(
            self.env, session_factory=lambda: self.session_provider(), mcp_hub=self.hub
        )
        config = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", access_log=False
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        return True

    def connect_url(self) -> str:
        """Link that logs this PC's browser in and opens the Apps panel."""
        return f"{self.origin}/api/login/link?token={self._login_token}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
