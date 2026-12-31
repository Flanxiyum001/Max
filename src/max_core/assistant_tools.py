"""MAX personal-assistant toolkit: memory, reminders, web, weather, PC and apps.

Every tool goes through ``ToolRegistry``/``ToolLoop``: the model only proposes,
trusted code validates arguments, and ``EFFECTFUL`` tools need the owner's
approval for each exact call. Personal-data tools are local-only unless the
owner explicitly opts in for cloud models (see ``assistant_registry``).
"""

from __future__ import annotations

import calendar
import datetime as _dt
import html
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlsplit

import httpx

from max_core.tools import (
    MAX_RESULT_CHARS,
    Tool,
    ToolError,
    ToolParam,
    ToolRegistry,
    ToolRisk,
    builtin_registry,
)

HttpFactory = Callable[[], httpx.Client]
_USER_AGENT = "MAX-personal-assistant/0.1"


# ---------------------------------------------------------------------------
# Local store (JSON files in the owner's private MAX data directory)


class AssistantStore:
    """Small JSON-file store. Single process; writes are atomic replace."""

    def __init__(self, data_dir: Path) -> None:
        self.dir = Path(data_dir).expanduser()
        self._lock = threading.Lock()

    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def _load(self, name: str) -> list[dict[str, Any]]:
        path = self._path(name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            raise ToolError("store_unreadable") from None
        if not isinstance(data, list):
            raise ToolError("store_unreadable")
        return [item for item in data if isinstance(item, dict)]

    def _save(self, name: str, items: list[dict[str, Any]]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._path(name))

    # memory ---------------------------------------------------------------
    def remember(self, fact: str, source: str = "owner") -> str:
        fact = " ".join(fact.split())
        if not fact:
            raise ToolError("empty_fact")
        with self._lock:
            items = self._load("memory")
            if any(item.get("fact", "").lower() == fact.lower() for item in items):
                return "already remembered"
            if len(items) >= 2_000:
                raise ToolError("memory_full")
            item_id = uuid.uuid4().hex[:8]
            item = {"id": item_id, "fact": fact, "created": _now().isoformat()}
            if source != "owner":
                item["source"] = source
            items.append(item)
            self._save("memory", items)
        return f"remembered (id {item_id})"

    def replace(self, item_id: str, fact: str) -> str:
        """Update a fact in place (e.g. the owner moved city)."""
        fact = " ".join(fact.split())
        if not fact:
            raise ToolError("empty_fact")
        with self._lock:
            items = self._load("memory")
            for item in items:
                if item.get("id") == item_id:
                    item["fact"] = fact
                    item["updated"] = _now().isoformat()
                    self._save("memory", items)
                    return "updated"
        raise ToolError("not_found")

    def recall(self, query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self._lock:
            items = self._load("memory")
        normalized = " ".join(query.split())
        if not normalized:
            return items[-limit:]
        by_id = {str(item["id"]): item for item in items if isinstance(item.get("id"), str)}
        from max_core.memory_recall import MemoryRecallError, MemoryRecallIndex

        notes_dir = self.dir / "notes"
        memory_md = self.dir / "MEMORY.md"
        memory_json = self._path("memory")
        results: list[dict[str, Any]] = []
        try:
            index = MemoryRecallIndex(self.dir / "max-memory-index.sqlite3")
            index.sync(
                notes_dir if notes_dir.is_dir() else None,
                (),
                memory_md if memory_md.is_file() else None,
                memory_json if memory_json.is_file() else None,
            )
            hits = index.search(normalized[:300], limit=min(max(1, limit), 8))
            query_tokens = [w for w in re.findall(r"[a-z0-9]+", normalized.lower()) if len(w) >= 2]
            for hit in hits:
                if hit.source == "fact":
                    if hit.ref in by_id:
                        candidate = by_id[hit.ref]
                        if not query_tokens or any(
                            t in candidate.get("fact", "").lower() for t in query_tokens
                        ):
                            results.append(candidate)
                elif hit.source == "memory":
                    text = hit.snippet or hit.title
                    if not query_tokens or any(t in text.lower() for t in query_tokens):
                        results.append(
                            {
                                "id": hit.ref,
                                "fact": text,
                                "source": "MEMORY.md",
                            }
                        )
                elif hit.source == "note":
                    text = f"[{hit.title}] {hit.snippet}" if hit.snippet else hit.title
                    if not query_tokens or any(t in text.lower() for t in query_tokens):
                        results.append(
                            {
                                "id": f"note:{hit.ref}",
                                "fact": text,
                                "source": "note",
                            }
                        )
        except (MemoryRecallError, OSError):
            results = []
        if results:
            return results[:limit]
        words = [w for w in re.findall(r"\w+", normalized.lower()) if len(w) > 2]
        if words:
            scored = [
                (sum(w in item.get("fact", "").lower() for w in words), item) for item in items
            ]
            return [item for score, item in sorted(scored, key=lambda s: -s[0]) if score][:limit]
        return []

    def forget(self, item_id: str) -> str:
        with self._lock:
            items = self._load("memory")
            kept = [item for item in items if item.get("id") != item_id]
            if len(kept) == len(items):
                raise ToolError("not_found")
            self._save("memory", kept)
        return "forgotten"

    # Hosted notes: fixed application storage, not arbitrary host paths.
    def write_note(self, name: str, content: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,60}", name):
            raise ToolError("invalid_note_name")
        if len(content) > 4_000:
            raise ToolError("argument_too_long")
        with self._lock:
            items = self._load("notes")
            if any(item.get("name", "").casefold() == name.casefold() for item in items):
                raise ToolError("note_exists")
            if len(items) >= 50:
                raise ToolError("notes_full")
            items.append({"name": name, "content": content})
            self._save("notes", items)
        return f"saved note {name}"

    def list_notes(self) -> str:
        with self._lock:
            items = self._load("notes")
        return "\n".join(str(item["name"]) for item in items) or "no notes"

    def read_note(self, name: str) -> str:
        with self._lock:
            items = self._load("notes")
        for item in items:
            if item.get("name", "").casefold() == name.casefold():
                return str(item["content"])[:MAX_RESULT_CHARS]
        raise ToolError("not_found")

    # reminders ------------------------------------------------------------
    def add_reminder(
        self, text: str, due: _dt.datetime | None, repeat: str | None = None
    ) -> dict[str, Any]:
        text = " ".join(text.split())
        if not text:
            raise ToolError("empty_reminder")
        repeat = (repeat or "").strip().lower() or None
        if repeat is not None:
            if repeat not in REPEATS:
                raise ToolError("invalid_repeat")
            if due is None:
                raise ToolError("repeat_needs_due")
        item = {
            "id": uuid.uuid4().hex[:8],
            "text": text,
            "due": due.isoformat() if due else None,
            "done": False,
            "notified": False,
            "created": _now().isoformat(),
        }
        if repeat:
            item["repeat"] = repeat
        with self._lock:
            items = self._load("reminders")
            if len([i for i in items if not i.get("done")]) >= 500:
                raise ToolError("too_many_reminders")
            items.append(item)
            self._save("reminders", items)
        return item

    def reminders(self, include_done: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            items = self._load("reminders")
        if not include_done:
            items = [i for i in items if not i.get("done")]
        return sorted(items, key=lambda i: (i.get("due") is None, i.get("due") or ""))

    def complete(self, item_id: str) -> str:
        with self._lock:
            items = self._load("reminders")
            for item in items:
                if item.get("id") == item_id:
                    item["done"] = True
                    self._save("reminders", items)
                    return "marked done"
        raise ToolError("not_found")

    def snooze(self, item_id: str, minutes: int, now: _dt.datetime | None = None) -> dict[str, Any]:
        """Push a reminder back by ``minutes`` and let it fire again."""
        if not 1 <= minutes <= 7 * 24 * 60:
            raise ToolError("invalid_snooze")
        now = now or _now()
        with self._lock:
            items = self._load("reminders")
            for item in items:
                if item.get("id") == item_id and not item.get("done"):
                    item["due"] = (now + _dt.timedelta(minutes=minutes)).isoformat()
                    item["notified"] = False
                    self._save("reminders", items)
                    return item
        raise ToolError("not_found")

    def pop_due(self, now: _dt.datetime | None = None) -> list[dict[str, Any]]:
        """Reminders now due that have not been announced yet (marks them notified)."""
        now = now or _now()
        due: list[dict[str, Any]] = []
        with self._lock:
            items = self._load("reminders")
            for item in items:
                when = item.get("due")
                if item.get("done") or item.get("notified") or not isinstance(when, str):
                    continue
                try:
                    when_dt = _dt.datetime.fromisoformat(when)
                except ValueError:
                    continue
                if when_dt > now:
                    continue
                repeat = item.get("repeat")
                if repeat in REPEATS:
                    # Announce once, then move to the next occurrence after now.
                    due.append(dict(item))
                    item["due"] = next_occurrence(when_dt, repeat, now).isoformat()
                else:
                    item["notified"] = True
                    due.append(item)
            if due:
                self._save("reminders", items)
        return due


REPEATS = ("daily", "weekdays", "weekly", "monthly")


def next_occurrence(when: _dt.datetime, repeat: str, now: _dt.datetime) -> _dt.datetime:
    """The first occurrence of a repeating reminder strictly after ``now``."""
    nxt = when
    for _ in range(2000):
        if repeat == "daily":
            nxt += _dt.timedelta(days=1)
        elif repeat == "weekdays":
            nxt += _dt.timedelta(days=1)
            while nxt.weekday() >= 5:
                nxt += _dt.timedelta(days=1)
        elif repeat == "weekly":
            nxt += _dt.timedelta(weeks=1)
        else:  # monthly, clamped to the month's last day
            year, month = divmod(nxt.month, 12)
            year, month = nxt.year + year, month + 1
            day = min(when.day, calendar.monthrange(year, month)[1])
            nxt = nxt.replace(year=year, month=month, day=day)
        if nxt > now:
            return nxt
    raise ToolError("invalid_repeat")


def _now() -> _dt.datetime:
    return _dt.datetime.now().astimezone().replace(microsecond=0)


_REL = re.compile(r"^in\s+(\d{1,4})\s*(minute|min|hour|hr|day|week)s?$", re.IGNORECASE)


_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def parse_due(raw: str, now: _dt.datetime | None = None) -> _dt.datetime:
    """Accept 'in 10 minutes', 'tomorrow 9am', 'today 18:30', '5:30pm', 'friday 14:00',
    'next monday', 'tonight' or 'YYYY-MM-DD HH:MM'."""
    now = now or _now()
    text = raw.strip().lower()
    match = _REL.match(text)
    if match:
        amount, unit = int(match.group(1)), match.group(2)[0]
        delta = {
            "m": _dt.timedelta(minutes=amount),
            "h": _dt.timedelta(hours=amount),
            "d": _dt.timedelta(days=amount),
            "w": _dt.timedelta(weeks=amount),
        }[unit]
        return now + delta
    day_match = re.fullmatch(
        r"(?:(today|tomorrow|tonight)|(?:next\s+)?(" + "|".join(_DAYS) + r")[a-z]*)?"
        r"\s*(?:at\s+)?(?:(\d{1,2})(?::(\d{2}))?\s*(am|pm)?)?",
        text,
    )
    word, weekday, hour_s, minute_s, ampm = day_match.groups() if day_match else (None,) * 5
    # A bare number ("5") is ambiguous, so a time alone needs ':MM' or am/pm.
    if day_match and (word or weekday or (hour_s and (minute_s or ampm))):
        hour = int(hour_s) if hour_s is not None else (20 if word == "tonight" else 9)
        minute = int(minute_s or 0)
        if ampm:
            if not 1 <= hour <= 12:
                raise ToolError("invalid_due_time")
            hour = hour % 12 + (12 if ampm == "pm" else 0)
        try:
            at = _dt.time(hour, minute)
        except ValueError:
            raise ToolError("invalid_due_time") from None
        if weekday:
            ahead = (_DAYS.index(weekday) - now.weekday()) % 7
            base = now.date() + _dt.timedelta(days=ahead)
            result = _dt.datetime.combine(base, at, tzinfo=now.tzinfo)
            if result <= now:
                result += _dt.timedelta(weeks=1)
            return result
        base = now.date() + _dt.timedelta(days=1 if word == "tomorrow" else 0)
        result = _dt.datetime.combine(base, at, tzinfo=now.tzinfo)
        if word is None and result <= now:
            result += _dt.timedelta(days=1)  # a bare time that has passed means tomorrow
        return result
    try:
        parsed = _dt.datetime.fromisoformat(raw.strip())
    except ValueError:
        raise ToolError("invalid_due_time") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=now.tzinfo)


# ---------------------------------------------------------------------------
# Web access (public internet only; private/loopback addresses are refused)


def _public_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise ToolError("host_unresolvable") from None
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise ToolError("private_address_refused")


def _check_url(url: str, resolve: bool) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
        raise ToolError("invalid_url")
    if resolve:
        _public_host(parts.hostname)
    return url


_TAGS = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>|<[^>]+>", re.DOTALL | re.IGNORECASE)


def html_to_text(raw: str) -> str:
    text = html.unescape(_TAGS.sub(" ", raw))
    return re.sub(r"\s+", " ", text).strip()


class WebTools:
    def __init__(self, http: HttpFactory, *, resolve_hosts: bool = True) -> None:
        self._http = http
        self._resolve = resolve_hosts

    def _get(self, url: str, params: Mapping[str, str] | None = None) -> httpx.Response:
        with self._http() as client:
            for _ in range(4):
                _check_url(url, self._resolve)
                try:
                    response = client.get(
                        url, params=params, headers={"User-Agent": _USER_AGENT}, timeout=12.0
                    )
                except httpx.HTTPError:
                    raise ToolError("network_error") from None
                if response.is_redirect and "location" in response.headers:
                    url, params = urljoin(url, response.headers["location"]), None
                    continue
                if response.status_code >= 400:
                    raise ToolError(f"http_{response.status_code}")
                if len(response.content) > 2_000_000:
                    raise ToolError("response_too_large")
                return response
        raise ToolError("too_many_redirects")

    def search(self, args: Mapping[str, Any]) -> str:
        response = self._get("https://html.duckduckgo.com/html/", {"q": args["query"]})
        results = []
        for block in re.findall(
            r'<a[^>]+class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>(.*?)'
            r'(?=<a[^>]+class="result__a"|$)',
            response.text,
            re.DOTALL,
        )[:6]:
            href, title, rest = block
            snippet = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', rest, re.DOTALL)
            link = html.unescape(href)
            real = re.search(r"uddg=([^&]+)", link)
            if real:
                from urllib.parse import unquote

                link = unquote(real.group(1))
            results.append(
                f"- {html_to_text(title)}\n  {link}\n  "
                f"{html_to_text(snippet.group(1)) if snippet else ''}"
            )
        return "\n".join(results) or "no results"

    def read(self, args: Mapping[str, Any]) -> str:
        response = self._get(args["url"])
        kind = response.headers.get("content-type", "")
        if "html" not in kind and "text" not in kind and "json" not in kind:
            raise ToolError("not_text_content")
        text = html_to_text(response.text) if "html" in kind else response.text
        return text[:MAX_RESULT_CHARS]

    def weather(self, args: Mapping[str, Any]) -> str:
        geo = self._get(
            "https://geocoding-api.open-meteo.com/v1/search",
            {"name": args["place"], "count": "1"},
        ).json()
        places = geo.get("results") or []
        if not places:
            raise ToolError("place_not_found")
        place = places[0]
        data = self._get(
            "https://api.open-meteo.com/v1/forecast",
            {
                "latitude": str(place["latitude"]),
                "longitude": str(place["longitude"]),
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "precipitation,weather_code,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "forecast_days": "3",
                "timezone": "auto",
            },
        ).json()
        cur = data.get("current", {})
        daily = data.get("daily", {})
        lines = [
            f"{place.get('name')}, {place.get('country', '')}: "
            f"{cur.get('temperature_2m')}°C (feels {cur.get('apparent_temperature')}°C), "
            f"{_WEATHER.get(cur.get('weather_code'), 'conditions unknown')}, "
            f"humidity {cur.get('relative_humidity_2m')}%, wind {cur.get('wind_speed_10m')} km/h"
        ]
        for i, day in enumerate(daily.get("time", [])[:3]):
            lines.append(
                f"{day}: {daily['temperature_2m_min'][i]}–{daily['temperature_2m_max'][i]}°C, "
                f"rain chance {daily['precipitation_probability_max'][i]}%"
            )
        return "\n".join(lines)


_WEATHER = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog",
    48: "fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain",
    63: "rain", 65: "heavy rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    80: "rain showers", 81: "rain showers", 82: "violent showers", 95: "thunderstorm",
    96: "thunderstorm with hail", 99: "thunderstorm with hail",
}  # fmt: skip


# ---------------------------------------------------------------------------
# PC: status, open apps/URLs, shell


def system_status(_: Mapping[str, Any]) -> str:
    lines = [f"OS: {platform.system()} {platform.release()} ({platform.machine()})"]
    lines.append(f"CPU cores: {os.cpu_count()}")
    if hasattr(os, "getloadavg"):
        lines.append("Load average: " + ", ".join(f"{v:.2f}" for v in os.getloadavg()))
    try:
        import psutil  # type: ignore[import-not-found,import-untyped,unused-ignore]

        mem = psutil.virtual_memory()
        lines.append(f"CPU use: {psutil.cpu_percent(interval=0.3)}%")
        lines.append(f"Memory: {mem.percent}% used of {mem.total / 2**30:.1f} GiB")
        battery = psutil.sensors_battery()
        if battery is not None:
            plug = "charging" if battery.power_plugged else "on battery"
            lines.append(f"Battery: {battery.percent:.0f}% ({plug})")
    except Exception:
        lines.append("(install psutil for CPU %, memory and battery details)")
    usage = shutil.disk_usage(Path.home())
    lines.append(f"Disk (home): {usage.free / 2**30:.1f} GiB free of {usage.total / 2**30:.1f} GiB")
    return "\n".join(lines)


_APP = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,60}")


