-- Preserve the journal keyset cursor and the original event clock in detail storage.
-- Legacy detail rows lacking this provenance use the journal/archive read path.
ALTER TABLE inspector_events ADD COLUMN IF NOT EXISTS sequence bigint;
ALTER TABLE inspector_events ADD COLUMN IF NOT EXISTS source_timestamp timestamptz;
CREATE INDEX IF NOT EXISTS inspector_history_session_order ON inspector_events
    (session_id, ingest_time DESC, sequence DESC, event_id COLLATE "C" DESC)
    WHERE source_timestamp IS NOT NULL AND sequence IS NOT NULL;
