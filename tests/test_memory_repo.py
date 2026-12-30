from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx

from max_core.memory_repo import MemoryRepoSync


class FakeGitHub:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.puts: list[str] = []
        self.auth: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.auth.add(request.headers.get("authorization", ""))
        assert request.url.host == "api.github.com"
        path = request.url.path.split("/contents/", 1)[1]
        if request.method == "GET":
            if path in self.files:
                data = self.files[path]
                return httpx.Response(
                    200,
                    json={
                        "type": "file",
                        "encoding": "base64",
                        "sha": f"sha-{len(data)}",
                        "content": base64.b64encode(data).decode(),
                        "name": path.rsplit("/", 1)[-1],
                    },
                )
            children = [k for k in self.files if k.startswith(path + "/")]
            if children:
                return httpx.Response(
                    200, json=[{"type": "file", "name": k.rsplit("/", 1)[-1]} for k in children]
                )
            return httpx.Response(404, json={})
        body: Any = json.loads(request.content)
        self.files[path] = base64.b64decode(body["content"])
        self.puts.append(path)
        return httpx.Response(200, json={"content": {"sha": f"new-{len(self.puts)}"}})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def test_first_run_imports_memory_md_then_pushes_changes(tmp_path: Path) -> None:
    gh = FakeGitHub(
        {"MEMORY.md": b"# MAX memory\n\n- Owner prefers concise replies.\n- Lives in India.\n"}
    )
    sync = MemoryRepoSync("o/Max-memory", "tok", tmp_path, http=gh.client)
    assert sync.pull() == 1
    facts = [row["fact"] for row in json.loads((tmp_path / "memory.json").read_text())]
    assert facts == ["Owner prefers concise replies.", "Lives in India."]
    assert sync.push() == 1 and gh.puts == ["state/web/memory.json"]
    assert sync.push() == 0  # unchanged
    (tmp_path / "reminders.json").write_text("[]")
    assert sync.push() == 1 and gh.auth == {"Bearer tok"}


def test_restart_restores_state_from_repo(tmp_path: Path) -> None:
    gh = FakeGitHub(
        {
            "state/web/memory.json": b'[{"id":"a","fact":"x","created":""}]',
            "state/web/jobs.sqlite3": b"SQLite",
            "state/web/evil.sh": b"rm -rf",
        }
    )
    sync = MemoryRepoSync("o/Max-memory", "tok", tmp_path, http=gh.client)
    assert sync.pull() == 2
    assert (tmp_path / "jobs.sqlite3").read_bytes() == b"SQLite"
    assert not (tmp_path / "evil.sh").exists()
    assert sync.push() == 0  # nothing changed since restore


def test_from_env_needs_token_and_repo(tmp_path: Path) -> None:
    assert MemoryRepoSync.from_env({}, tmp_path) is None
    assert (
        MemoryRepoSync.from_env(
            {"MAX_MEMORY_GITHUB_TOKEN": "t", "MAX_MEMORY_REPO": "o/r"}, tmp_path
        )
        is not None
    )


def test_never_uploads_config_or_other_json(tmp_path: Path) -> None:
    gh = FakeGitHub({})
    sync = MemoryRepoSync("o/Max-memory", "tok", tmp_path, http=gh.client)
    sync.pull()
    (tmp_path / "config.json").write_text('{"openai_api_key": "sk-secret"}')
    (tmp_path / "credentials.json").write_text("{}")
    (tmp_path / "notes.json").write_text("[]")
    sync.push()
    assert gh.puts == ["state/web/notes.json"]


def test_no_upload_before_first_download(tmp_path: Path) -> None:
    gh = FakeGitHub({"state/web/memory.json": b"[]"})
    sync = MemoryRepoSync("o/Max-memory", "tok", tmp_path, http=gh.client)
    (tmp_path / "memory.json").write_text('[{"id":"x","fact":"local only","created":""}]')
    assert sync.push() == 0 and gh.puts == []


def test_web_and_windows_share_memory_through_the_repo(tmp_path: Path) -> None:
    gh = FakeGitHub({"state/web/memory.json": b"[]"})
    web_dir, pc_dir = tmp_path / "web", tmp_path / "pc"
    web = MemoryRepoSync("o/Max-memory", "tok", web_dir, http=gh.client)
    pc = MemoryRepoSync("o/Max-memory", "tok", pc_dir, http=gh.client)
    web.pull()
    pc.pull()
    fact = b'[{"id":"a","fact":"Owner likes Ava","created":""}]'
    (web_dir / "memory.json").write_bytes(fact)
    assert web.push() == 1
    assert pc.refresh() == 1
    assert (pc_dir / "memory.json").read_bytes() == fact


class _Connector:
    def __init__(self, connected: bool) -> None:
        self.connected = connected

    def status(self) -> dict[str, Any]:
        return {"connected": self.connected, "account": "Flanxiyum001"}

    def fresh_token(self) -> str:
        return "ghu_connected_account"


def test_uses_connected_github_account_when_no_token(tmp_path: Path) -> None:
    connector = _Connector(False)
    sync = MemoryRepoSync.from_env({}, tmp_path, github=connector)
    assert sync is not None and not sync.ready
    assert sync.pull() == 0  # waits until GitHub is connected
    connector.connected = True
    assert sync.ready and sync.repo == "Flanxiyum001/Max-memory"
    gh = FakeGitHub({"state/web/notes.json": b"[]"})
    sync._http = gh.client
    assert sync.pull() == 1 and gh.auth == {"Bearer ghu_connected_account"}
    assert MemoryRepoSync.from_env({"MAX_MEMORY_SYNC": "off"}, tmp_path, github=connector) is None


def test_syncs_routines_sessions_memory_md_and_checkpoints_wal(tmp_path: Path) -> None:
    import sqlite3

    gh = FakeGitHub({})
    sync = MemoryRepoSync("o/Max-memory", "tok", tmp_path, http=gh.client)
    sync.pull()

    (tmp_path / "MEMORY.md").write_text("- Owner likes espresso.\n", encoding="utf-8")
    (tmp_path / "sessions.sqlite3").write_bytes(b"SQLite-sessions")

    db_path = tmp_path / "routines.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (name TEXT)")
    conn.execute("INSERT INTO items VALUES ('wal_marker_value')")
    conn.commit()
    try:
        assert sync.push() == 3
    finally:
        conn.close()

    assert set(gh.puts) == {
        "state/web/MEMORY.md",
        "state/web/routines.sqlite3",
        "state/web/sessions.sqlite3",
    }
    assert b"wal_marker_value" in gh.files["state/web/routines.sqlite3"]