# Browser name -> (Windows "start" name, macOS app name, Linux executables).
BROWSERS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "chrome": ("chrome", "Google Chrome", ("google-chrome", "google-chrome-stable", "chromium")),
    "edge": ("msedge", "Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable")),
    "firefox": ("firefox", "Firefox", ("firefox",)),
    "brave": ("brave", "Brave Browser", ("brave-browser", "brave")),
    "opera": ("opera", "Opera", ("opera",)),
}
_BROWSER_ALIASES = {"google chrome": "chrome", "microsoft edge": "edge", "msedge": "edge"}
_BARE_SITE = re.compile(r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?:/\S*)?$", re.I)


_PROGRAM_EXT = re.compile(r"\.(exe|bat|cmd|msc|lnk|ps1)$", re.I)


def _windows_browser_exe(start_name: str) -> str | None:
    """Installed browser path from Windows' App Paths registry (no shell involved)."""
    if sys.platform != "win32":
        return shutil.which(start_name)
    import winreg

    sub = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{start_name}.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, sub) as key:
                value, _ = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if isinstance(value, str) and value.strip('"') and Path(value.strip('"')).is_file():
            return value.strip('"')
    return shutil.which(start_name)


def _browser(name: str) -> str:
    key = " ".join(name.lower().split())
    key = _BROWSER_ALIASES.get(key, key)
    if key not in BROWSERS:
        raise ToolError("unknown_browser")
    return key


