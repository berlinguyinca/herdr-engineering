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

## Verify a placement preview

On Scheduling, check the admission status and enter a request ID, family,
CPU count and memory. Select **Preview automatic placement**. A proposed
host is a simulation. If no host qualifies, read the rejection codes before
changing the request. Editing an input clears the result. Neither outcome
submits a request or starts a process. Confirm that preview IDs do not
appear in the queue or history.

The admission flag gates HTTP reservations and their execution claims.
The placement preview remains available when admission is disabled.
The adapter registry has a reservation step, but the production server
does not construct that registry for every launch. Collaboration spawns
use their own slots and throttles. A task claim, an assistant runtime
claim, or a host heartbeat does not prove a scheduler reservation.
Keep automatic native placement deferred until the operator accepts
the launch and recovery coverage tracked in [#290](https://github.com/berlinguyinca/herdr-engineering/issues/290).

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
reservation the same alias as the cluster `id` to see both together. A cluster `id`
may have 64 characters but a reservation alias only 32, so keep the `id` of a
cluster you want to reserve to 32 or fewer.

| Status | Meaning |
| --- | --- |
| `fresh` | The cluster answered. A zero means nothing is free |
| `stale` | The last read failed. The previous answer is shown with its time, for up to 15 minutes |
| `unavailable` | No answer in the last 15 minutes. Free capacity is unknown |
| `not_configured` | There is a reservation or an open hold but no cluster to read |

- A node in several partitions counts once in the cluster total.
- Only responding `idle`, `mixed` and `planned` nodes in an open partition count.
- A node planned for a queued job (`mixed-`, `idle-`, `planned`) counts, and the page says how
  many there are. Their idle CPUs may be taken soon.
- GPUs on a node with allocated CPUs are listed as unconfirmed, because `sinfo`
  does not say which are in use.
- Memory is what the node's operating system reports as free, capped at the size
  Slurm has for the node. Slurm may still have promised part of it to a job.
- Removing a cluster from the reservations does not release its holds. They are shown
  as **Still held** (`unreserved_holds` in the API) and count towards the global job
  limit until they are released.
- Rows that cannot be read are left out and counted. If no usable node can be
  confirmed because of them, the read counts as failed.

`GET /api/v1/scheduler/capacity/report` serves viewers and operators. It never
returns login hosts or node names, and it never submits, holds or releases anything.
If the reservation storage is down, observed capacity is still returned.

## Pipeline session accounting

Migration 0079 adds the session ledger for the nightly pipeline and 0080 links a
session to its capacity hold. It only records: nothing here starts, reserves,
releases, stops, merges or reverts anything, and there is no web write route.

A trusted local caller records one receipt per call, a single JSON object on stdin
of at most 64 KiB:

```bash
herdr-eng pipeline record <<'JSON'
{"type": "start", "session_id": "worker-1", "run_id": "night-1", "agent_id": "agent-7",
 "role": "reviewer", "pool": "review", "cluster": "compute", "host": "node-2",
 "job_id": "123_5", "repository": "org/app", "issue": 42, "task_type": "bug",
 "reservation": "hold-1", "started_at": "2026-11-01T06:00:00+00:00"}
JSON
herdr-eng pipeline record <<'JSON'
{"type": "event", "session_id": "worker-1", "event_id": "usage-1", "kind": "usage",
 "at": "2026-11-01T07:00:00+00:00", "provider": "claude", "tokens": 1200}
JSON
```

`--fleet-config PATH` names the fleet file whose `control_plane.pg_dsn` is the
database. Times are ISO 8601 with a UTC offset. Fields that may be empty can be
left out. Unknown or repeated keys are refused.

| Kind | Extra fields |
| --- | --- |
| `claim`, `heartbeat_lost`, `respawn`, `merge`, `revert` | none |
| `usage` | `provider`, `tokens` |
| `proof_posted` | `artifact_ref` |
| `verdict` | `verdict`: `PASS` or `FAIL` |
| `reap` | `cause` |
| `end` | `state`: `completed`, `cancelled` or `failed`; `failed` also needs `cause` |

| Exit | Answer | Meaning |
| --- | --- | --- |
| 0 | `{"ok": true, "recorded": true}` | Recorded |
| 0 | `{"ok": true, "recorded": false}` | Identical replay, nothing changed |
| 1 | `{"ok": false, "error": ...}` | Storage missing, unreachable or not migrated. Retry the same input |
| 2 | `{"ok": false, "error": ...}` | Invalid input. A wrong command line also exits 2, without JSON |
| 3 | `{"ok": false, "error": ...}` | Contradicts what is recorded |

The code behind it is `pipeline_accounting.start` and `pipeline_accounting.record`,
each on one independent database connection.

- A session holds its agent, role, pool, cluster and job, room, Herdr session,
  worktree reference, branch, repository, issue and task. References are short
  identifiers. Paths, addresses, URLs and credentials are refused.
- `reservation` is optional: the operation name of a capacity hold. It needs a
  cluster, and the hold must exist for that cluster. A released hold is still
  accepted, so late receipts work.
- Repeating an identical receipt returns `False` and changes nothing. The same
  receipt with other details raises `Conflict`.
- After a session ends, only verdicts, one merge and one revert are accepted, plus
  late receipts for activity that happened before the end.
- `for_issue` lists the sessions of an issue. `history` returns one session with
  its receipts in the order they happened.

`GET /api/v1/scheduler/accounting` returns the aggregates to operators:

| Field | Meaning |
| --- | --- |
| `live` | Sessions with no recorded end |
| `reverts` | Merges of the last 7 days and how many of those were reverted |
| `judges` | Verdicts and FAIL rate by task type over 28 days |
| `failures` | Reaps and failed ends by cause and Pacific week over 12 weeks |
| `claude_nights` | Recorded Claude tokens for the last 7 nights, noon to noon Pacific |

A rate of `null` means nothing was observed. A night missing from `claude_nights`
has no usage receipt, which is different from a night with 0 tokens.
