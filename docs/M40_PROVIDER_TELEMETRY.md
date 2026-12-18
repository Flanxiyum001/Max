# Provider-attempt telemetry (issue #40, incremental implementation)

Set `MAX_ROUTE_STATS=on` before launching MAX. The existing authenticated
`GET /api/route-stats` response retains its turn counters, and now includes
`provider_attempts` per configured provider/model/task kind/inference locality.
Plain tool-free completion (e.g. calls) is tracked under `direct`. MAX determines
inference locality from the reviewed destination, not the endpoint host.

- A provider attempt is an invocation of the existing one-route gateway;
  denied attempts do not contact the provider. Multi-step turns can have
  several attempts; their usage and latency are not turn counts.
- Each input/output total has a reporting sample count. Missing usage remains
  null rather than zero. The USD estimate sums only known estimates at the
  configured prices and is not a bill, charge guarantee, or total spend.
- Monotonic end-to-end timing and delivered first text delta timing (streaming
  only) use the most recent 200 samples. This includes application/transport
  overhead, not just provider inference. No fabricated first-audio metric.
- Clear/reset discards pre-clear in-flight measurements. No prompts, answers,
  request IDs, tool arguments, raw errors, endpoints, or API keys are retained
  in the telemetry. Error classes are fixed, not derived from arbitrary text.
  Telemetry remains in memory, off by default, and capped at 64 routes.

This path does not have trusted catalogue bindings for a fully qualified route ID
or catalogue revision; it cannot infer them from model responses. The observed
wrapper does not change provider selection, admission, tool execution, fallback,
or billing. No shadow calls, extra provider requests, autonomous route changes,
persistence, or remote export added. Shadow comparison, global budgets and
catalogue-level telemetry remain future work. Real billing/latency and device
acceptance still require owner-approved live trials.

Rollback: unset MAX_ROUTE_STATS and restart MAX, or revert this PR. No migrations.