def open_target(
    args: Mapping[str, Any], launcher: Callable[[list[str]], None] | None = None
) -> str:
    target = args["target"].strip()
    browser = _browser(args["browser"]) if args.get("browser") else None
    if _BARE_SITE.match(target) and not _PROGRAM_EXT.search(target):
        target = "https://" + target  # "youtube.com" means the website
    run = launcher or (lambda cmd: subprocess.Popen(cmd, close_fds=True))  # noqa: S603
    if re.match(r"^https?://", target, re.IGNORECASE):
        _check_url(target, resolve=False)
        if browser is None:
            webbrowser.open(target)
            return f"opened {target}"
        win, mac, linux = BROWSERS[browser]
        if sys.platform == "win32":
            # Never through cmd: a URL's & or | would be read as shell syntax.
            exe = _windows_browser_exe(win)
            if exe is None:
                raise ToolError("browser_not_found")
            run([exe, target])
        elif sys.platform == "darwin":
            run(["open", "-a", mac, target])
        else:
            exe = next((e for e in map(shutil.which, linux) if e), None)
            if exe is None:
                raise ToolError("browser_not_found")
            run([exe, target])
        return f"opened {target} in {browser}"
    if browser is not None:
        raise ToolError("browser_needs_url")
    if not _APP.fullmatch(target):
        raise ToolError("invalid_app_name")
    if sys.platform == "win32":
        run(["cmd", "/c", "start", "", target])
    elif sys.platform == "darwin":
        run(["open", "-a", target])
    else:
        exe = shutil.which(target.split()[0].lower())
        if exe is None:
            raise ToolError("app_not_found")
        run([exe])
    return f"launched {target}"


