# Control-plane memory: design

Status: draft for operator confirmation. Date: 2026-12-05. Scope: the control-plane stack (web, worker, Postgres, deploy prewarm).
Code references are to `origin/main` at `a5d23896`.

## 1. Intent

The control plane is about to move onto a cluster head node that cannot get more RAM: 62 GiB, shared with the batch scheduler, network boot services and an LLM gateway. Today it runs on a host with 503 GiB and uses about 25 GiB. The operator's words: "make it more efficient so memory is not an issue anymore... there should be no large need for memory in the first place."

So this is not a tuning pass. The stack should be small by design, and stay small as telemetry keeps arriving.

## 2. Measured baseline (current host, 2026-12-05, read-only)

| item | measured |
|---|---|
| worker process | about 8.9 GiB RSS, 99.8% anonymous heap |
| web process | about 7.4 GiB RSS, 99.8% anonymous heap |
| Postgres container | about 8.5 GiB (`shared_buffers=8GB`, `maintenance_work_mem=1GB`; `deploy/control-plane/compose.yaml:68,74`) |
| deploy prewarm | 13 GiB peak on the last good run, 5.1 h full replay of 26.3M rows; an earlier run was OOM-killed at its 24 GiB cap (default at `deploy/control-plane/deploy.sh:146`) |
| memory limits | none on web, worker or Postgres (only the optional memory services have one, `compose.yaml:532,579`) |

Database: 100 GB in total.

| table | size | note |
|---|---|---|
| `fabric_events` | 61 GB (23 heap, 23 index, 15 toast) | 90% of rows and 94% of bytes are `inspector.*` |
| `recovery_checkpoint_rows` | 15 GB | legacy second copy of event rows |
| `fabric_events_archive` | 14 GB | cold but read: inspector snapshot rebuild (`inspector_snapshot.py`), on-demand history pages (`inspector_history.py`, see `inspector_archive.py:29-35`), and replay when no usable snapshot exists (`projection_replay.py:10-13`) |
| `wg_assertion` | 4.4 GB | derived from events, no retention |
| `recovery_checkpoint_covered` | 4.3 GB | legacy |

Three near-duplicate indexes on (actor id, event_id) on `fabric_events` cost 12.9 GB. Inflow is roughly 0.6 to 1.7M events/day and falling. Retention is not applied. `apply_retention` is never called outside tests and prunes in-memory state only, not the durable log (`retention.py:9-14`, `:53`); only `sweep_token_usage` runs (`api.py:1918-1930`). The two DB-side jobs, the inspector archive and the service compaction, default to `enabled: false, dry_run: true` (`inspector_archive.py:63-64`, `fabric_compaction.py:54-55`).

Why the heap is big (verified in code):

- Web builds a full in-memory `ControlPlaneRepo` at boot (`api.py:450-452`, `bridge.py:716`).
- Worker builds a second, throwaway full repo every 300 s just to republish the checkpoint (`projection_refresh.py:16`, `cli.py:6225`, `bridge.py:199-229`).
- Restore and publish hold several full copies at once: `copy.deepcopy` of the capsule state (`projection_checkpoint.py:187,230`), `import_state` stream copies, and a verify decode after encode (`projection_store.py:182-185`).
- The checkpoint is invalidated by almost every deploy, because the fingerprint hashes every `control_plane/*.py`, plus `cli.py`, `host_policy.py` and `llm_session_id.py` from the parent package and `fingerprint_policy()` from `projection_compatibility` (`code_fingerprint`, `projection_checkpoint.py:68-80`). With no matching capsule the prewarm has to full-replay.
- Appended events are never evicted for most entity types (`repo.py:2892+`). `_agent_identity_history` (`repo.py:223,675`) and `_collab_replay` (`repo.py:269`) grow without bound.

## 3. Goals

1. Whole stack (web, worker, Postgres) at about 3 to 4 GiB steady RSS.
2. A deploy adds at most 1 GiB and, in the normal case, does no full replay.
3. Database shrinks to roughly 10 to 15 GB.
4. Every container has a memory limit.
5. No behaviour is lost that the dashboard or the APIs rely on.

**Budget (Designer call).** Hard ceiling for the whole fabric stack is 8 GiB including a deploy: the container limits sum to at most 8 GiB. The 3 to 4 GiB steady target stays. Container limits are set from measured peak plus 30%, first in observe-only (report) mode for a week, then enforced. Limits come in two stages. W4a applies safety caps sized from today's measured peaks plus 30%: setting them takes hours, then they run observe-only for the week like every limit, and are enforced after it (they stop a runaway from taking the host, and may sum to more than 8 GiB). Budget-sized limits that sum to at most 8 GiB are enforced only after W2 and W3 have met their acceptance numbers and the observe-only week on the reduced processes shows the new peaks fit. The move to the cluster head is gated on W1 to W4 meeting their acceptance numbers, not on W4a alone.

