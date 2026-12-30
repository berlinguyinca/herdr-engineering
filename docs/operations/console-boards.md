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
atomic cross-service transaction. Watcher health, per-account quotas and
remediation actions require separate integrations.

Session freshness uses retained session reports. A command receipt cannot
refresh the reported state. If compaction removed the last report, the state
stays unconfirmed until another report arrives. The coordination section's
`lineage_status` indicates whether the caller-visible Pi handoff history is
available, truncated or unavailable. A missing link is inconclusive.
