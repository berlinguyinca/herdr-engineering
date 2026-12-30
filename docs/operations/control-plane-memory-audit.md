# Control-plane memory acceptance, December 2026

[Issue #1072](https://github.com/berlinguyinca/herdr-engineering/issues/1072) tracks the
[design](../specs/2026-12-05-control-plane-memory-design.md). The source under review
was `8563f0737`, with a checkpoint follow-up at `47b517c5d`. This is a local code and test audit. **The numerical rollout targets remain unverified.**
No production database, host, or service was used for these checks.

## What remains open

Of 39 implementation issues (#1033 through #1071), 37 are closed. All 39 included
the instruction to avoid live systems. [PR #1305](https://github.com/berlinguyinca/herdr-engineering/pull/1305)
resolved #1056 and #1057 with the design’s short-lived checkpoint job. The remaining
dependencies are #1067 and #1068, which retire the previous recovery path.
A merged implementation alone cannot establish deployed memory
or storage use. Record measurements for the same release and workload before closing the audit.

| Workstream | Local evidence | Outstanding proof |
| --- | --- | --- |
| W1 inspector | The default is journal mode. The isolated database tests cover table-only writes, rollback on required-write failure, retry, backfill, totals and sampled history. | Verify the cutover on a restored sample, then measure the roughly 90% journal row reduction separately. Changing the writer leaves historical rows intact. |
| W2 memory | Session, service, scheduler and CI streams have compaction coverage. The inspector defaults to 128 MiB. The worker builds a repository in the default mode. The optional job runs each refresh in a separate process. | Verify worker RSS below 0.5 GiB. Verify web RSS below 1.5 GiB. Include the child process in the aggregate peak. Repeat the dashboard response comparison on the approved restore. |
| W3 checkpoints | Tests cover compatible tail replay, the incompatible fallback, section ownership and a missing previous checkpoint table. | Record normal prewarm duration in minutes, peak increase at most 1 GiB, and restore peak at most 1.5 times steady use. |
| W4 storage | Compose sets shared buffers to 1 GB and maintenance work memory to 256 MB. The three core container limits default to zero. The duplicate-index migration 0059 is a comment-only template. | Verify PostgreSQL RSS below 1.5 GiB, database size of 10–15 GB after reclamation and explicit nonzero cgroup limits. Verify query plans before any index change. |

The aggregate steady target is 3–4 GiB. The sum of the three core container limits
must be at most 8 GiB including deployment. A zero limit means unlimited and cannot
count as meeting that budget. The optional Hindsight profile has separate limits.

## Safety findings

* Inspector backfill, partition retention, telemetry retention, assertion pruning,
  fabric compaction and inspector archiving default to disabled and dry-run.
  The standalone maintenance helpers require an explicit caller. The presence of
  a helper in the source tree does not establish a running schedule.
* Resource history retention requires explicit enablement. This switch does **not**
  cover every existing sweep. In `ControlPlaneServer.sweep_once`, token usage and
  scheduler observation retention run independently. With a durable sink they can
  prune records. Token retention defaults to 14 days raw and 400 days for hourly
  totals. The separate lifecycle sweep trims memory. Review the existing retention
  policy before any rollout. A blanket claim that deletion is disabled would be wrong.
* `scripts/reclaim_space.py` reports sizes and prints proposed commands. It does
  not perform a rewrite. A deletion count alone does not measure reclaimed disk space.
* The web process compacts streams and releases private replay state after recovery.
  The optional `control_plane.checkpoint_publisher: job` setting requires a restart and a
  database DSN. It leaves the running web repository untouched. Periodic jobs skip a current
  frontier. When compaction or archive hooks request a job, it skips this check.
  The writer fence covers concurrent commits. The worker remains
  the default. No rollout or restart is part of this audit.
* Before retiring recovery data, verify one successful release on the replacement
  path with no fallback reads, confirm old readers and writers are gone, and require
  a separate pre-drop dump retained for the following release. Migration 0015 stays
  in history. The rollout owner approves any live operation separately under #1032.

## Reproduction

The checkpoint follow-up passed all seven job tests, including heartbeat file creation,
competing publishers and replay after a concurrent commit.

The two original private PostgreSQL test batches passed 197 and 63 cases respectively. The schema
change check skipped on unchanged source. Two allocator tests needed Linux and passed
in a separate isolated Linux run of the heap suite (17 passed, including overlapping
coverage). These small databases exercise correctness and do not establish production RSS.
Use an isolated checkout with the development and CI dependencies, Docker Compose,
and PostgreSQL binaries. The following command creates its own temporary Unix-socket
database. It does not use an existing PostgreSQL DSN.

```sh
python - <<'END'
import os
import subprocess
import sys
from tests.control_plane._private_pg import private_postgres

tests = """
tests/control_plane/test_inspector_write_modes.py
tests/control_plane/test_inspector_retention.py
tests/control_plane/test_inspector_snapshot_tables.py
tests/control_plane/test_hourly_usage.py
tests/control_plane/test_compact_ci_streams.py
tests/control_plane/test_compact_scheduler_streams.py
tests/control_plane/test_api_contract_replay.py
tests/control_plane/test_projection_checkpoint_budget.py
tests/control_plane/test_projection_checkpoint_e2e.py
tests/control_plane/test_projection_checkpoint_store.py
tests/control_plane/test_projection_recovery_no_legacy.py
tests/control_plane/test_projection_schema_version.py
tests/control_plane/test_projection_compaction_tolerance.py
tests/control_plane/test_checkpoint_ownership.py
tests/control_plane/test_checkpoint_no_deepcopy.py
tests/control_plane/test_wg_assertion_prune.py
tests/control_plane/test_mem_limit_report.py
tests/control_plane/test_compose_mem_limits.py
tests/control_plane/test_retention_report.py
tests/control_plane/test_telemetry_retention.py
tests/control_plane/test_token_usage_retention.py
tests/control_plane/test_checkpoint_job.py
tests/test_projection_refresh.py
tests/test_cli_checkpoint.py
tests/control_plane/test_dup_index_plans.py
tests/control_plane/test_heap_release.py
tests/control_plane/test_inspector_backfill.py
tests/control_plane/test_inspector_verify.py
tests/control_plane/test_prewarm_tail_only.py
tests/control_plane/test_reclaim_space.py
tests/control_plane/test_wg_baseline.py
tests/control_plane/test_compaction_publishes_projection_checkpoint.py
""".split()
with private_postgres() as dsn:
    if not dsn:
        raise SystemExit("Install the PostgreSQL test binaries")
    env = dict(os.environ, HERDR_PERF_PG_DSN=dsn)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-rs", *tests], env=env, check=True)
END
```
