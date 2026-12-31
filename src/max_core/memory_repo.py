"""Keep MAX's state in the private Max-memory GitHub repo.

The web orb runs on a free host whose disk is wiped on every restart. This
syncs MAX's state files (memory, owner profile, reminders, notes, jobs,
background tasks, contacts, lessons and a monthly conversation journal per
device) to ``state/web/`` in the owner's private repo:

* at startup, files in the repo are downloaded into the data dir (repo wins);
* while running, a background thread uploads any file that changed;
* the owner-approved ``MEMORY.md`` facts are imported into memory on first run.

The web orb and the Windows app share the same files, so they share memory:
while running, remote changes are pulled when the local copy is unchanged.

Auth: ``MAX_MEMORY_GITHUB_TOKEN`` (fine-grained, *Contents: read and write*), or
else the connected GitHub account's token. ``MAX_MEMORY_REPO`` is owner/name and
defaults to ``<connected account>/Max-memory``. Tokens only go to api.github.com.
Nothing syncs until the first successful download, so an empty new install
never overwrites the repo.
"""

from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

API = "https://api.github.com"
PREFIX = "state/web"
# Explicit allowlist: the desktop data folder also holds config.json and other
# files that can contain keys, so never glob "*.json".
PATTERNS = (
    "memory.json",
    "notes.json",
    "reminders.json",
    "jobs.sqlite3",
    "comms.sqlite3",
    "evolution.sqlite3",
    "routines.sqlite3",
    "sessions.sqlite3",
    "MEMORY.md",
    "profile.json",
    "tasks.json",
    "brief-last.txt",
    "journal-*.md",
    # Passkey public keys and sign counts only (no secrets), so a redeploy of
    # the web orb doesn't silently drop approval step-up.
    "web-passkeys.json",
)
MAX_FILE_BYTES = 900_000  # GitHub contents API limit is 1 MB


def synced(name: str) -> bool:
    """Only allowlisted state files (exact names or the journal pattern)."""
    return (
        "/" not in name
        and not name.startswith(".")
        and any(fnmatch.fnmatchcase(name, pattern) for pattern in PATTERNS)
    )


