"""Issue #34: semantic memory against real PostgreSQL + pgvector.

Skipped unless MAX_PGVECTOR_TEST_URL points at a disposable database with the
pgvector extension available (CI runs it in the `pgvector` job). Each test
runs on fresh tables: Alembic schema via metadata, then the owner-operated
sql/optional_pgvector_384.sql, then the rollback script afterwards.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from max_core.memory import MemoryStore
from max_core.models import Base
from max_core.semantic_memory import SemanticMemoryError, SemanticMemoryIndex

SQL = Path(__file__).resolve().parents[1] / "sql"
MODEL = "local-384"
SHA = hashlib.sha256(b"fixture").hexdigest()


def unit(axis: int, tilt: int | None = None) -> list[float]:
    """A 384-d vector pointing mostly along ``axis``."""
    values = [0.001] * 384
    values[axis] = 1.0
    if tilt is not None:
        values[tilt] = 0.3
    return values


def _run_sql(engine: Engine, name: str) -> None:
    statements = [
        s.strip()
        for s in "\n".join(
            line for line in (SQL / name).read_text().splitlines() if not line.startswith("--")
        ).split(";")
        if s.strip()
    ]
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


@pytest.fixture
def engine() -> Iterator[Engine]:
    url = os.environ.get("MAX_PGVECTOR_TEST_URL")
    if not url:
        pytest.skip("MAX_PGVECTOR_TEST_URL is not configured")
    eng = create_engine(url, pool_pre_ping=True)
    with eng.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS max_memory_embeddings"))
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    _run_sql(eng, "optional_pgvector_384.sql")
    try:
        yield eng
    finally:
        _run_sql(eng, "optional_pgvector_384_rollback.sql")
        Base.metadata.drop_all(eng)
        eng.dispose()


def approved(store: MemoryStore, owner: str, scope: str, key: str, content: str, **kw: Any) -> Any:
    view = store.propose(
        owner_id=owner, scope=scope, subject_key=key, content=content,
        source_kind="explicit_user_correction", source_sha256=SHA, confidence=90, **kw,
    )  # fmt: skip
    return store.review(owner, view.id, expected_revision=view.revision, approve=True)


def search(
    index: SemanticMemoryIndex, owner: str = "owner", scope: str = "personal", **kw: Any
) -> Any:
    return index.search(
        owner_id=owner, scope=scope, embedding_model=kw.pop("model", MODEL),
        query_embedding=kw.pop("query", unit(0)), **kw,
    )  # fmt: skip


def put(index: SemanticMemoryIndex, view: Any, vec: list[float], **kw: Any) -> None:
    index.upsert(
        owner_id=kw.get("owner", "owner"), scope=kw.get("scope", "personal"),
        memory_id=view.id, expected_revision=kw.get("revision", view.revision),
        embedding_model=MODEL, embedding=vec,
    )  # fmt: skip


def test_extension_and_hnsw_index_are_installed(engine: Engine) -> None:
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT extversion FROM pg_extension WHERE extname='vector'")
        ).scalar()
        indexes = (
            connection.execute(
                text("SELECT indexdef FROM pg_indexes WHERE tablename='max_memory_embeddings'")
            )
            .scalars()
            .all()
        )
    assert any("hnsw" in i and "vector_cosine_ops" in i for i in indexes)


def test_nearest_approved_memory_is_returned_first(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    city = approved(store, "owner", "personal", "home_city", "Lives in Pune")
    food = approved(store, "owner", "personal", "food", "Vegetarian")
    put(index, city, unit(0))
    put(index, food, unit(1))
    hits = search(index, query=unit(0, tilt=1))
    assert [h.content for h in hits] == ["Lives in Pune", "Vegetarian"]
    assert hits[0].similarity > hits[1].similarity


def test_pending_and_rejected_memories_cannot_be_indexed(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    pending = store.propose(
        owner_id="owner", scope="personal", subject_key="topic", content="model guess",
        source_kind="inferred_from_task", source_sha256=SHA, confidence=40,
    )  # fmt: skip
    with pytest.raises(SemanticMemoryError, match="memory_not_approved_or_stale"):
        put(index, pending, unit(0))
    rejected = store.review("owner", pending.id, expected_revision=pending.revision, approve=False)
    with pytest.raises(SemanticMemoryError, match="memory_not_approved_or_stale"):
        put(index, rejected, unit(0))
    assert search(index) == ()


def test_correction_invalidates_old_embedding_until_reindexed(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    view = approved(store, "owner", "personal", "home_city", "Lives in Pune")
    put(index, view, unit(0))
    corrected = store.correct(
        "owner", view.id, expected_revision=view.revision, content="Lives in Mumbai",
        source_sha256=SHA,
    )  # fmt: skip
    assert search(index) == ()  # stale revision no longer matches
    with pytest.raises(SemanticMemoryError, match="memory_not_approved_or_stale"):
        put(index, corrected, unit(0), revision=view.revision)  # stale writer
    put(index, corrected, unit(0))
    assert [h.content for h in search(index)] == ["Lives in Mumbai"]


def test_owner_and_scope_isolation(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    mine = approved(store, "owner", "personal", "topic", "mine")
    theirs = approved(store, "other", "personal", "topic", "theirs")
    work = approved(store, "owner", "work", "topic", "work fact")
    put(index, mine, unit(0))
    put(index, theirs, unit(0), owner="other")
    put(index, work, unit(0), scope="work")
    assert [h.content for h in search(index)] == ["mine"]
    assert [h.content for h in search(index, owner="other")] == ["theirs"]
    assert [h.content for h in search(index, scope="work")] == ["work fact"]
    # Claiming someone else's memory under your own identity is refused.
    with pytest.raises(SemanticMemoryError, match="memory_not_approved_or_stale"):
        put(index, theirs, unit(1), owner="owner")
    assert search(index, model="other-model-384") == ()


def test_expired_memory_is_not_returned(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    soon = datetime.now(UTC) + timedelta(seconds=2)
    view = approved(store, "owner", "personal", "topic", "short-lived", expires_at=soon)
    put(index, view, unit(0))
    assert len(search(index)) == 1
    with engine.begin() as connection:  # simulate time passing
        connection.execute(
            text("UPDATE max_memories SET expires_at = now() - interval '1 second' WHERE id=:id"),
            {"id": view.id},
        )
    assert search(index) == ()


def test_hard_delete_removes_embedding(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    view = approved(store, "owner", "personal", "topic", "to forget")
    put(index, view, unit(0))
    store.delete("owner", view.id, expected_revision=view.revision)
    with engine.connect() as connection:
        left = connection.execute(text("SELECT count(*) FROM max_memory_embeddings")).scalar()
    assert left == 0 and search(index) == ()


def test_rollback_keeps_memories_and_core_runs_without_pgvector(engine: Engine) -> None:
    store, index = MemoryStore(engine), SemanticMemoryIndex(engine)
    view = approved(store, "owner", "personal", "topic", "kept")
    put(index, view, unit(0))
    _run_sql(engine, "optional_pgvector_384_rollback.sql")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM max_memories")).scalar() == 1
    with pytest.raises(SemanticMemoryError, match="semantic_backend_unavailable"):
        search(index)  # fails closed with a fixed code, no SQL leaked
    _run_sql(engine, "optional_pgvector_384.sql")  # re-install works (fixture rolls back)