Non-goals: moving to the cluster head (a separate follow-on design, a `fabric_host` role in the cluster's Ansible repo); changing the event-sourcing model for non-telemetry domain events.

Anti-goals: silently losing domain history; a migration that needs long downtime or cannot be rolled back; trading memory for a 5-hour deploy.

## 4. Design, as separable workstreams

Each workstream ships as its own PR and has its own acceptance number. Baselines are from section 2.

### W1. Inspector telemetry leaves the event journal

Inspector rows are the bulk of the journal and are written through `_persist_inspector` (`repo.py:380-396`) into `fabric_events`. They are not domain history; the inspector already treats its in-memory ring and a snapshot as authoritative for recent data (`inspector_snapshot.py:1-12`).

Design: new tables for inspector detail (partitioned by day, so retention is a partition drop, not a row delete) and a small rollup table.

**Operator decision (confirmed 2026-12-05):**
- Keep detailed inspector rows (tool, message, model, file) for **30 days, measured on ingest time**, then drop the partition.
- Keep **usage totals indefinitely**. Rollups are exact and idempotent: keyed by source event_id with dedup, so redelivery does not double count. Dimensions kept: day, session, agent, model, tool, kind. The rollup is written as rows arrive, so it does not depend on the detail still existing.
- The lifecycle and preference subset that stays in the journal is derived from the projection reducers (Designer call). This is a builder task, listed in the plan, with a test that replay is unchanged without the moved kinds.

Cutover (Designer call): no read-only or down window longer than a few minutes. Dual-write: new inspector rows go to both the journal and the new tables until the backfill catches up, then the journal write stops. Acknowledgement on the new tables keeps today's `record_required` behaviour (block, not drop).

Work: change the write path so inspector events go to the new tables (same acknowledgement rule for the required kinds); change the inspector read paths (`api.py` inspector handlers around `:5782-5906`, and the snapshot rebuild in `inspector_snapshot.py:34-47`, which currently reads `fabric_events` plus archive) to read the new tables; backfill the last 30 days of existing inspector rows plus build the rollups from all existing rows (both read `fabric_events` plus `fabric_events_archive`, so inspector rows already moved to the archive are included), then delete the old inspector rows in batches from both `fabric_events` and `fabric_events_archive` (neither existing job ever deletes archived inspector rows; the archive's 14 GB also holds service rows moved by compaction, `fabric_compaction.py:104-110`, so measure the inspector share with a per-`entity_type` size query in the rehearsal before quoting a saving), then rebuild the checkpoint once. The archive delete runs only after the backfill and rollups are verified. The inspector snapshot moves with it: its boot-time validation counts inspector rows in `fabric_events` and the archive and compares them to the stored `event_count` (`inspector_snapshot.py:231-239,276-280`). In the same change as the delete (never after it), move that validation and the snapshot's `event_count` basis onto the new tables, or rewrite the snapshot from the new tables, so a boot after the delete does not see a count mismatch and fall back to a rebuild.

Acceptance: `fabric_events` row count drops by about 90%; rollup and view totals are identical before and after on a fixed sample of sessions; new inspector writes do not touch `fabric_events`.

### W2. No full in-memory repo

Today the same full state is built twice (web serving, worker publishing) and every long stream stays resident. Identification and replacement:

| in-memory structure | replacement |
|---|---|
| worker's throwaway repo (`projection_refresh.py:28-53`) | web publishes the checkpoint from its live repo, under the writer fence; worker drops the refresh thread. Fallback: a short-lived job process so memory returns to the OS |
| `_events` and `_event_order` for long streams (`repo.py:2892+`) | extend the existing "compact" mechanism (`COMPACT_TYPES`, `projection_checkpoint.py:22`; history from SQL as for service/session, `projection_recovery.py:454`) to scheduler observations and CI streams, where readers need only latest or an aggregate. Token usage and resource usage are not in that list: they are already `FOLDABLE_TYPES` (`projection_checkpoint.py:26-34`), with rows kept verbatim in the capsule because `_rebuild_delivery_from_events` rebuilds from the full row set on every restore. Keep them foldable. Shrinking them further means changing that reducer to fold from rollups plus a bounded recent window, which is a separate step after W1's rollups exist and is tested for identical delivery state |
| `_agent_identity_history`, `_collab_replay` | latest per identity plus counters; history read from SQL |
| inspector store (256 MB default, `inspector.py:81-82`) | lower the ceiling to 64 to 128 MB once W1 lands (config only) |
| `record_event` O(n) sequence scan (`repo.py:2905`) | per-stream counter (CPU only, bundled here as it is trivial) |

Prerequisite task in W2 (Designer call): create contract recordings of the dashboard and API calls from a restored copy of the database, not from live traffic.

Order inside W2: publish-from-web first (removes the worker's 8.9 GiB), then stream-by-stream compaction, measuring after each.

Acceptance: worker RSS under 0.5 GiB; web RSS under 1.5 GiB; every API response the dashboard uses unchanged (contract tests on a recorded set of calls).

### W3. Checkpoints that survive deploys

- Replace the all-files `code_fingerprint()` (`projection_checkpoint.py:68-80`, including the three parent-package files and `fingerprint_policy()`) with an explicit `PROJECTION_SCHEMA_VERSION`, bumped only when reducers or the capsule format change. This subsumes the hand-edited compatibility aliases. Add a test that fails when reducer files change without a version bump or an explicit "no state change" marker, so the manual step cannot be forgotten silently.
- Prewarm folds only the tail onto the live capsule (the candidate-plus-tail path already exists, `projection_recovery.py:206-343`).
- Streaming capsule write and read, in sections, instead of one JSON blob up to 1 GiB (`MAX_CHECKPOINT_BYTES`, `projection_store.py:17`).
- Remove the redundant deepcopies (`projection_checkpoint.py:187,230`, `bridge.py` full-load copies) and the verify decode after encode (`projection_store.py:184`), replacing it with a checksum check on write.
- Full replay policy (Designer call): the deploy refuses by default if the checkpoint schema version changed incompatibly. A reducer change that truly alters state bumps the projection schema version in the same reviewed PR. The rebuild then runs as a separate background job with streaming (bounded memory, within the 8 GiB ceiling) while the old version keeps serving; the deploy proceeds only when the new checkpoint is ready. An operator override flag exists for emergencies. The prewarm memory cap is lowered to match the ceiling.

Acceptance: a normal deploy finishes the prewarm in minutes with peak at most 1 GiB over baseline; restore peak at most 1.5x steady state.

### W4. Storage clean-up and limits

- Postgres: `shared_buffers` about 1 GB, `maintenance_work_mem` 256 MB (page cache does the rest; `effective_cache_size` stays a planner hint). Container memory limits on web, worker, Postgres and the prewarm job.
- Drop the duplicate (actor id, event_id) indexes, keeping the unique one that enforces correctness; check query plans first. About 8 to 9 GB.
- Retire the legacy recovery checkpoint: `recovery_checkpoint_rows`, `recovery_checkpoint_covered` (about 19 GB together), `recovery_checkpoint_manifests` and `recovery_checkpoint_active`. The read path in `bridge.py:272-330` (`_fetch_snapshot`, via `load_checkpoint_events`) is the legacy fallback and loads everything into one list. Retirement gate (the only one in this spec): W3 has been live for one release, meaning at least one successful deploy on the new checkpoint path and no reads through the legacy fallback since. Only then remove the fallback and drop all four tables, together with every non-test code path that references any of the four tables. Today those are `recovery_checkpoint.py` (including `:29-32,204-234`) and `projection_recovery.py:222`, which queries `recovery_checkpoint_active` unguarded on the prepared-checkpoint read path (`:206-343`) that W3 relies on; W3 must remove or guard that query before the drop. The drop is a new migration; `0015_recovery_checkpoints.sql` stays as history. A grep for the four table names outside tests and migrations must come back empty before the drop. Take a pg_dump of all four tables immediately before the drop and keep it for one release after the drop. The writers go first: service compaction and the inspector archive both default to `rebuild_checkpoint: True` (`fabric_compaction.py:63,203-204`; `inspector_archive.py:72,206-207`), and each drained pass calls `recovery_checkpoint.build_checkpoint`, which inserts a new generation into `recovery_checkpoint_rows` (`recovery_checkpoint.py:198`). Before W4 stage (b) enables either job, change their post-drain rebuild to the W3 projection checkpoint (or set `rebuild_checkpoint` off until it is), so the jobs neither refill the legacy tables nor stay deferred on `CheckpointUnavailable` after the drop.
- Database-side retention. `apply_retention` (`retention.py:53`) prunes in-memory state only and will not shrink the database; it is relevant only for in-memory telemetry TTLs, if at all. The DB shrink comes from: the W1 partition drops; the existing jobs, namely service compaction (`fabric_compaction.py`, which moves interior service rows into `fabric_events_archive` and purges non-inspector archive rows older than `archive_retention_days`, default 30, `:62,:191-196`; the purge explicitly exempts inspector rows, `:194-195`) and the inspector archive (`inspector_archive.py:142`, which moves rows but never purges them, `:31`); dropping the duplicate indexes; and retiring `recovery_checkpoint_rows`. Telemetry and `wg_assertion` have no DB-side deletion today, so W4 must add a DB-side retention job for them (W1's partition drop covers inspector detail). Staged order (Designer call): (a) observe-only report of what would be deleted; (b) enable the existing non-inspector archive purge (it already exempts inspector rows, so it does not depend on W1; archived inspector rows are deleted by W1's verified delete step, not here); (c) enable on telemetry after W1; (d) retire the four legacy recovery checkpoint tables once the W4 retirement gate above is met; (e) drop the duplicate indexes after query-plan checks.
- `wg_assertion`: prune by age or rebuild from retained events (`work_graph_store.py` rebuild truncates), after confirming nothing reads assertions older than the chosen window.

- Space reclamation. Batched deletes and partition-free heaps leave freed pages inside `fabric_events` (23 GB heap today) and the other shrunk tables; ordinary VACUUM only marks them reusable. After the W1 delete and the W4b drops, rewrite the shrunk tables online with `pg_repack` (preferred; no long lock), or `VACUUM FULL` per table in an operator-approved short window if `pg_repack` is not available. Measure `pg_database_size` and `pg_total_relation_size` per table before and after, and record both. Like every live step this is operator-approved, never done by implementing agents.

Acceptance: Postgres container RSS under 1.5 GiB; database 10 to 15 GB measured by `pg_database_size` after the reclamation step; every container reports a non-host-sized limit.

## 5. Order, rollout and measurement

Container limits follow the budget rule in section 3: measured peak plus 30%, report-only for a week, then enforced.

Order: W4a (Postgres settings and safety-cap container limits sized from today's peaks; hours to apply, enforced after the observe-only week, which W3 does not wait for) -> W3 (stable fingerprint, tail prewarm) -> W1 (telemetry out of the journal) -> W2 (single projection, compaction) -> W4b (indexes, legacy tables, retention, space reclamation) -> budget-sized limits enforced (8 GiB total).

Why: W4a is risk-free and gets the biggest immediate saving. W3 makes every later deploy cheap, so the remaining workstreams can ship without 5-hour deploys. W1 removes most of the replay and the disk. W2 needs W1 first because the checkpoint is then small enough to publish from web. Dropping legacy tables and indexes goes last, after the new paths have been live.

Per step on the live host: take a pg_dump (existing pre-deploy dump), apply additive migrations first (new tables, new indexes), switch writes, backfill in batches with a rate limit, verify counts, then delete old data in a later PR. Rollback is the previous image plus the untouched old data until the delete step. Deletions are always a separate, later step.

Measured after each step, recorded in the PR: per-container RSS (container stats and process PSS), prewarm peak RSS and duration, table and index sizes, row counts per entity type, and the API contract check.

## 6. Risks and open questions

- The steady-state heap has not been profiled per structure; the ranking comes from code. The replay curve (about 450 B per row) describes the replay peak, while steady state holds about 2.6M retained rows plus capped stores. First task of W2 is a heap profile of the `import_state` phases.
- Publishing the checkpoint from web needs a consistent capture under the writer fence; if that proves hard, use the job-process fallback.
- Moving inspector writes changes the durability path (`record_required` acknowledgements). It needs a failure test.
- Several inspector rows are ingested long after their source timestamp (batch or backfill), so the 30-day window is by ingest time, not source time (decided; see W1).
- Retention TTLs for CI, telemetry and archive are operator decisions, not made here. Builder PRs ship these TTLs as configuration with no deletion enabled (observe-only, W4 step (a)); the operator sets the values when enabling each stage.
- Fleet configuration (inspector limits, archive flags, usage retention days) lives outside the repo. The operator side captures the current values into the plan before W4; implementers never read or change the live host.
- Rehearsal environment (operator decision): rehearsals and deployments are driven from the operator's local workstation. The W1 backfill/cutover and the W3 prewarm are rehearsed there first against a restore of the latest database dump, in Docker, before any live step. A full restore needs roughly 130 GB free (100 GB database plus working space); free that space before the first rehearsal.
- Dropping legacy tables is irreversible without the dump; keep the pre-drop dump for one release after the drop (the W4 retirement gate).

## 7. Implementation and rollout boundary

Implementation runs as autonomous PRs, with issues generated from this spec. Every change to the live host (migrations, backfill, deletes, deploys, limit enforcement) is a separate operator-approved step, never done by the implementing agents.

## 8. What is left to the builder

- Exact table layout, partition boundaries and rollup keys for W1; the backfill batch size and pacing.
- Which stream types W2 can compact safely, determined by reading each reader (feed, dashboard, scheduler).
- The version-bump guard test in W3, and the sectioned capsule format.
- Index drop list after plan checks; the Postgres tuning values under real load.
- The follow-on design for the cluster head role is out of scope here.