class MemoryRepoSync:
    def __init__(
        self,
        repo: str | Callable[[], str | None],
        token: str | Callable[[], str | None],
        data_dir: Path,
        *,
        branch: str = "main",
        http: Callable[[], httpx.Client] | None = None,
    ) -> None:
        if isinstance(repo, str) and repo.count("/") != 1:
            raise ValueError("invalid_memory_repo")
        self._repo = repo
        self.branch, self.dir = branch, Path(data_dir)
        self._token = token
        self._pulled = False
        self._http = http or (lambda: httpx.Client(timeout=20.0, follow_redirects=False))
        self._shas: dict[str, str] = {}  # repo path -> blob sha
        self._digests: dict[str, str] = {}  # local name -> content digest last synced
        self._stop = threading.Event()
        self._lock = threading.Lock()

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], data_dir: Path, *, github: Any = None
    ) -> MemoryRepoSync | None:
        """``github`` is the connected GitHub connector, used when no token is set."""
        token = env.get("MAX_MEMORY_GITHUB_TOKEN", "").strip()
        repo = env.get("MAX_MEMORY_REPO", "").strip()
        branch = env.get("MAX_MEMORY_BRANCH", "main").strip()
        if env.get("MAX_MEMORY_SYNC", "").strip().lower() in {"no", "off", "0"}:
            return None
        if token and repo:
            return cls(repo, token, data_dir, branch=branch)
        if github is None:
            return None

        def account_token() -> str | None:
            try:
                return github.fresh_token() if github.status()["connected"] else None
            except Exception:
                return None

        def account_repo() -> str | None:
            if repo:
                return repo
            account = github.status().get("account")
            return f"{account}/Max-memory" if account else None

        return cls(account_repo, token or account_token, data_dir, branch=branch)

    @property
    def repo(self) -> str | None:
        value = self._repo() if callable(self._repo) else self._repo
        return value if isinstance(value, str) and value.count("/") == 1 else None

    @property
    def ready(self) -> bool:
        return self.repo is not None and self._current_token() is not None

    def _current_token(self) -> str | None:
        value = self._token() if callable(self._token) else self._token
        return value or None

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._current_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _get(self, client: httpx.Client, path: str) -> Any:
        response = client.get(
            f"{API}/repos/{self.repo}/contents/{path}",
            params={"ref": self.branch},
            headers=self._headers(),
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _local_files(self) -> list[Path]:
        found: set[Path] = set()
        for pattern in PATTERNS:
            found.update(p for p in self.dir.glob(pattern) if p.is_file())
        return sorted(found)

    # download ----------------------------------------------------------------
    def pull(self) -> int:
        """Download repo state into the data dir. Returns files written."""
        if not self.ready:
            return 0
        self.dir.mkdir(parents=True, exist_ok=True)
        written = 0
        with self._lock, self._http() as client:
            listing = self._get(client, PREFIX) or []
            for entry in listing if isinstance(listing, list) else []:
                name = str(entry.get("name", ""))
                if entry.get("type") != "file" or "/" in name or name.startswith("."):
                    continue
                if not synced(name):
                    continue
                item = self._get(client, f"{PREFIX}/{name}")
                if not item or item.get("encoding") != "base64":
                    continue
                data = base64.b64decode(item["content"])
                (self.dir / name).write_bytes(data)
                self._shas[f"{PREFIX}/{name}"] = str(item["sha"])
                self._digests[name] = self._digest(data)
                written += 1
            if not (self.dir / "memory.json").exists():
                written += self._import_memory_md(client)
            self._pulled = True
        return written

    def refresh(self) -> int:
        """Pull files another MAX (web or Windows) changed, unless edited here too."""
        if not self.ready or not self._pulled:
            return 0
        written = 0
        with self._lock, self._http() as client:
            listing = self._get(client, PREFIX) or []
            for entry in listing if isinstance(listing, list) else []:
                name = str(entry.get("name", ""))
                repo_path = f"{PREFIX}/{name}"
                if entry.get("type") != "file" or not synced(name):
                    continue
                if self._shas.get(repo_path) == str(entry.get("sha")):
                    continue
                local = self.dir / name
                try:
                    current = self._digest(local.read_bytes()) if local.exists() else None
                except OSError:
                    continue
                if current is not None and current != self._digests.get(name):
                    continue  # changed here too: our push wins this round
                item = self._get(client, repo_path)
                if not item or item.get("encoding") != "base64":
                    continue
                data = base64.b64decode(item["content"])
                tmp = local.with_suffix(local.suffix + ".sync")
                tmp.write_bytes(data)
                tmp.replace(local)
                self._shas[repo_path] = str(item["sha"])
                self._digests[name] = self._digest(data)
                written += 1
        return written

    def _import_memory_md(self, client: httpx.Client) -> int:
        item = self._get(client, "MEMORY.md")
        if not item or item.get("encoding") != "base64":
            return 0
        text = base64.b64decode(item["content"]).decode("utf-8", "replace")
        facts = [
            line[2:].strip()
            for line in text.splitlines()
            if line.startswith("- ") and line[2:].strip()
        ][:500]
        if not facts:
            return 0
        rows = [
            {"id": hashlib.sha1(f.encode()).hexdigest()[:8], "fact": f, "created": ""}  # noqa: S324
            for f in facts
        ]
        (self.dir / "memory.json").write_text(
            json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8"
        )
        return 1

    # upload ------------------------------------------------------------------
    @staticmethod
    def _wal_checkpoint(path: Path) -> None:
        try:
            with contextlib.closing(sqlite3.connect(path, timeout=2.0)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass

    def push(self) -> int:
        """Upload every state file that changed since the last sync."""
        if not self.ready or not self._pulled:
            return 0  # never upload before the repo's state has been downloaded
        uploaded = 0
        with self._lock, self._http() as client:
            for path in self._local_files():
                if path.suffix == ".sqlite3":
                    self._wal_checkpoint(path)
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                digest = self._digest(data)
                if len(data) > MAX_FILE_BYTES or self._digests.get(path.name) == digest:
                    continue
                repo_path = f"{PREFIX}/{path.name}"
                if repo_path not in self._shas:
                    existing = self._get(client, repo_path)
                    if existing:
                        self._shas[repo_path] = str(existing["sha"])
                body: dict[str, Any] = {
                    "message": f"MAX state: {path.name}",
                    "content": base64.b64encode(data).decode(),
                    "branch": self.branch,
                }
                if repo_path in self._shas:
                    body["sha"] = self._shas[repo_path]
                response = client.put(
                    f"{API}/repos/{self.repo}/contents/{repo_path}",
                    json=body,
                    headers=self._headers(),
                )
                if response.status_code == 409:  # stale sha: refresh next round
                    self._shas.pop(repo_path, None)
                    continue
                response.raise_for_status()
                self._shas[repo_path] = str(response.json()["content"]["sha"])
                self._digests[path.name] = digest
                uploaded += 1
        return uploaded

    def start(self, interval: float = 60.0) -> None:
        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    if not self._pulled:
                        self.pull()  # e.g. GitHub got connected after startup
                    self.refresh()
                    self.push()
                except Exception as exc:
                    log.warning("memory repo sync failed: %s", type(exc).__name__)

        threading.Thread(target=loop, name="max-memory-sync", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.push()
        except Exception as exc:
            log.warning("final memory repo sync failed: %s", type(exc).__name__)
