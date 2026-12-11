-- OWNER-OPERATED rollback for sql/optional_pgvector_384.sql (issue #34).
-- Removes only MAX's embedding table and its indexes. Approved memories in
-- max_memories are untouched; embeddings can be rebuilt from them later.
-- The shared `vector` extension is left in place on purpose: other databases
-- or tables may use it. Drop it yourself only if nothing else does:
--   DROP EXTENSION vector;
DROP TABLE IF EXISTS max_memory_embeddings;
