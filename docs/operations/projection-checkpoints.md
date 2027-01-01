# Projection checkpoints and coordinated releases

Use the installed `~/.local/bin/herdr-deploy` entry point for production releases.
It selects a committed source revision and holds deployment ownership through
build, preparation, service replacement, verification and any rollback. Another
owner cannot begin a competing rollout. Legacy routing shims fail closed when the
canonical launcher is unavailable; they retain their original bodies and backups.
Use an explicit commit or branch when calling from outside the source checkout.
An intentional deployment to a divergent revision requires `--allow-divergent`.

The target image prepares its projection checkpoint while the previous web
release still serves. Preparation uses the selected fleet configuration, applies
additive migrations, builds the journal-position index concurrently, and publishes
only a capsule that passes checksum and detached restore validation. Failure
aborts before changing host files or services. The protected attempt directory
contains the prewarm log and deployment receipt; do not publish its raw contents.

For an explicit preparation inside the control-plane network:

```sh
herdr-eng control-plane checkpoint --fleet-config /etc/herdr/fleet/fleet-config.yaml
```

Supply `--migrations PATH` when migrations are mounted elsewhere. The command
returns nonzero when preparation or publication fails. JSON output contains only
sanitized errors, counts and recovery timings. A successful ordinary legacy
replay does not count as a published projection checkpoint.

### Checkpoint retention

A checkpoint identity is the projection schema version, the policy fingerprint and the capsule format version.
Each publication prunes the table:

- the publishing identity keeps its newest 4;
- every other identity keeps only its newest 1, while that is younger than 48 hours
  (`FOREIGN_CHECKPOINT_TTL_SECONDS`), and only the 2 most recently published other identities are kept.

So a candidate built before a switch survives the serving release's publications, and the previous release's
checkpoint survives the switch for a rollback. Age counts from publication, and pruning happens at the next
publication, so an idle system removes an expired row later. The change log (`projection_event_changes`) is kept
from the oldest surviving frontier, so it grows for as long as another identity's checkpoint is kept.

A kept checkpoint is still subject to the recovery checks: a tail above `hard_tail_rows`, a structural history
mutation or a non-append inspector change (an inspector archive pass deletes inspector rows) rejects it, and that
release then needs a complete replay.

**Upgrading from a release without this rule:** it still keeps only the newest 4 rows over all identities, so it
deletes a candidate's checkpoint after about four of its own publications. The two-step job
(`--checkpoint-only --allow-full-replay`, then a regular deploy) does not work from such a release. Use one regular
deploy instead:

```sh
herdr-deploy --ref REF --allow-full-replay --checkpoint-memory 48g --checkpoint-timeout SECONDS
```

Choose `SECONDS` above 6 hours: the last live replay of 40.8M rows took 20,916 s, against the 21,600 s default.
In such a deploy the replay holds the publisher lock and the switch follows directly.

### Bounded streams

The capsule holds `repo.events`, and three streams once grew past the 1 GiB decoded section limit
(`projection checkpoint section exceeds the decoded byte limit`, 2026-12-05 on). All are bounded now, in memory
and in every exported capsule, whatever the journal holds:

- `scheduler_observation`: the newest 500 events per host. Readers use only the latest observation, and telemetry
  keeps 500 samples per host, so derived state is identical. The web sweep also deletes the older durable rows
  (`DurableEventSink.prune_scheduler_observations`); the type is in `RETENTION_TYPES`, so that does not force a full replay.
- `token_usage`: events older than `control_plane.llm_proxy.raw_retention_days` are left out, even when the journal rows
  are not swept yet. The prewarm, the worker refresh and the web host all read the key from the central
  `fleet-config.yaml` (`deploy.sh` mounts it at `/etc/herdr/fleet`), not from `deploy/control-plane/config.yaml`, which is
  only the sample. Production sets 4 days: hourly rollups do not exist yet, and 14 days at ~62k requests a day is ~1 GB.
