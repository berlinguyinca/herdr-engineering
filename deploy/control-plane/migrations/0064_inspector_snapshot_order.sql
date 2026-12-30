-- Keyset paging and sequence lookups for inspector snapshot replay.
-- Apply before backfilling. PostgreSQL builds child indexes on existing partitions.
CREATE INDEX IF NOT EXISTS inspector_snapshot_order ON inspector_events (sequence, event_id);
