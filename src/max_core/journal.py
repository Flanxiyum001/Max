"""A readable journal of conversations, kept in the Max-memory repo.

One Markdown file per device per month (``journal-pc-2026-12.md``), so the web
orb and the Windows app never overwrite each other's entries. Secrets are
redacted before anything is written, and very long replies are shortened.
"""

from __future__ import annotations

import datetime as _dt
import re
import threading
from collections.abc import Mapping
from pathlib import Path

MAX_FILE_BYTES = 850_000  # stay under the repo sync's per-file limit
MAX_ENTRY_CHARS = 800

_SECRET = re.compile(
    r"(?i)(password|passcode|pin|otp|api[ _-]?key|secret|token|bearer)\s*(is|:|=)?\s*\S+"
    r"|sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[bap]-[A-Za-z0-9-]+"
    r"|\b\d[\d -]{10,}\d\b"
)
_lock = threading.Lock()


def redact(text: str) -> str:
    return _SECRET.sub("[redacted]", text)


def device_name(env: Mapping[str, str]) -> str:
    raw = env.get("MAX_DEVICE_NAME", "").strip()
    if not raw:
        raw = "web" if env.get("RENDER") or env.get("RENDER_EXTERNAL_URL") else "pc"
    return re.sub(r"[^a-z0-9-]", "", raw.lower())[:20] or "pc"


def journal_path(data_dir: Path, device: str, now: _dt.datetime) -> Path:
    return data_dir / f"journal-{device}-{now:%Y-%m}.md"


def _clip(text: str) -> str:
    text = redact(" ".join(text.split()))
    return text if len(text) <= MAX_ENTRY_CHARS else text[: MAX_ENTRY_CHARS - 1] + "…"


def record(
    data_dir: Path,
    device: str,
    owner: str,
    reply: str,
    tools: list[str] | None = None,
    now: _dt.datetime | None = None,
) -> bool:
    """Append one exchange. Returns False when skipped (file full, disk error)."""
    now = now or _dt.datetime.now().astimezone()
    path = journal_path(data_dir, device, now)
    lines = [f"### {now:%a %d %b, %H:%M}", f"**Owner:** {_clip(owner)}"]
    if tools:
        lines.append("*Used: " + ", ".join(sorted(set(tools)))[:300] + "*")
    lines += [f"**MAX:** {_clip(reply)}", "", ""]
    entry = "\n".join(lines)
    with _lock:
        try:
            if path.exists() and path.stat().st_size + len(entry) > MAX_FILE_BYTES:
                return False
            new = not path.exists()
            data_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as file:
                if new:
                    file.write(f"# MAX journal: {device}, {now:%B %Y}\n\n")
                file.write(entry)
        except OSError:
            return False
    return True


__all__ = ["device_name", "journal_path", "record", "redact"]
