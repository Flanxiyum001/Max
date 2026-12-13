# Personal routines and activity inbox

MAX now has a durable routine inbox at `/routines`, linked from the web orb and
the Windows orb's tray/context menus. Windows uses its existing local companion
and the same authenticated web controls. There is no separate cloud account or
cross-device sync introduced by this change.

## Included

- Morning briefs (08:00 by default), evening check-ins, weekly reviews, daily
  meeting preparation, and custom recurring follow-ups with weekday selection.
- Timezone, overnight quiet hours, individual enable/disable, and pause-all.
- Owner-maintained goals with recorded progress and active/paused/done status.
- Persistent results, running/failed status, read acknowledgements and 30-day retention.
- Server-side ticking even when the browser tab is closed. Windows ticks while
  the local companion runs, including when its orb is hidden to the tray.
- Three generation attempts per routine/day, ten-minute crash/retry leases,
  atomic claims across processes sharing one data directory, stale-result fencing,
  and at most three generations per tick. Missed work catches up for six hours.
- Existing orb text/voice delivery reads the same inbox. A consumed announcement
  stays visible there if a client disconnects before hearing it.

Morning is enabled by default, matching the prior brief behavior. The other
presets are disabled until selected in the controls. `MAX_BRIEF_TIME` and
`MAX_TIMEZONE` seed first-run settings; subsequent changes use the saved controls.
The fallback timezone is Asia/Kolkata. Equal quiet-hour endpoints disable quiet
hours. Configured zones use IANA data, including on Windows via `tzdata`.

## Context and boundaries

The trusted host reads permitted reminders, today's configured calendar feed,
bounded memory and owner-entered goals. It calls the configured model without
tools or conversation-history writes. Personal context is omitted if personal
tools are not permitted. Model/provider privacy admission remains in the normal
Gateway. Outputs are drafts; no routine sends messages, completes goals, edits
files or approves actions. Prompt injection in stored text cannot acquire tools.

Goals/progress are user reports, not independently verified task completion.
Meeting preparation runs at its selected daily time, not before each event.
Weekly review summarizes recorded current state, not an audited week's history.
Custom follow-ups use available stored context; they do not continuously browse,
scan email, watch live prices or execute arbitrary delegated projects.

Routine settings/results/goals are in `routines.sqlite3` under `MAX_DATA_DIR`.
Use a private persistent volume on hosted MAX; the file uses the existing local
data-directory access boundary and is not additionally encrypted. Owner controls
require the existing authenticated cookie and mutation routes check Origin.
Do not share the data directory between different owners. Per-instance limits do
not replace provider account spending limits. Configure those separately.

## Dots comparison and remaining work

Reference: OpenAI's [Getting started with your dot](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot)
and [Introducing dots](https://openai.com/index/introducing-dots/), reviewed 2026-12-13.
Dots describes persistent context, ongoing responsibilities, proactive updates,
connected apps, activity timelines, voice and cloud/local computers. MAX already
has separate implementations for memory, tools, background tasks, voice and
activity; this change connects its personal routines and briefings.

This is not full Dots parity: OpenAI's hosted computer, proprietary orchestration,
Slack/Teams/iMessage/RCS channels, mobile push, always-online hosting and live
event monitoring are not supplied by this PR. MAX cannot run with its host off.
Calendar/model setup and physical Windows voice/toast acceptance remain required.

## Validation and rollback

Regression tests cover DST repeated hours, competing workers, restart/failure
recovery, stale worker fencing, bounded retries, quiet/pause policy, weekday
schedules, owner-only endpoints, cross-origin rejection, goals, and lifecycle.
Provider calls are mocked; no live model or connected-account actions are tested.
Pause all routines to stop new generation. Reverting the PR disables these routes
and workers; the additive SQLite file can be retained privately or removed by the
owner. Existing reminders and task databases are unchanged.
