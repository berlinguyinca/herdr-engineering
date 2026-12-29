# Rehearse an inspector backfill on a private restore

Use a dedicated PostgreSQL restore with migrations 0057, 0061, 0062 and 0063
applied. These helpers have no scheduler. They never remove source data.
Keep the journal and archive intact throughout the rehearsal.

1. Run `inspector_backfill.run_batch(conn, BackfillConfig(enabled=True))` to
   preview one page. The default configuration disables even the preview.
2. On the isolated restore only, use `run(conn, BackfillConfig(enabled=True, dry_run=False))`
   with a dedicated connection outside any transaction. Choose a batch size and a
   maximum per-second row rate. The delay is per runner, so use one runner.
3. Interruption rolls back the active batch. The next call resumes from the last
   committed sequence, event ID and actor. After a complete scan a new invocation
   starts from the beginning. Rollups deduplicate by actor and event ID. A repeat
   pass handles late rows inserted behind the previous cursor.
4. Run `inspector_verify.verify(conn, sample_size, seed)` with a positive sample
   size and the same seed on repeat checks. Inspect `ok`, the sample and mismatch
   counts. Verification requires a complete pass, a nonempty sample, matching
   totals, and matching detail over the last 30 days for those sessions.
   The comparison reads the entire historical journal and archive. Budget for
   database I/O and temporary space on the isolated restore.

This is evidence for an operator decision. It does not authorize journal
deletion or prove that snapshot reconstruction works without journal rows.
