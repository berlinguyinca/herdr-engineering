# Hourly token usage

Apply migration 0066 before updating the PostgreSQL service. The normal sweep
now moves up to 5,000 expired token events per pass. The counters and request
IDs commit with the removal. If a write fails the original events stay in the
journal. A separate database connection keeps the ingestion connection free.

Set `control_plane.llm_proxy.rollup_retention_days` for the hourly window
(default 400). Keep the existing raw window during rollout. The four-day
setting on large installations bounds checkpoint size. Restoring a longer
raw window increases checkpoint size and cannot bring back deleted events.

Both analytics endpoints read raw and hourly data from one database snapshot.
A repeated request ID counts once during retention. Records without a request
ID count separately. Aggregates use UTC. For a `since` boundary within a rolled
hour, only subsequent whole buckets count. Raw requests retain exact timestamps.
Prefer hour-aligned cutoffs for historical charts. The latency view continues
to use raw records. History starts with the oldest record still available when
the migration is applied.

A standalone in-memory repository has no durable history. Database connections
in production use the fleet DSN. Monitor query duration and the sweep backlog
before changing retention. Rollups and retry IDs live outside projection
checkpoints and require normal database backups.
