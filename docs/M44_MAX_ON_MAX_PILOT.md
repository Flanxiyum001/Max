# Plan MAX issues · read-only pilot (#39)

Sign in to the web orb, open **Tools & apps → Plan MAX issues**, then choose
up to three open issues in `Flanxiyum001/Max`. Leave the field blank to pick up
to three recently updated issues from the first 20 open entries. Pull requests
are excluded. If none qualify, enter issue numbers directly.

Optionally include the opening excerpt of the product specification, technical
design or roadmap. **Generate plan** sends the selected public repository
material to the configured model. Its normal provider charges and privacy
settings apply. Opening the page or reading saved sources makes no model call.
A working model configuration is required to generate a plan.

The model is asked to separate facts, priorities, implementation steps and
assumptions. Review its claims against the source links. The architecture,
documentation directory and selected document links point to a specific commit.
Issues can change after the run. Model output stays plain text. MAX has no
tools, approval controls or GitHub write operations in this planner.

## Saved sources

Select **Keep a local record** for each run you want to remember. Open **Saved
sources** to review the latest 20 saved runs or clear them with confirmation.
The server stores only the UTC time, commit, issue numbers and selected filename
in `plan-history.sqlite3` in the MAX data directory. Anyone with a valid owner
session can view these references. They are excluded from MAX memory sync.
The history contains no issue text, prompts, plans or account tokens. If saving
fails, the page still shows the plan and explains that the sources were lost.

This is local SQLite storage. An ephemeral server can lose it on restart.
Clearing deletes the rows. Filesystem or backup copies can remain.

## API

The authenticated page is `/self-plan`. For example, send this JSON to
`POST /api/self-plan` using the existing owner session.

```json
{"issues": [39, 40], "document": "TECHNICAL_DESIGN.md", "save_sources": true}
```

All three fields are optional. The defaults are recent issues, no excerpt
and no saved record. Issue numbers must be positive integers of at most ten
digits. The response includes `plan`, `commit`, `issues`, `sources`, `document`,
`sources_saved` and a reminder to check the plan. Use authenticated
`GET /api/self-plan/history` to list entries or `DELETE /api/self-plan/history`
to clear them. See [reader and storage boundaries](M39_SELF_PLAN_HARDENING.md)
for limits, proxy setup, security assumptions and rollback.

GitHub installation identity verification, independent billing reconciliation,
isolated execution and any repository changes remain outside this pilot.