def run_shell(args: Mapping[str, Any], cwd: Path | None = None) -> str:
    """Owner-approved exact command; bounded time and output."""
    try:
        done = subprocess.run(  # noqa: S602 - owner approves the exact command text
            args["command"],
            shell=True,
            cwd=str(cwd or Path.home()),
            capture_output=True,
            text=True,
            timeout=60,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise ToolError("command_timeout") from None
    out = (done.stdout + ("\n[stderr]\n" + done.stderr if done.stderr.strip() else "")).strip()
    return f"exit code {done.returncode}\n{out[: MAX_RESULT_CHARS - 40]}"


# ---------------------------------------------------------------------------
# Registry


PERSONAL_TOOLS = frozenset(
    {
        "memory.remember",
        "memory.recall",
        "memory.forget",
        "reminders.add",
        "reminders.list",
        "reminders.complete",
        "reminders.snooze",
        "profile.view",
        "profile.update",
        "system.status",
        "shell.run",
    }
)


def _fmt_reminder(item: Mapping[str, Any]) -> str:
    due = item.get("due")
    when = _dt.datetime.fromisoformat(due).strftime("%a %d %b %H:%M") if due else "no time"
    mark = "done" if item.get("done") else "open"
    repeat = f", {item['repeat']}" if item.get("repeat") else ""
    return f"[{item['id']}] {item['text']} — {when} ({mark}{repeat})"


def assistant_registry(
    *,
    data_dir: Path,
    workspace: Path | None = None,
    cloud: bool = False,
    cloud_personal_tools: bool = False,
    enable_shell: bool = False,
    enable_web: bool = True,
    http: HttpFactory | None = None,
    resolve_hosts: bool = True,
    host_tools: bool = True,
    files_root: Path | None = None,
    vision: bool = False,
    tv_env: Mapping[str, str] | None = None,
    home_env: Mapping[str, str] | None = None,
) -> ToolRegistry:
    """Built-ins + assistant tools.

    Cloud sessions never get workspace file tools, and get personal tools
    (memory, reminders, PC status, shell) only with ``cloud_personal_tools``.
    """
    # host_tools=False (hosted web server): nothing that acts on or reports about
    # the machine MAX runs on — no workspace, PC status, shell or app launching.
    registry = builtin_registry(None if cloud or not host_tools else workspace)
    store = AssistantStore(data_dir)
    personal = not cloud or cloud_personal_tools
    tools: list[Tool] = []
    if personal:
        from max_core.profile import OwnerProfile, profile_tools

        tools += profile_tools(OwnerProfile(data_dir))
        tools += [
            Tool(
                "memory.remember",
                "Save a lasting fact about the owner or their preferences.",
                ToolRisk.EFFECTFUL,
                (ToolParam("fact", str, "the fact, one sentence", max_length=500),),
                lambda a: store.remember(a["fact"]),
            ),
            Tool(
                "memory.recall",
                "Search remembered facts. Empty query lists the most recent ones.",
                ToolRisk.READ_ONLY,
                (ToolParam("query", str, "keywords", required=False, max_length=200),),
                lambda a: (
                    "\n".join(f"[{i['id']}] {i['fact']}" for i in store.recall(a.get("query", "")))
                    or "nothing remembered yet"
                ),
            ),
            Tool(
                "memory.forget",
                "Delete a remembered fact by its id.",
                ToolRisk.EFFECTFUL,
                (ToolParam("id", str, "fact id from memory.recall", max_length=16),),
                lambda a: store.forget(a["id"]),
            ),
            Tool(
                "reminders.add",
                "Add a reminder or to-do. 'due' accepts 'in 20 minutes', 'in 2 hours', "
                "'today 18:30', 'tomorrow 9am', '5:30pm', 'friday 14:00', 'next monday', "
                "'tonight' or 'YYYY-MM-DD HH:MM'; omit for a plain to-do. 'repeat' is "
                "daily, weekdays, weekly or monthly and needs a due time.",
                ToolRisk.EFFECTFUL,
                (
                    ToolParam("text", str, "what to remember to do", max_length=300),
                    ToolParam("due", str, "when", required=False, max_length=40),
                    ToolParam("repeat", str, "how often", required=False, max_length=10),
                ),
                lambda a: (
                    "added "
                    + _fmt_reminder(
                        store.add_reminder(
                            a["text"],
                            parse_due(a["due"]) if a.get("due") else None,
                            a.get("repeat"),
                        )
                    )
                ),
            ),
            Tool(
                "reminders.list",
                "List open reminders and to-dos (set include_done to see finished ones).",
                ToolRisk.READ_ONLY,
                (ToolParam("include_done", bool, "include finished items", required=False),),
                lambda a: (
                    "\n".join(
                        _fmt_reminder(i) for i in store.reminders(a.get("include_done", False))
                    )
                    or "no reminders"
                ),
            ),
            Tool(
                "reminders.complete",
                "Mark a reminder or to-do as done by id.",
                ToolRisk.EFFECTFUL,
                (ToolParam("id", str, "reminder id", max_length=16),),
                lambda a: store.complete(a["id"]),
            ),
            Tool(
                "reminders.snooze",
                "Push a reminder back so it fires again later (default 10 minutes).",
                ToolRisk.EFFECTFUL,
                (
                    ToolParam("id", str, "reminder id", max_length=16),
                    ToolParam("minutes", int, "how long to snooze", required=False),
                ),
                lambda a: "snoozed " + _fmt_reminder(store.snooze(a["id"], a.get("minutes") or 10)),
            ),
        ]
        if not host_tools:
            tools.extend(
                (
                    Tool(
                        "notes.write",
                        "Save a new note in MAX's hosted personal store, never overwrite.",
                        ToolRisk.EFFECTFUL,
                        (
                            ToolParam("name", str, "note name", max_length=61),
                            ToolParam("content", str, "note content", max_length=4_000),
                        ),
                        lambda a: store.write_note(a["name"], a["content"]),
                    ),
                    Tool(
                        "notes.list",
                        "List names of notes saved in MAX's hosted personal store.",
                        ToolRisk.READ_ONLY,
                        (),
                        lambda _: store.list_notes(),
                    ),
                    Tool(
                        "notes.read",
                        "Read a saved MAX note by name, not a filesystem path.",
                        ToolRisk.READ_ONLY,
                        (ToolParam("name", str, "note name", max_length=61),),
                        lambda a: store.read_note(a["name"]),
                    ),
                )
            )
        if host_tools:
            tools.append(
                Tool(
                    "system.status",
                    "This PC's OS, CPU, memory, disk and battery status.",
                    ToolRisk.READ_ONLY,
                    (),
                    system_status,
                )
            )
        if enable_shell and host_tools:
            tools.append(
                Tool(
                    "shell.run",
                    "Run a shell command on the owner's PC (owner must approve the exact "
                    "command). 60 s limit.",
                    ToolRisk.EFFECTFUL,
                    (ToolParam("command", str, "the command line", max_length=1_000),),
                    lambda a: run_shell(a, workspace),
                )
            )
    if host_tools:
        tools.append(
            Tool(
                "apps.open",
                "Open a website (URL such as https://www.youtube.com) or launch an installed "
                "app by name (e.g. spotify). When the owner names a browser ('open YouTube "
                "in Chrome'), pass the site URL as target and the browser in 'browser'.",
                ToolRisk.EFFECTFUL,
                (
                    ToolParam("target", str, "URL or app name", max_length=500),
                    ToolParam(
                        "browser",
                        str,
                        "only if the owner names one: chrome, edge, firefox, brave or opera",
                        required=False,
                        max_length=20,
                    ),
                ),
                open_target,
            )
        )
    if enable_web:
        web = WebTools(
            http or (lambda: httpx.Client(follow_redirects=False)), resolve_hosts=resolve_hosts
        )
        tools += [
            Tool(
                "web.search",
                "Search the web; returns titles, links and snippets.",
                ToolRisk.READ_ONLY,
                (ToolParam("query", str, "search terms", max_length=300),),
                web.search,
            ),
            Tool(
                "web.read",
                "Fetch a public web page and return its text.",
                ToolRisk.READ_ONLY,
                (ToolParam("url", str, "http(s) URL", max_length=2_000),),
                web.read,
            ),
            Tool(
                "weather.current",
                "Current weather and 3-day forecast for a city or place name.",
                ToolRisk.READ_ONLY,
                (ToolParam("place", str, "city or place", max_length=100),),
                web.weather,
            ),
        ]
    if host_tools and not cloud and files_root is not None:
        from max_core.screen_vision import vision_tools

        tools.extend(vision_tools(files_root, vision=vision, screen=sys.platform == "win32"))
    if host_tools and not cloud and sys.platform == "win32":
        from max_core.desktop_awareness import desktop_tools
        from max_core.pc_control import pc_control_tools

        tools.extend(desktop_tools())
        tools.extend(pc_control_tools())
    if host_tools and not cloud and tv_env:
        from max_core.tv_control import make_tv, tv_tools

        tv = make_tv(tv_env)
        if tv is not None:
            tools.extend(tv_tools(tv))
    if host_tools and not cloud and home_env:
        from max_core.home_control import home_tools, make_home

        home = make_home(home_env)
        if home is not None:
            tools.extend(home_tools(home))
    for tool in tools:
        registry.register(tool)
    return registry


def assistant_store(data_dir: Path) -> AssistantStore:
    return AssistantStore(data_dir)


__all__ = [
    "PERSONAL_TOOLS",
    "AssistantStore",
    "WebTools",
    "assistant_registry",
    "html_to_text",
    "open_target",
    "parse_due",
    "quote_plus",
    "run_shell",
    "system_status",
]