- Agent lifecycle kinds `context.metric`, `tool.started`, `tool.ended` and `tool.failed` (about 770k events in the
  journal, in streams of any entity type): the same `raw_retention_days` window, in memory, in the capsule and in the web
  sweep. Per stream, the newest 500 events (`agent_ops._ENVELOPE_TAIL`, counted by position whatever their kind) are
  never touched, because the Agent Operations projection reads them in full. Older than that, an expired event of these
  kinds is dropped unless `carry_forward` picks it as the newest context or state of its key, so agents, tasks,
  context and drift signals are identical (one exception: in a stream longer than about 5,500 events, dropping history can bring an older kept `session.*`, `model.*` or `room.*` event into `carry_forward`'s 5,000-event scan, which then shows that key's real last-known value). What shrinks is `/events` and replay history and `counts.events`: past the
  window a stream keeps at most 500 + the carried events of these kinds. `session.*` and every other kind are kept.
  The durable rows are not pruned (they share entity types with kinds kept forever), so a restart reloads and re-trims them.

### Prewarm versus the worker's refresh

The running `herdr-cp-worker` refreshes the checkpoint every ~5 minutes and holds
the materializer advisory lock for most of each cycle (measured ~85%). A prewarm
that tried the lock once therefore usually failed with
`another projection checkpoint materializer is active`. The deploy now handles it
two ways:

- Default: the prewarm waits for the lock. `herdr-eng control-plane checkpoint
  --lock-wait SECONDS` polls the lock (every 250 ms) until it is free or the time
  is up, then fails with the same reason. `deploy.sh --checkpoint-lock-wait SECONDS`
  (default 420, longer than one refresh cycle) passes it through. Nothing is
  stopped; the worker simply finds the lock taken for one cycle, logs a warning and
  tries again 5 minutes later. Without `--lock-wait` (worker, web) behaviour is
  unchanged: fail immediately.
- Opt-in `deploy.sh --pause-worker`: stops `herdr-cp-worker` (`docker stop -t 60`)
  before the prewarm and starts it again right after it, on success, failure or
  interrupt (the exit trap). Its other jobs (artifacts, collab bridge) idle for that
  time. A worker that is not running is left alone. The following service
  recreation replaces the worker container anyway.

### Complete replay memory and progress

When no stored checkpoint is compatible (any change to `control_plane/*.py` changes the code
fingerprint), the prewarm replays the whole `fabric_events` journal. It used to read every row into one
Python list: on 2026-11-30 a 21.6M-row journal (97% `inspector` detail rows) grew the prewarm to 139 GiB
in 2.5 h without finishing. `control_plane/projection_replay.py` now streams it inside the repeatable-read
snapshot (output is the same capsule; `tests/control_plane/test_projection_streaming_replay.py` compares it
with the list-based algorithm):

- one pass in position order feeds the source ledger row by row and keeps only non-inspector rows;
- inspector rows are never held: a key-only pass stores 28 bytes per row, then rows are fetched in batches
  of 5000 in replay order and hydrated into a bounded store.

The stored inspector snapshot is used exactly as on the list-based path, because it is the only copy of the
inspector rows that `inspector_archive` / `fabric_compaction` moved out of `fabric_events`. When
`inspector_snapshots` is on and the snapshot covers the live rows up to its watermark plus the archived count,
the replay loads it and hydrates only the rows above the watermark. If the snapshot is absent, stale or
unreadable it falls back to a fresh store fed from the live journal plus `fabric_events_archive`, so no archived
row is dropped (an earlier revision of this change skipped the snapshot and did lose them; the equality test
`test_archived_inspector_rows_are_not_lost_when_the_snapshot_covers_them` covers it).

#### The prewarm and the snapshot

