# Repository planning safeguards (#39)

The [web planner](M44_MAX_ON_MAX_PILOT.md) accepts a signed-in owner session
and checks the browser origin when present. It shares the web request rate limit
and allows one active plan per app process. A session check before model submission
prevents a logout observed during GitHub reads from starting that call. A further
check before returning the plan prevents saving after an observed revocation.
Revocation cannot recall an already submitted request.

## What reaches the model

The reader verifies the repository name, numeric ID and default branch `max`.
It reads `ARCHITECTURE.md`, the docs listing and any selected excerpt at a
single resolved commit. Issues are read live. Requests use a fixed list of
GET paths, no redirects, uncompressed responses and a 2 MB per-response cap.
HTTPX operation timeouts and monotonic checks between chunks limit slow reads.
There is no independent process deadline.

The optional file must be `docs/PRODUCT_SPECIFICATION.md`, `docs/TECHNICAL_DESIGN.md`
or `docs/ROADMAP.md`. Both directory entry and file response must identify the
same path and blob SHA. Duplicate entries, explicit symlink or submodule metadata,
and invalid encoding stop the run. These checks depend on GitHub's metadata.

The prompt includes up to 10,000 architecture characters, 5,000 characters
per issue body, and 3,000 characters shared between the document listing and
an optional 2,000-character excerpt. Quoted data is checked again after escaping
the delimiters. Oversized input is rejected. Smaller model context windows can
still reject requests. Each plan uses one tool-free completion through the
existing model gateway and its configured cost limits. A price estimate cannot
guarantee final billing.

All source text and the reply are untrusted. Only validated source identifiers
become links. The UI uses plain text for model output. Review even claims
labelled as verified by the model. The optional source history is a convenience
for the single owner and provides no independent attestation.

## GitHub access

By default the reader uses the orb's connected GitHub token when available,
otherwise it reads anonymously. It ignores environment proxies in this mode.
This verifies repository identity only. GitHub installation identity remains
an open gate.

On a host requiring a trusted outbound proxy, set `MAX_SELF_PLAN_PUBLIC_PROXY=yes`
with a configured `HTTPS_PROXY` to use the public repository without retrieving
or forwarding the owner's GitHub token. This mode requires GitHub to report
`private: false`. The proxy can observe repository requests and may provide its
own network authentication. Use it only on a trusted host with reviewed CA
settings. There is no automatic switch to this mode or fallback to the
connected account. Neither mode adds OAuth scopes or enables GitHub writes.

## Verification and rollback

Run `python -m pytest -q tests/test_self_plan.py tests/test_plan_history.py`.
For a browser check use an isolated local data directory with memory sync off,
fixture GitHub reads and a tool-free model stub. Confirm invalid issues stay
local, markup displays literally, and source history survives reload only
after opt-in. Confirm clearing empties it.

Revert the feature commit to remove the page and extensions. There is no
Core database migration. Clear saved sources before rollback or separately
remove the private history database with the owner's approval.
