"""Inert developer workspace profile (issue #37, phase B, first slice).

The owner writes ``workspace.json`` in MAX's data folder, for example::

    {"name": "MAX dev",
     "editor":   {"app": "code", "folder": "~/code/Max"},
     "terminal": {"folder": "~/code/Max"},
     "logs":     ["~/code/Max/logs/core.log"],
     "postgres": {"host": "127.0.0.1", "port": 5432, "database": "max"}}

MAX can only **preview** it with the read-only ``workspace.preview`` tool:
which editor and folders it *would* open, which log files and whether they
exist, and which local Postgres it *would* check. Nothing is launched, no
shell string is built, and nothing comes from model text: the profile is the
owner's file, validated against a fixed shape.

Rules: only known keys; editor ``app`` from a short allowlist; every path
must resolve inside the owner's home folder; Postgres host must be loopback;
at most 5 log files. Anything else is rejected with a reason.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from max_core.tools import Tool, ToolRisk

FILE = "workspace.json"
EDITORS = frozenset({"code", "codium", "nvim", "vim", "emacs", "zed", "pycharm", "idea"})
_TOP_KEYS = {"name", "editor", "terminal", "logs", "postgres"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_LOGS = 5


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    name: str
    editor_app: str | None
    editor_folder: Path | None
    terminal_folder: Path | None
    logs: tuple[Path, ...]
    postgres: tuple[str, int, str] | None


def _path(raw: object, home: Path) -> Path:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 400:
        raise ProfileError("invalid_path")
    path = Path(raw.strip()).expanduser()
    if not path.is_absolute():
        path = home / path
    resolved = path.resolve()
    if resolved != home and home not in resolved.parents:
        raise ProfileError("path_outside_home")
    return resolved


def parse(data: object, home: Path) -> Profile:
    home = home.resolve()
    if not isinstance(data, dict) or not set(data) <= _TOP_KEYS:
        raise ProfileError("unknown_keys")
    name = data.get("name", "workspace")
    if not isinstance(name, str) or not 1 <= len(name) <= 60:
        raise ProfileError("invalid_name")
    editor_app = editor_folder = terminal_folder = None
    if "editor" in data:
        editor = data["editor"]
        if not isinstance(editor, dict) or not set(editor) <= {"app", "folder"}:
            raise ProfileError("invalid_editor")
        editor_app = editor.get("app")
        if editor_app not in EDITORS:
            raise ProfileError("editor_not_allowed")
        editor_folder = _path(editor.get("folder"), home)
    if "terminal" in data:
        terminal = data["terminal"]
        if not isinstance(terminal, dict) or set(terminal) != {"folder"}:
            raise ProfileError("invalid_terminal")
        terminal_folder = _path(terminal["folder"], home)
    logs_raw = data.get("logs", [])
    if not isinstance(logs_raw, list) or len(logs_raw) > MAX_LOGS:
        raise ProfileError("invalid_logs")
    logs = tuple(_path(item, home) for item in logs_raw)
    postgres = None
    if "postgres" in data:
        pg = data["postgres"]
        if not isinstance(pg, dict) or not set(pg) <= {"host", "port", "database"}:
            raise ProfileError("invalid_postgres")
        host, port, db = pg.get("host", "127.0.0.1"), pg.get("port", 5432), pg.get("database", "")
        if host not in _LOOPBACK:
            raise ProfileError("postgres_not_local")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ProfileError("invalid_postgres")
        if not isinstance(db, str) or not db.replace("_", "").isalnum() or len(db) > 63:
            raise ProfileError("invalid_postgres")
        postgres = (str(host), port, db)
    return Profile(name, editor_app, editor_folder, terminal_folder, logs, postgres)


def load(data_dir: Path, home: Path | None = None) -> Profile | None:
    path = Path(data_dir) / FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8")[:20_000])
    except (OSError, ValueError):
        raise ProfileError("unreadable_profile") from None
    return parse(data, home or Path.home())


def preview(profile: Profile) -> str:
    def where(p: Path) -> str:
        return f"{p} ({'exists' if p.exists() else 'missing'})"

    lines = [f"Workspace '{profile.name}' (preview only; nothing has been opened or run):"]
    if profile.editor_app and profile.editor_folder:
        lines.append(f"- Would open {profile.editor_app} in {where(profile.editor_folder)}")
    if profile.terminal_folder:
        lines.append(f"- Would open a terminal in {where(profile.terminal_folder)}")
    for log in profile.logs:
        lines.append(f"- Would show log {where(log)}")
    if profile.postgres:
        host, port, db = profile.postgres
        lines.append(f"- Would check local Postgres {host}:{port}/{db or '(default)'}")
    if len(lines) == 1:
        lines.append("- (empty profile)")
    lines.append("Launching needs a later, separately approved feature.")
    return "\n".join(lines)


def workspace_tools(data_dir: Path) -> list[Tool]:
    def handler(_args: Mapping[str, Any]) -> str:
        try:
            profile = load(data_dir)
        except ProfileError as error:
            return f"workspace.json is not valid: {error}"
        if profile is None:
            return f"No workspace profile. The owner can create {FILE} in MAX's data folder."
        return preview(profile)

    return [
        Tool(
            name="workspace.preview",
            description=(
                "Preview the owner's developer workspace profile (what would be opened). "
                "Read-only; nothing is launched."
            ),
            risk=ToolRisk.READ_ONLY,
            params=(),
            handler=handler,
        )
    ]


__all__ = ["Profile", "ProfileError", "load", "parse", "preview", "workspace_tools"]
