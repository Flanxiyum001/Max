# MAX-on-MAX planning: hardened read-only slice (issue #39)

This hardens the existing owner-triggered planning pilot, not a coding executor.
The public source is pinned to repository name and numeric repository ID, with
the expected default branch `max`. Architecture and doc-file listing are read
at one resolved commit; issue state is necessarily observed live (issue links
are not commit snapshots). Only these exact GET resources are permitted; no
generic path, arbitrary branch, encoded traversal, other repository or redirect.

The reader requests uncompressed responses, checks Content-Length where present,
and stops consuming a streamed response at 2 MB. HTTPX per-operation timeouts and
monotonic checks between chunks bound ordinary slow reads; this is not an
independently enforced network/process deadline. Malformed API shapes, mismatched
issue IDs and bad source encoding fail closed. Repository data is quoted for a
tool-free model call; the model's output remains unverified advice.

To fit the gateway's 32,000-character message contract, architecture is clipped
to 10,000 characters, issue bodies to 5,000, and doc names collectively to 3,000.
An aggregate size check rejects oversized escaped input. Smaller provider context
windows can still reject the request; MAX reports a sanitized model failure.
The doc listing is filenames only, not evidence of their contents.

The existing owner-authenticated web endpoint and optional GitHub OAuth token
are unchanged; absent token, the public repository can be read anonymously.
This is not proof of GitHub installation identity, a new OAuth scope, a durable
audit trail, live provider acceptance or authorization to write. No repository
writes by MAX are possible through the reader.

Rollback: revert this PR. No schema, credential or stored-data changes.
