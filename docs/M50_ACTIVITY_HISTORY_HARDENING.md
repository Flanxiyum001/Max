# Tool activity history: privacy and recovery (issue #50)

Scope: existing single-owner tool history. A denied unknown tool is displayed as
`<unrecognized>` rather than arbitrary model text in both execution loops. The
JSONL observer also normalizes unknown tools by error type, retains only a fixed
error-code vocabulary, and exports only validated metadata fields. Old unknown
names are normalized on read/compaction, but previously written files are not
securely erased; keep the local history private or remove it when appropriate.

A bounded tail scan recovers the last valid cursor after a torn final line,
and the next write separates the torn line from the new record. One process-wide
lock and a fresh cursor check serialize multiple timeline instances in the same
MAX process. Compaction retains a byte-bounded recent suffix via atomic
replacement; failure leaves old history intact rather than truncating it.
Malformed entries are skipped, unexpected fields are not re-exported, and
pagination stays monotonic. Existing JSONL format and API shape remain compatible.

These are host-reported observations, not authenticated independent execution
proof: a malicious process with the ability to edit the file can still forge
well-formed events. Multi-process locking, authenticated task/owner/device binding,
tool-start/cancel events, durable worker/observer attestations, actual isolated
coding execution, live device acceptance and tamper-evident audit remain outstanding.
Appends are not fsynced individually; unexpected power loss can still lose data.

Rollback: revert this PR, no database migration. Compaction deletes aged records
by the existing retention policy; removed records cannot be restored by rollback.
