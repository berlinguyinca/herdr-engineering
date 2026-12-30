# Rehearse removing duplicate inspector detail

Use only an isolated PostgreSQL restore with no other writers. Keep the full
backup. The helper has no scheduler, command or production configuration.
Current readers in journal mode still need the original data.

1. Apply through migration 0064. Run `size_by_entity_type(conn)` to estimate
   row bytes by source and type. Whole-row estimates include flattened values and exclude indexes. They do not measure disk allocation.
2. Follow the [backfill procedure](inspector-backfill.md). Require a complete
   run and the latest positive verification record. Then build a new table
   snapshot. A rollup alone cannot provide replay detail. If coverage fails,
   stop and keep the journal.
3. Use `run_batch(conn, DeleteConfig(enabled=True))` to count the next batch.
   On the private restore, explicitly set `dry_run=False` to exercise the move.
   Do not rerun backfill or verification between removal batches. The original
   comparison requires intact sources. A later failure supersedes the evidence
   and blocks further work. Restore the original backup before a new trial.
   Each call commits one batch. The archive follows the eligible journal rows.
   The helper checks the stored snapshot count every time. Budget for full scans.
4. Stop when the count reaches zero. Verify cold and warm boot, the source
   ledger and session histories. Zero means no matching candidates remain.
   It gives no assurance that all history can be removed.

Keep detail partition expiry disabled during the rehearsal. Returning to
journal-only operation after removal requires restoring the original rows.
The exercise cannot authorize a production cutover or establish disk savings.