`refresh_checkpoint` (the prewarm, the worker's compaction and archive publishers, `ProjectionRefresh`) takes
`inspector_snapshots`, off by default; `cli.py` passes `control_plane.inspector_snapshots.enabled`, the switch the web host
already honours. With it on, a complete replay with a usable stored snapshot hydrates only the rows above its watermark
instead of every inspector row. The capsule is the one a snapshot-free replay publishes. The snapshot is used only when all
of these hold; otherwise every row is hydrated from the journal plus the archive:

- the live rows at or below the watermark plus the archived count equal the snapshot's event count;
- the snapshot version, limits, roles (`reasoning_role`, `sensitive_role`), `store_reasoning`, redaction rules and
  `FOLD_VERSION` match the store being built;
- the snapshot row and body agree and the delta orders after the snapshot's cursor;
- the result cannot depend on the clock (`InspectorStore.clock_sensitive()` is empty after loading and after the delta): no
  session was evicted for the session cap or total bytes, and no event is older than the shortest retention in force
  (24 h by default). Retention and those evictions are relative to the clock of the pass that folds, so a snapshot loaded
  later would differ from a replay run then. A log older than the retention window therefore always takes the full hydrate.

`FOLD_VERSION` (in `inspector.py`) is bumped by hand when a change alters what hydrating stored rows produces.
`tests/control_plane/test_inspector_fold_version.py` pins a digest of the fold code (`inspector.py`, `redact.py`,
`events.V2_COLUMNS` and the row-to-event functions of `bridge.py`) and fails, naming the constant, when it moves: bump
`FOLD_VERSION` if the output changed, then update the pinned digest. A bump makes every older snapshot unusable (one full
hydrate, then the worker rewrites it). No prewarm timing has been measured for this change; read it from the production
prewarm log (`checkpoint replay phase=inspector hydrate rows=`).

Ordering matches the old path: global preference rows are sorted by (ingest time, sequence, event id, actor id),
and inspector rows are fed in per-session streams in order of first appearance. Two residual differences, both
only for rows that tie completely on the old sort keys: the streamed lookup identifies a row by (sequence,
event id) as the snapshot writer always did, so two actors sharing both are not told apart; and within one
session, rows with the same fabric sequence but different ingest times order by event id, not by ingest time.

Resident memory is the retained non-inspector rows (about 2% of the journal), 28 B per inspector row
(about 0.6 GB at 21.6M rows) and one batch. It is bounded by those, not independent of table size. The
journal is scanned three times. `checkpoint-prewarm.log` shows `checkpoint replay phase=... rows=N elapsed_s=
rss_mb=` every 500,000 rows or 30 s.

### Prewarm limits in deploy.sh

The prewarm container runs with `--init`, `--memory` (and equal `--memory-swap`) and a wall-clock limit:
`deploy.sh --checkpoint-memory LIMIT` (default `8g`) and `--checkpoint-timeout SECONDS` (default 21600, 6 h: the measured full replay of 24.4M rows is ~9,700 s after this change, 11,157 s before; 2x headroom for growth).

Deploy prewarm requires a verified checkpoint for the candidate projection schema and policy. The candidate checks its
recovery plan in PostgreSQL before applying migrations. If no candidate can be used, deploy reports
`schema_rebuild_required`. Run `deploy.sh --ref REF --checkpoint-only --allow-full-replay` as a separate
job to build the candidate checkpoint while the current release serves. The job stops after prewarm and records
`checkpoint_ready` on success. Retry the regular deploy after that receipt. The deploy checks PostgreSQL again for the
candidate's actual checkpoint. This two-step job does not work while the serving release predates the per-identity
retention (see "Checkpoint retention" above). Pass `--allow-full-replay` on a regular deploy only to explicitly allow its prewarm to
rebuild from the journal. Older targets without the compatibility check require this override. The dedicated job
(`--checkpoint-only --allow-full-replay`) defaults to `48g` because the 81 GB Bender rehearsal
hit the 4 GiB limit during journal replay and exceeded 31 GiB on a larger run. Regular deploys
use `8g` by default. Set `--checkpoint-memory` explicitly to match the host and measured workload.

The limit is enforced by polling the backgrounded `docker run` (bash defers signals while waiting on a
foreground child, so `timeout` could not stop it), then `docker kill`. Exceeding either limit takes the
normal `prewarm_failed` path: the worker is resumed and no host file or service changes. An interrupt
(INT/TERM/HUP) of deploy.sh also kills the named prewarm container and waits for its client. The container is
started without `--rm` so deploy.sh can read `docker inspect` `State.OOMKilled` before it removes it; a prewarm
that exits 137 or is reported OOMKilled prints a message naming `--checkpoint-memory`. A non-zero exit always
`docker kill`s the container by name before the name is cleared. `tests/test_deploy_coordination.py` runs
these paths against real docker (`test_real_docker_*`); they skip where docker or `python:3.13-slim` is missing,
which includes the Woodpecker exec agents (no docker there), so CI only runs the stubbed variants.

When a stored candidate is rejected, the server log line
`projection checkpoint candidate rejected: CheckpointInvalid: <reason>` carries
the validation reason (at most 200 printable characters; only our own
`CheckpointInvalid` messages).

`herdr-eng control-plane checkpoint` prints `reason` for a `CheckpointInvalid` at any
stage, and for any other `ValueError` only once the database connection is open
(stages `migration`, `index_preparation`, `materialization`). That text is redacted
(anything URL-shaped, such as a DSN, becomes `<url>`) and cut at 500 characters. A
`ValueError` at the `configuration` or `database_connection` stage, and any other
exception type, prints only its name and stage, because a malformed DSN can be
quoted in the message without a `://`. The worker's refresh warning and the
`projection restore rejected; complete replay required` warning carry the redacted
text.

### Choosing checkpoint publication

Set `sections.control_plane.values.checkpoint_publisher` to `worker` (the default)
or `job`. Restart the worker after changing this value. The default retains
the existing refresh thread. Job mode requires `pg_dsn` and schedules a separate
short-lived Python process immediately and 300 seconds after each completed
pass. The parent stays available for worker duties. A current frontier skips
republication. The child also owns the currency check and exits after a pass,
returning its replay heap to the operating system. Connection settings travel
on a private pipe. Only outcome, child PID and frontier can return.

This is the W2 fallback for #1056 and #1057. The serving repository discards
private replay state and compacts streams after startup. Capturing that copy
would omit history. The job uses the original writer fence, repeatable-read
snapshot and detached validation. Compaction and archive publication use the
same process boundary when configured. Single-pass workers start no periodic
publisher. Explicit prewarming and schema migrations are unchanged.

Verify the child publication log and advancing worker heartbeat before relying
on the new mode. Check the frontier under concurrent writes. To roll back,
select `worker` and restart. The job still needs room for the peak of a full
replay. Measure peak memory before changing resource limits.

A database advisory lock excludes overlapping materializers. Web startup
reads checkpoints and never creates the recovery schema or index. A missing,
incompatible or damaged capsule falls back to retained history; previously
shipped recovery optimizations remain available until a compatible capsule is
prepared. Code and policy fingerprints bind capsules to their reducer code,
inspector limits/redaction settings and host-alias policy.

A bundled compatibility manifest can name a previously verified producer for a
reviewed operational-only patch. Its policy is itself fingerprinted, and aliases
activate only for the exact declared current build. Policy, format, checksum,
frontier and domain validation still apply. Any Python or compatibility-policy
change disables those aliases until explicitly reviewed. Do not regenerate this
binding for reducer changes: let preparation replay retained history instead.

Compaction and inspector archiving leave the legacy cache untouched.
Keep the last valid legacy cache for fallback. For each job,
either `rebuild_checkpoint` or `publish_projection_checkpoint` enables one
post-drain projection publication. Disable both to rely on periodic refresh.


Fabric compaction deletes interior `service` observation rows (archiving them
first). Those deletes do not invalidate a checkpoint: the loader rebuilds each
affected service stream from its surviving rows, which gives the same projection
as a complete replay because compaction keeps every row that changes a service's
latest state. The change log records no event type, so every `service` delete is
treated this way; deletes of other entity types (outside the retention types),
updates and truncates still require a complete replay. The rebuilt streams count
against the incremental stream budget; if many compacted services exceed it, the
rejection reason names the budget and recovery falls back to a complete replay.

The budgets count rows and are set in the central fleet YAML (never environment
variables):

```yaml
control_plane:
  projection_checkpoint:
    max_tail_rows: 100000    # change-log rows since the checkpoint
    max_dirty_rows: 600000   # rows re-read from streams that cannot fold incrementally
    hard_dirty_rows: 2000000 # above this a complete replay is cheaper; default max(2000000, max_dirty_rows)
    hard_tail_rows: 500000   # a stale checkpoint tolerated up to this many change-log rows; default max(500000, max_tail_rows)
```

Values must be positive integers (`hard_dirty_rows` >= `max_dirty_rows`, `hard_tail_rows` >= `max_tail_rows`); anything
else stops startup with an error naming the key. Between `max_dirty_rows` and
`hard_dirty_rows` recovery logs a warning (`over the dirty budget; refolding ...`)
and still recovers from the checkpoint, re-reading only the dirty streams. Above
`hard_dirty_rows` the checkpoint is rejected with `dirty rows <actual> > hard cap
<configured>` and the top five entity types by row count, and recovery falls back
to a complete replay.

A tail between `max_tail_rows` and `hard_tail_rows` (a slightly stale checkpoint) is not
rejected: recovery logs `over the tail budget; folding the tail incrementally ...` with
the tail size, frontier, position and per-type row counts by operation, then folds it. Above
`hard_tail_rows` the rejection names `tail rows > hard cap <n>` with the same per-type
counts. Every other rejection (structural mutation, inspector non-append, legacy
coverage) logs its full reason, including the operation and type counts, and a complete
replay remains the fallback. Rejection reasons are no longer cut at 200 characters
(bound: 2000).

What folds without re-reading the stream (it does not count against the dirty
budgets): `token_usage` and `resource_usage` streams, whose checkpointed rows are
kept verbatim and rebuilt into the usage projections on every restore. Inserts
are appended and retention deletes removed by `(event_id, actor)`, so the result
equals a complete replay. `service` and `session` keep their append path above.
Everything else is refolded from its full stream: `host`, `artifact` and historical catalog records
(ordered reducers over partial fields), `inspector` mutations that are not appends,
`host_metrics`, CI kinds (`ci_report`, `ci_observation`, `ci_telemetry`,
`ci_logtests`; `_trim_ci_history` evicts across streams, so appending is not
provably equal), and every other type. A foldable stream whose change log and
table disagree is refolded too. Each recovery logs `path=` (`checkpoint_plus_tail`
or `complete_replay`), `rows_scanned`, `refolded_rows`, `folded_streams` and
`elapsed_ms`; the checkpoint refresh thread runs the same path and publishes its
result, so the published checkpoint advances without a complete replay.

While compaction drains a large backlog, one pass can touch thousands of streams
and exceed that budget, so an older checkpoint is rejected and web boot replays
everything. When compaction is enabled and applies changes, its default
`rebuild_checkpoint: true` publishes a fresh projection after a drain.
Explicit `publish_projection_checkpoint: true` requests the same publication
even if the rebuild flag is off. Configure `control_plane.pg_dsn` so the worker
can open the publisher connection. It uses the same publish path as
`herdr-eng control-plane checkpoint` and waits up to
`projection_lock_wait_seconds` (default 60) for the materializer lock the
refresh thread holds. The compaction advisory lock is released before the
publish starts, so the two locks are never held together. A busy lock or failed
publish logs a warning (`projection checkpoint ... deferred`), never fails the
compaction pass, and is retried on every later worker tick (not only the next
drained pass, which can be a day away): a retry tick does no compaction work,
keeps the same short lock wait, and clears the pending flag only once a
checkpoint is actually published. It needs
`control_plane.pg_dsn` (the same key the refresh thread uses). The budget and
validity guards are unchanged.

Ordinary append-only inspector updates advance the private owner capsule only
when their replay order follows its captured boundary. Service and session
updates fold into the saved event projection only when every new server-ingest
clock follows that stream's captured maximum. Otherwise recovery reconstructs
the authoritative affected stream or falls back to full replay. These local
ordering checks are not the global watermark: the commit-fenced database
position remains the authority for which mutations belong after a checkpoint.
Operator host-policy revisions and inspector preference history have explicit
ownership, so compact history cannot discard their effects.

`GET /api/v1/health` reports `recovery.mode`, `frontier`, `tail_events`,
`event_rows_scanned` and `elapsed_ms` when the projection path is used. A fallback
includes a reason. Check the protected prewarm log and server log for the failed
phase before retrying. Writer-fence waits are bounded; failure releases the
connection and its session locks. Corrupt checkpoint rows can be ignored safely;
never delete raw journal rows to make recovery pass.

Only service and session histories are compacted in process memory. Complete
host history remains in memory because its operator-policy ordering matters and
its measured payload is small (about 1.9 MB in the release dataset).
Complete retained history remains in PostgreSQL and backs the history APIs and
explicit full exports. Checkpoint publication prunes checkpoint/change metadata,
not raw events. Existing archive/retention jobs retain their separate policies.
Private inspector, host-metric, identity, deployment and collaboration data stays
outside the public activity feed and raw public history endpoints. Earlier private snapshots remain excluded from public history.

The service catalog opts in with `view=catalog`; the legacy full-list endpoint
keeps its response shape. Catalog cursors bind a bounded snapshot to its query.
Expired snapshots return a restartable 409. Counts and facets cover the whole
scope independently of the loaded page. The UI keeps its last successful rows
while refreshing and shows progress without inventing a completion percentage.
