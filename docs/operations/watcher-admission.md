# Watcher admission and cancellation

**Scope.** This gate admits only callers of `WatcherGate`. There is no
automatic remediation, provider reauthentication, scheduler submission, or
fleet-wide process termination. The STOP switch also refuses the fabric
scheduler's execution claim and the automatic CI fix dispatch. Other launchers
are outside its control, so clients must not display it as fleet-wide. See
[Emergency STOP](management-console.md#emergency-stop).

Migration 0070 stores the switch, generation, transition receipts, attempt
records, and unresolved escalations. It installs no active policies. All
changes to a live deployment remain separate operator actions.

## Operator API

An authenticated viewer or operator can read `GET /api/v1/watchers/stop`.
A `stop_reader` key can call that route only, and gets `stopped` and
`generation`; see [Host stop gate](management-console.md#host-stop-gate).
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
a GitHub tracker requires separate integration. No automatic external
notifications are sent. Migration 0077 records the owner and generation for
[explicit pause release](management-console.md#releasing-a-single-pause).

## Supervised actions

For a cancellation-safe adapter, call `watcher_runner.supervise` with a dedicated
gate connection, a stable operation ID, a nonblocking reader of the trusted local
policy and the runtime's approved operation. The operation receives the exact
envelope and attempt ID. It must release its resources on task cancellation and
return a bounded `Outcome`. Use a separate connection for any action I/O.

The supervisor checks the approved class and generation before dispatch, every
250 ms during work and after completion. A check has a one-second timeout.
Revocation, an unreadable policy or an unavailable gate cancels pending work.
Work still running at the end of its rolling window is cancelled too and settles
as `expired`. If the approval's own schedule closes first, it settles as revoked.
`expired` and `unverified` count as failures, so two equal ones in a row pause the
target even if the cause was the policy source or the gate.
Cleanup finishes before settlement. Cancellation and revocation still consume the
reservation and appear as interruptions in the digest. They do not count as
repeated target failures, and they do not reset a streak of equal failures. Only
the supervisor records an interruption: an operation that returns one, or cancels
itself, settles as an error. A caller cancelled during settlement waits for the
receipt. A second cancellation abandons it. An uncertain settlement requires operator reconciliation.

This boundary does not undo a completed external action. Do not register detached
processes, blocking callbacks or remote jobs without a verified cancellation path.
No adapter is registered by default.
