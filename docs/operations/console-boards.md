# Read-only console boards

A viewer or operator API key is required for `GET /api/v1/boards`. Queries
and caller-selected tenants are refused. This API runs on the authenticated
control plane. A mobile app should use an authorized gateway and must never
store an administrator credential.

The response contains `coordination`, `health` and `budget`. Each available
section reports `total` and `truncated`, with at most 100 rows in `items`.
Use the existing detail APIs for individual sessions and hosts. The response
does not include working directories, commands, prompts or the text of
handoffs. It does not authorize any action.

- Coordination shows the most recently updated sessions. `observed_seconds`
  is time since the first confirmed report, or null when the stream prefix is unavailable. The latest explicitly linked handoff has
  its own state. Sent, claimed, accepted and running are distinct.
- Health shows the latest host status and problem count. Missing reports,
  clocks ahead by more than five seconds, and nonterminal activity older
  than 15 minutes are unconfirmed. A stale report cannot establish a death.
- Project budgets use the planning cache and carry their own `as_of`.
  Missing prices or incomplete evidence give null estimates. A database
  outage can leave the budget section unavailable.

Use session, host and handoff events on the existing authenticated
`/api/v1/events/stream` as refresh hints. Fetch a new snapshot after a
reconnect. The sections are sampled separately. They do not form an
atomic cross-service transaction. Target health probes, per-account quotas and
remediation actions require separate integrations.

Session freshness uses retained session reports. A command receipt cannot
refresh the reported state. If compaction removed the last report, the state
stays unconfirmed until another report arrives. The coordination section's
`lineage_status` indicates whether the caller-visible Pi handoff history is
available, truncated or unavailable. A missing link is inconclusive.

## Watcher admission

The authenticated board includes `health.watchers`. Viewers see availability,
the stop state and control generation. Only operators can see target summaries.
A missing database or unavailable reader produces `available: false` and
`stopped: null`. Do not infer permission or service health from that response.

Each target includes the last recorded attempt limit, its rolling window in
seconds and the count in that window. Receipts written before migration 0076
have unknown limits. A separate agent cap, class suspension or spend ceiling
may prevent another attempt even when a target has room.

A trusted, in-process watcher passes the server broadcast callback as
`WatcherGate(conn, notify=server._broadcast)`. Refresh after an operator-only
`WatcherStatusChanged` hint or a `WatcherAdmissionChanged` stop event.
The hint contains no target or log content. Reconnects, out-of-process writers
and lost hints require a new snapshot. A settled attempt alone does not
establish that the host recovered.

## Attempt budgets

Operators receive `budget.watchers` in the board response. The status
endpoint calls the same data `run_budgets`. Both expose at most 100 recent
agent and target pairs, ordered by their most recent admission. Check
`truncated` before drawing fleet-wide conclusions. Viewer responses exclude
the agent details.

Each row carries the limit and window recorded on that pair's latest
attempt. `agent_attempts` includes that agent's other targets and
`target_attempts` includes other agents on the same target. Both count
interrupted attempts. Missing historical limits or an unreliable clock can
leave counts null. A recorded count below the limit cannot establish
current authority, policy validity or account quota.
