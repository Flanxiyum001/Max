# MAX-on-MAX read-only planning pilot (issue #39, first slice)

`POST /api/self-plan` (web orb, login required) with `{"issues": [41, 42]}`
(up to 3; empty = the 3 most recently updated open issues) returns a plan:
verified facts with sources, a priority order, an implementation outline and
assumptions, plus the commit the docs were read at and links to every source.

## What it can't do
- Write anything. The reader sends only `GET` to
  `https://api.github.com/repos/Flanxiyum001/Max/...` (pinned; `..` and `//`
  refused; no redirects; 2 MB per response). No comments, branches, PRs or code.
- Act on issue text. The model is called through `session.complete`, which has
  no tools. Issue bodies and docs are fenced as untrusted data, and fence
  look-alikes inside them are neutralised.
- Read beyond bounds: ARCHITECTURE.md 30,000 chars, each issue 6,000 chars,
  at most 3 issues, 200 doc names.

It uses the GitHub account connected in the orb (Tools & apps); without one,
GitHub answers 403 for private repos and the endpoint reports
`github_access_denied`.

## Not done (later #39 gates)
An isolated working-tree runner, any GitHub write, reading doc file contents
beyond ARCHITECTURE.md, cost budgets per run, a UI button, and recording
redacted provenance durably.
