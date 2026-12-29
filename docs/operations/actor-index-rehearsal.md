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
A short lock timeout limits waiting. The migration blocks writes during the
check. It aborts if either probe cannot use the protected index when sequential
scans are discouraged.

Compare the normally chosen plans with
`python scripts/check_index_plans.py --dsn "$BEFORE" --after-dsn "$AFTER" --json`.
Inspect both index lists and confirm only the intended duplicates disappeared.
The comparison exits nonzero when either after-plan misses the protected index.
A small table can legitimately use a sequential scan. Treat that as inconclusive.

Keep the original indexes in production pending workload-specific plan review,
a verified backup, the earlier cutover stages and explicit operator approval.
