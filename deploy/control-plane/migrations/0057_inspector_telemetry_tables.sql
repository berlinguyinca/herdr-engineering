-- Migration 0057: Inspector telemetry tables (W1 from control-plane memory design)
-- Creates day-partitioned inspector detail tables and the rollup table.
-- Additive only: no change to fabric_events.
--
-- No BEGIN/COMMIT here on purpose: control_plane.db.Migrator wraps every migration file in its own
-- BEGIN/COMMIT (db.py) so a failure rolls the whole file back. A nested COMMIT would end that
-- transaction early and leave the rest of the file committed even if a later statement failed.

-- Inspector events: partitioned by day on ingest time, keyed by event_id
CREATE TABLE IF NOT EXISTS inspector_events (
    actor_id TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL,
    ingest_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id TEXT,
    agent_id TEXT,
    model_id TEXT,
    tool_name TEXT,
    event_kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (actor_id, event_id, ingest_time)
) PARTITION BY RANGE (ingest_time);

-- Inspector rollup: aggregated metrics by (day, session, agent, model, tool, kind)
CREATE TABLE IF NOT EXISTS inspector_rollup (
    day DATE NOT NULL,
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    reasoning_tokens BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens BIGINT NOT NULL DEFAULT 0,
    count BIGINT NOT NULL DEFAULT 0,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (day, session_id, agent_id, model_id, tool_name, event_kind)
);

-- Rollup seen dedup: tracks which event_ids have been applied to rollup
CREATE TABLE IF NOT EXISTS rollup_seen (
    actor_id TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL,
    PRIMARY KEY (actor_id, event_id),
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes for common queries
CREATE INDEX IF NOT EXISTS idx_inspector_events_session
    ON inspector_events (session_id, ingest_time DESC) WHERE session_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_inspector_events_agent
    ON inspector_events (agent_id, ingest_time DESC) WHERE agent_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_inspector_events_kind
    ON inspector_events (event_kind, ingest_time DESC);

CREATE INDEX IF NOT EXISTS idx_inspector_rollup_session
    ON inspector_rollup (session_id, day DESC);

CREATE INDEX IF NOT EXISTS idx_inspector_rollup_agent
    ON inspector_rollup (agent_id, day DESC);

CREATE INDEX IF NOT EXISTS idx_rollup_seen_applied
    ON rollup_seen (applied_at DESC);

-- A DEFAULT partition so an event whose ingest_time falls outside every created day partition is
-- never rejected: without it an insert lands in no partition and raises 'no partition of relation
-- ... found for row', losing telemetry the moment ensure_partitions falls behind.
CREATE TABLE IF NOT EXISTS inspector_events_default PARTITION OF inspector_events DEFAULT;

-- Seed day partitions for today and the next DAYS_AHEAD days. This is a convenience so a fresh
-- install is writable immediately. Ongoing maintenance is control_plane.fabric_partitioning
-- .ensure_partitions(), which NO job calls yet: nothing in this repository schedules it, so after the
-- seeded days run out every event lands in the DEFAULT partition above. The DEFAULT partition keeps the
-- install writable; it does not keep it partitioned. Wiring ensure_partitions into a scheduled job is the
-- remaining work, and until that lands retention cannot reclaim anything but these seeded days.
DO $$
DECLARE
    days_ahead CONSTANT INTEGER := 30;
    part_start DATE := CURRENT_DATE;
    part_end DATE;
    part_name TEXT;
BEGIN
    WHILE part_start < CURRENT_DATE + days_ahead LOOP
        part_end := part_start + 1;
        part_name := 'inspector_events_y' || TO_CHAR(part_start, 'YYYY')
                     || 'm' || TO_CHAR(part_start, 'MM')
                     || 'd' || TO_CHAR(part_start, 'DD');

        IF NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE c.relname = part_name AND n.nspname = current_schema())
        THEN
            EXECUTE format('CREATE TABLE %I PARTITION OF inspector_events FOR VALUES FROM (%L) TO (%L)',
                           part_name, part_start, part_end);
            RAISE NOTICE 'Created partition %', part_name;
        END IF;

        part_start := part_end;
    END LOOP;
END $$;