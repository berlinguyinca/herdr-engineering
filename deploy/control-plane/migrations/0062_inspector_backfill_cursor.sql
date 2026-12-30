-- A single resumable scan. Actor distinguishes equal IDs reported by separate principals.
CREATE TABLE IF NOT EXISTS inspector_backfill_cursor (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    source text NOT NULL CHECK (source IN ('fabric_events', 'fabric_events_archive')),
    last_sequence bigint,
    last_event_id text NOT NULL,
    last_actor text NOT NULL,
    complete boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
