# M46 — pgvector staging proof (issue #34)

Semantic memory (M14/M37) is **optional**. The core install, migrations and
CI `core` job never need pgvector. This milestone proves the optional path on
a real PostgreSQL + pgvector database before anyone enables it on staging.

## What is proven automatically

`tests/test_pgvector_staging.py` runs in the separate `pgvector` CI job
(`pgvector/pgvector:pg17`) and locally whenever `MAX_PGVECTOR_TEST_URL` points
at a **disposable** database. Each test installs `sql/optional_pgvector_384.sql`
on fresh tables and removes it with `sql/optional_pgvector_384_rollback.sql`.

| Property | Test |
| --- | --- |
| Extension + HNSW cosine index installed | `test_extension_and_hnsw_index_are_installed` |
| Nearest approved memory ranks first | `test_nearest_approved_memory_is_returned_first` |
| Pending / rejected memories never indexed | `test_pending_and_rejected_memories_cannot_be_indexed` |
| Correction invalidates the old embedding; stale writers refused | `test_correction_invalidates_old_embedding_until_reindexed` |
| Owner, scope and embedding-model isolation | `test_owner_and_scope_isolation` |
| Expired memories not recalled | `test_expired_memory_is_not_returned` |
| Hard delete cascades to the embedding | `test_hard_delete_removes_embedding` |
| Rollback keeps memories; search fails closed with a fixed code; reinstall works | `test_rollback_keeps_memories_and_core_runs_without_pgvector` |

Run locally:

```bash
MAX_PGVECTOR_TEST_URL=postgresql+psycopg://USER:PASS@localhost:5432/scratch_db \
  python -m pytest -q tests/test_pgvector_staging.py
```

The fixture **drops MAX tables** in that database. Never point it at staging
or production.

## Staging rollout (owner-operated)

1. Take a backup and **restore it once into a scratch database** to prove the
   backup is usable (`pg_dump -Fc` → `pg_restore -d scratch`). Record the time.
2. `alembic upgrade head` on staging.
3. As the database owner: `psql -f sql/optional_pgvector_384.sql`.
4. Embeddings stay **local** (384-d model on the MAX host). No memory text is
   sent to an external embedding API by default; doing so needs a separate,
   explicit owner decision and the M16 egress guard.
5. Index approved memories only; watch recall through the existing M37 path.

## Rollback

`psql -f sql/optional_pgvector_384_rollback.sql` drops only
`max_memory_embeddings`. Approved memories in `max_memories` are untouched and
embeddings can be rebuilt. The shared `vector` extension is left in place on
purpose. If anything is worse than that, restore the step-1 backup.

## Still needs the owner

A real staging run (steps 1–5 against the owner's staging database) cannot be
done from CI; record its date and result here when it happens.
