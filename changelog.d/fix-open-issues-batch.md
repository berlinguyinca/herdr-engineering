### Fix: inspector partitioning, retention, mem budget and index-plan tooling

- Why: `herdr-eng ship` review findings on the W1/W2/W4b issues surfaced defects that would have shipped
  silently. `ensure_partitions()` never created the day partitions it advertised, migration 0057 wrapped itself
  in a nested `BEGIN`/`COMMIT` (invalid inside a transaction), `inspector_rollup` handed asyncpg a `str` where a
  `DATE` was required, `reclaim_space.py`'s measure SQL was malformed and its `plan()` reached for a connection,
  `mem-budget.env.example` used variable names no compose file read, and `check_index_plans.py` compared index
  columns without markers so an expression column could make a unique key look like a plain one.
- What users and agents see now: `ensure_partitions()` creates the day partitions and the DEFAULT partition
  against the live catalog; retention drops only real RANGE partitions past the TTL and never the DEFAULT one,
  because dropping that would start rejecting telemetry instead of storing it; `mem-budget.env.example` uses the
  `FABRIC_MEM_LIMIT_*` names `compose.yaml` actually substitutes; the index-plan and space-reclaim scripts run
  against a real database and report what they would do without doing it.

The inspector defaults to 128 MB per store. Set `max_total_bytes` to the previous 256 MB limit to retain more sessions in memory.
