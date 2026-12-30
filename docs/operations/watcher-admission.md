# Watcher admission and cancellation

**Scope.** This gate controls only callers of `WatcherGate`. There is no
automatic remediation, provider reauthentication, scheduler submission, or
fleet-wide process termination in this change. Unconnected launchers are
outside its control. Clients must display this as watcher admission only.

Migration 0070 stores the switch, generation, transition receipts, attempt
records, and unresolved escalations. It installs no active policies. All
changes to a live deployment remain separate operator actions.

## Operator API

An authenticated viewer or operator can read `GET /api/v1/watchers/stop`.
An operator sends `{"stopped":true}` to `POST /api/v1/watchers/stop` to
invalidate every outstanding watcher permission. A release requires the
operator identified by `sections.control_plane.values.watcher_stop_owner`
in fleet configuration. Use the existing operator principal ID (the
`key:` prefix and the first 12 hexadecimal digits of the API key's SHA-256
digest). Never put the raw API key in this setting. Without an owner,
release is disabled.

To release, read the state and post `{"stopped":false,"generation":1}` with
the exact observed generation. HTTP 409 requires a fresh read and review.
Release cannot revive a previous reservation. A `WatcherAdmissionChanged`
event on the existing event stream tells clients to reload the switch.

## Integration boundary

Only trusted code may build an envelope from operator policy. A watcher
must have a stable target, stable agent identity, an explicit permitted
action, a class that covers the service and project, a cost estimate, and
a positive rolling cap. Missing authority or storage failure means no run.
Do not accept a client-supplied policy or attempt count.

1. Reserve an operation ID on a dedicated database connection outside
   any existing transaction. Each approved reservation consumes an attempt
   and its full estimated cost before work can begin. Never dispatch twice
   on retries or after an ambiguous transport result.
2. Reload the current approved envelope from the trusted policy source. Recheck `current(attempt_id, rule)` before dispatch and during execution.
   A false result requires cancellation by the owning runtime. The switch
   cannot interrupt a blocking external call on its own.
3. Settle each attempt once with `finish`. Supply only bounded diagnostic
   codes, never raw logs. Two consecutive identical failures or a request
   beyond the rolling limit opens a single escalation for that target.
   A pending escalation prevents further admission.

Each escalation adds one decision to the operator inbox in the same
transaction. Resolving that decision does not resume the target. Delivery to
a GitHub tracker and release of a resolved escalation require separate
integration. No automatic external notifications are sent.
