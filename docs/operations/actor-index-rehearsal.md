# Check actor and event indexes on isolated restores

Use two private PostgreSQL restores of the same backup. Collect the normal
plans with `python scripts/check_index_plans.py --dsn "$BEFORE"`. Supply
password-free connection strings with PostgreSQL authentication configured
separately. Save the definitions of both candidate indexes for rollback.

On the second restore, use psql with error stopping and a single transaction
to run `deploy/control-plane/manual/0059_drop_duplicate_actor_event_indexes.sql`.
The regular migrator never applies this file. The historical migration template
remains unchanged. The manual migration checks the index definitions and
protects unique, clustered, partial, covering and replica-identity indexes.
A short lock timeout limits waiting. The rehearsal locks the table against reads and writes from the outset to avoid a lock upgrade. Commit or roll back promptly.
The migration aborts if either probe misses the protected key when sequential
scans are discouraged. The covering indexes from 0015 and 0016 may also serve
that key. The three-key partitioned schema requires a separate review and
the migration refuses it.

Compare the normally chosen plans with
`python scripts/check_index_plans.py --dsn "$BEFORE" --after-dsn "$AFTER" --json`.
Inspect both index lists and confirm only the intended duplicates disappeared.
The comparison exits nonzero when either after-plan misses the actor key. The report separately identifies direct use of the unique index.
A small table can legitimately use a sequential scan. Treat that as inconclusive.

Keep the original indexes in production pending workload-specific plan review,
a verified backup, the earlier cutover stages and explicit operator approval.
