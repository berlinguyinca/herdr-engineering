# Scheduler dashboard

The existing Scheduling page now exposes the scheduler policy API, queued
requests, and recent placement records. Host status and decision records refresh
while the page is visible. Preview and policy drafts remain intact when focus
moves away and new telemetry arrives.

## Policy changes

Choose a host, review its captured policy revision, choose a placement policy,
and explicitly confirm before saving. An automatic-mode override on a Mac shows
a warning and requires renewed confirmation. Policy modes govern future scheduler
placements; other launch paths have independent controls. Existing agents continue.
The backend still requires operator authorization and same-origin browser writes.

A newer policy revision blocks submission of the stale draft. Reload policy
explicitly to discard the draft, fetch the latest revision, and confirm again.
Failures retain the draft; navigating away cancels outstanding UI requests and
prevents their late responses from replacing another view. A submitted server
mutation is not rolled back by navigating away.

Mode-only edits preserve omitted allow/deny tag restrictions inside the admission
transaction, including after another coordinator refreshes policy. An explicit
empty list still clears that restriction through the API.
The editor captures and resends the existing restrictions with its revision;
it stays read-only when an older backend omits the restriction lists. This also
protects a confirmed draft if the server is rolled back before submission.

## Queue and history

The queue shows current queued state, with a visible truncation count when the
result is bounded. Recent placement records show up to 200 requests, newest first,
using the immutable request timestamp so retry does not make old work appear new.
Expand an explanation for per-host rejection codes, scores, and recorded CPU/RAM
headroom. Decision time is separate from request time; those figures are snapshots,
not current utilization. Launch claims are not presented as running processes.

History uses a server-side allowlist. Lease tokens, raw request snapshots,
checkpoint content, and arbitrary explanation/measurement fields are excluded.
The mounted view and existing theme/density tokens are reused; no new dashboard
service or runtime launch path is introduced.

## Verification

2026-11-04 scoped validation: **77 Python tests**, **50 Node/client/design-token
checks**, and **16 browser regressions** passed. The PostgreSQL/HTTP/browser
canary is included in the Python selection and also passed separately for the
final desktop/mobile capture. Changed Python files pass Ruff; JavaScript syntax
and `git diff --check` pass. Independent read-only review found one request-time
ordering issue, reproduced and fixed, then approved the scoped implementation.

- New backend regressions fail before the history/tag fixes, then pass afterward.
- Browser regressions cover blurred drafts surviving refresh, late reads versus
  saves, conflicts, errors/retries, failed reload, disposal, Mac warning/confirmation,
  keyboard explanation controls, hostile text, and mobile containment.
- The isolated canary uses real PostgreSQL, HTTP, and Chromium without intercepted
  API responses. It changes a seeded Linux host to disabled and back, checks a
  seeded Mac remains manual-only, verifies viewer denial and persisted tag rules,
  and reads the final policy through a fresh coordinator.
- This is not a live-fleet canary or production deployment. No native jobs are
  launched and the canary keeps admission disabled. Native placement/migration
  remain deferred under the reconciled scope in #290.

Reproduce the browser canary after installing the repository's declared development
dependencies and PostgreSQL tools:

```sh
python -m pytest -q tests/control_plane/test_scheduler_dashboard_canary.py
node --test --test-concurrency=1 tests/playwright/scheduler-dashboard.test.mjs
```

Rollback the UI increment by reverting its commit. Policy changes are durable;
restore an earlier mode through the API/UI with the current expected revision
rather than deleting receipts. Reverting UI code does not revert saved policy.

## Slurm reservations

Open **Scheduling → Slurm reservations** after migration 0074. This ledger
is separate from native agent placement. It starts with no clusters and zero
jobs. It never opens a shell, sends a job or grants access to a cluster.

1. Set the global concurrent job limit. Add each approved cluster under a
   short public alias. Use the same alias in the trusted planner. Never use
   a host address or credential.
2. Enter CPU cores, GPU count and memory in MiB. Select all day or 1–5 am
   Pacific. The night window follows local time across daylight saving changes.
3. Confirm and save. The next hold uses the current revision. A zero job,
   CPU or memory limit blocks new reservations globally or for that cluster.
   Zero GPUs still permits CPU-only work. Existing holds remain until released.
4. Use **Reload reservations** to discard a stale draft. A saved policy
   change records the authenticated principal, time and full before and
   after values. The operator response includes the last 20 changes.

The endpoint is `GET /api/v1/scheduler/capacity` for signed viewers and
operators. Only an operator can POST a full replacement with
`expected_revision` and `confirmed: true`. Behind a viewer-only proxy
the save is refused. To allow saves on an operator-only deployment, add
`POST /api/v1/scheduler/capacity` to the explicit proxy write allowlist.
Keep the upstream credentials on the server.

A trusted planner must call `cluster_reservations.reserve` before attempting a
submission, using a unique operation reference and one independent database
connection. Only a new successful hold permits a first attempt. After an
uncertain submission, reconcile the actual job before releasing its hold
or issuing another operation. Use `release` only after confirming the work
ended or never started. No external launcher is enabled by this change.

## Slurm capacity

Open **Scheduling → Slurm capacity** to compare what each cluster reports as free
with its reservation. The server runs one fixed `sinfo` command over SSH, at most
once a minute per cluster. It reads the clusters listed under
`personal_assistant.placement.slurm.clusters` with `assistant_use: true`. Give a
reservation the same alias as the cluster `id` to see both together.

| Status | Meaning |
| --- | --- |
| `fresh` | The cluster answered. A zero means nothing is free |
| `stale` | The last read failed. The previous answer is shown with its time, for up to 15 minutes |
| `unavailable` | No answer in the last 15 minutes. Free capacity is unknown |
| `not_configured` | There is a reservation but no cluster to read |

- A node in several partitions counts once in the cluster total.
- Only responding `idle`, `mixed` and `planned` nodes in an open partition count.
- A node planned for a queued job (`mixed-`, `idle-`, `planned`) counts, and the page says how
  many there are. Their idle CPUs may be taken soon.
- GPUs on a node with allocated CPUs are listed as unconfirmed, because `sinfo`
  does not say which are in use.
- Memory is what the node's operating system reports as free, capped at the size
  Slurm has for the node. Slurm may still have promised part of it to a job.
- Rows that cannot be read are left out and counted. If no usable node can be
  confirmed because of them, the read counts as failed.

`GET /api/v1/scheduler/capacity/report` serves viewers and operators. It never
returns login hosts or node names, and it never submits, holds or releases anything.
If the reservation storage is down, observed capacity is still returned.
