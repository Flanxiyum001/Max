"""The owner's profile: a short, structured "who is my boss" sheet.

Stored as ``profile.json`` (synced to the Max-memory repo) and given to the
model every turn as data. The owner changes it by asking MAX; every change is
an approved tool call. Secrets are refused.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from max_core.journal import redact
from max_core.tools import Tool, ToolError, ToolParam, ToolRisk

LISTS = ("preferences", "people", "routines", "goals", "projects")
TEXTS = ("name", "about", "location", "work")
SECTIONS = TEXTS + LISTS
MAX_ITEMS = 40
MAX_VALUE = 200


class OwnerProfile:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "profile.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        out: dict[str, Any] = {}
        for key in TEXTS:
            if isinstance(data.get(key), str) and data[key].strip():
                out[key] = data[key].strip()[:MAX_VALUE]
        for key in LISTS:
            items = data.get(key)
            if isinstance(items, list):
                out[key] = [str(i)[:MAX_VALUE] for i in items if str(i).strip()][:MAX_ITEMS]
        return out

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def update(self, section: str, action: str, value: str) -> str:
        section, action = section.strip().lower(), action.strip().lower()
        value = " ".join(value.split())
        if section not in SECTIONS:
            raise ToolError("unknown_section")
        if action not in {"set", "add", "remove"}:
            raise ToolError("unknown_action")
        if value and redact(value) != value:
            raise ToolError("looks_secret")
        if len(value) > MAX_VALUE:
            raise ToolError("too_long")
        with self._lock:
            data = self.load()
            if section in TEXTS:
                if action == "remove" or not value:
                    data.pop(section, None)
                else:
                    data[section] = value
            else:
                items: list[str] = data.get(section, [])
                lowered = [i.lower() for i in items]
                if action == "remove":
                    items = [i for i in items if i.lower() != value.lower()]
                elif not value:
                    raise ToolError("empty_value")
                elif value.lower() not in lowered:
                    if len(items) >= MAX_ITEMS:
                        raise ToolError("section_full")
                    items = [value] if action == "set" else [*items, value]
                data[section] = items
            self._save(data)
        return f"profile {section} updated"

    def text(self) -> str:
        data = self.load()
        if not data:
            return ""
        lines = [f"{k}: {data[k]}" for k in TEXTS if k in data]
        lines += [f"{k}: " + "; ".join(data[k]) for k in LISTS if data.get(k)]
        return "\n".join(lines)


def profile_tools(profile: OwnerProfile) -> list[Tool]:
    return [
        Tool(
            "profile.view",
            "Show the owner's profile (name, about, location, work, preferences, people, "
            "routines, goals, projects).",
            ToolRisk.READ_ONLY,
            (),
            lambda _: profile.text() or "the profile is empty",
        ),
        Tool(
            "profile.update",
            "Change the owner's profile when they tell you something about themselves "
            "that belongs there. section: " + ", ".join(SECTIONS) + "; action: set, add "
            "or remove (lists take add/remove, single values take set).",
            ToolRisk.EFFECTFUL,
            (
                ToolParam("section", str, "profile section", max_length=20),
                ToolParam("action", str, "set, add or remove", max_length=10),
                ToolParam("value", str, "the value", max_length=MAX_VALUE),
            ),
            lambda a: profile.update(a["section"], a["action"], a["value"]),
        ),
    ]


__all__ = ["OwnerProfile", "profile_tools"]
