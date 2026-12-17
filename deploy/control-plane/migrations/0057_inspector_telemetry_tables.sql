-- Migration 0057: Inspector telemetry tables (W1 from control-plane memory design)
-- Creates day-partitioned inspector detail tables and the rollup table.
-- Additive only: no change to fabric_events.

BEGIN;

-- Inspector events: partitioned by day on ingest time, keyed by event_id
CREATE TABLE IF NOT EXISTS inspector_events (
    event_id UUID NOT NULL,
    ingest_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id TEXT,
    agent_id TEXT,
    model_id TEXT,
    tool_name TEXT,
    event_kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (event_id, ingest_time)
) PARTITION BY RANGE (ingest_time);

-- Inspector rollup: aggregated metrics by (day, session, agent, model, tool, kind)
CREATE TABLE IF NOT EXISTS inspector_rollup (
    day DATE NOT NULL,
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    count BIGINT NOT NULL DEFAULT 0,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (day, session_id, agent_id, model_id, tool_name, event_kind)
);

-- Rollup seen dedup: tracks which event_ids have been applied to rollup
CREATE TABLE IF NOT EXISTS rollup_seen (
    event_id UUID PRIMARY KEY,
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

-- Create partitions for today and 7 days ahead
DO $$
DECLARE
    start_date DATE := CURRENT_DATE;
    end_date DATE := CURRENT_DATE + INTERVAL '7 days';
    part_name TEXT;
    part_start DATE;
    part_end DATE;
BEGIN
    part_start := start_date;
    WHILE part_start < end_date LOOP
        part_end := part_start + INTERVAL '1 day';
        part_name := 'inspector_events_y' || TO_CHAR(part_start, 'YYYY') || 'm' || TO_CHAR(part_start, 'MM') || 'd' || TO_CHAR(part_start, 'DD');
        
        IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = part_name) THEN
            EXECUTE format(
                'CREATE TABLE %I PARTITION OF inspector_events FOR VALUES FROM (%L) TO (%L)',
                part_name, part_start, part_end
            );
            RAISE NOTICE 'Created partition %', part_name;
        END IF;
        
        part_start := part_end;
    END LOOP;
END $$;

COMMIT;