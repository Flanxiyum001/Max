# MAX Live Assist - Windows preview (milestone 1)

## Objective and research

On December 14, 2026, OpenAI introduced Skydive; its December 18 update added
Windows support. Its [public architecture description](https://openai.com/index/meet-skydive/)
describes continuous desktop video and audio streams, fast model-to-desktop
actions, interruption, annotations and concurrent safety screening. It reports
substantial speed gains on its own inference infrastructure. This is evidence of
observable functionality, not access to its source, weights or protocols. No
proprietary binaries, UI, assets, private endpoints or code were copied.

Practical references for future work:

- [Microsoft UFO](https://github.com/microsoft/UFO/blob/main/ufo/README.md):
  Windows accessibility/control discovery combined with visual grounding and
  APIs; evaluate its techniques rather than adopting its runtime.
- [pywinauto](https://github.com/pywinauto/pywinauto): potential Windows UI
  Automation adapter for reliable element identity instead of coordinates.
- [OpenAdapt](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/capture/README.md):
  demonstration-based capture and action evidence; MAX should default to no
  recording of screen or audio content.
- [Trail of Bits Ghidra headless skill](https://github.com/trailofbits/skills-curated/blob/main/plugins/ghidra-headless/skills/ghidra-headless/SKILL.md)
  and [Ghidra MCP skill](https://github.com/themixednuts/GhidraMCP/blob/main/skills/ghidra-mcp/SKILL.md):
  useful references for authorized binary analysis, not necessary for this
  clean-room behavioral study. Neither is installed or executed by this PR.

## Reusable reverse-engineering workflow for MAX engineers

1. **Scope and authority:** identify the target, owner's authorization, platform,
   available public documentation, permitted artifacts and exclusions. Do not
   bypass authentication, licensing, DRM, anti-cheat, or other access controls.
2. **Characterize behavior:** collect public demos/docs, describe inputs,
   observable outputs and timing, and label each observation vs. inference.
   For software the owner may actually inspect, use isolated reproducible tests;
   for authorized binaries, consider Ghidra for static analysis or a sandboxed
   debugger for runtime observations. Never install unreviewed executable skills.
3. **Specify contracts:** map behavior to independent data types, state machines,
   safety boundaries, invariants and measurable acceptance cases. Avoid copying
   protected designs or repackaging third-party proprietary assets.
4. **Audit MAX:** map each requirement to an existing component or a narrowly
   scoped missing capability. Check actual source, not just README claims.
5. **Implement and verify:** use public platform APIs, write original code,
   test failure/denial paths, benchmark real latency and compare to observations.
   Pin and review dependencies/licenses if actually added; do not claim parity
   based on fixtures. Submit a separate owner-reviewed PR with rollback steps.

There is no universal reverse-engineering method; encrypted, server-only,
protected and inaccessible internals may remain unknowable.

## Implementation decision

The owner's request authorizes a focused runtime milestone beyond Phase 0.
Use MAX's existing Windows GDI capture, input backend, local vision gateway,
and bounded harness. A new explicit `/live` turn uses a separate registry
with no shell, file, MCP, background jobs, memory or alternative model routes.
`live assist:` is an equivalent typed/voice-transcribed prefix. No new
dependencies. This does not change the normal assistant tools or UI design.
The separately merged [Windows App Guide](WINDOWS_APP_GUIDE.md) uses semantic
Windows controls and explicit owner selection; prefer that for supported apps.
Live Assist is a complementary visual path for controls without accessible
labels. It does not change the App Guide or automatically invoke its controls.

| Public Skydive capability | MAX scope |
| --- | --- |
| Screen-aware guidance | Transient primary-screen PNG to verified-local vision model only |
| Desktop actions | Single approved click or printable single-line typing, both bound to a fresh frame |
| Live task feedback | Existing assistant tool-step callback; final response is not proof of success |
| Human intervention | Denial latches for the remainder of the turn; existing input corner failsafe |
| Continuous audiovisual stream, annotations, independent cursor, barge-in | Future milestones; not implemented here |
| Model speed improvements | Not replicated or benchmarked |

## Try it after review and merge

1. Run the existing MAX Windows orb with a genuinely local, vision-capable
   model configured (`MAX_TRIAL_VISION=yes`, reviewed local inference destination).
2. Type `/live Show me where to change the theme in this app`, or
   `/live Click the settings button`. The owner may deny any observation/action.
3. Return to the intended window after reviewing approvals. MAX will refuse if
   the foreground window, pixels, or dimensions differ from the observed frame.
   If the approval UI itself changes the screen or focus, stop and re-observe;
   do not work around the refusal by using unguarded PC input.
4. Confirm MAX reports input as unverified until it sees the resulting state.

The guard is intentionally conservative: animations, clocks, overlays, focus
changes, slow approvals, and DPI/multi-monitor differences may make actions
unavailable. Primary screen only. A small race remains between re-capture and
OS input; no claim of atomic OS actions or universal UI support. The existing
cursor corner failsafe applies to injected input. This is not a real-time video
mode or a complete safety classifier; do not use it for sensitive screens,
credentials, financial actions, sending messages, security changes, deletion,
or other consequential actions. Per-action approvals remain mandatory even
with `MAX_PC_CONTROL=full`. Screen recording is not saved by this code; the
local model provider must itself be configured not to retain inputs.

## Validation and next gates

- Deterministic tests cover frame expiration, mismatched pixels and windows,
  stale/replayed tokens, scaled coordinates, single-line typing, capture focus
  changes, approval classification, and cloud/host/model exclusion.
- Real Windows test: benign Notepad/Settings tasks, screen capture local-only,
  approval/denial and stop behavior, scaling and focus restoration. Verify no
  capture files, transcripts or secret egress. This remains an owner acceptance
  gate; tests should never inject input into the owner's real desktop.
- Next: robust window-scoped accessibility/visual capture, a click-through
  guidance overlay, a global stop/takeover control and bounded audio/visual
  streaming with backpressure, then benchmark capture-to-action latency and
  success rate. Keep native API/semantic UI actions preferred over raw pixels.
- Rollback: revert the milestone commit; no migration or external dependency.
