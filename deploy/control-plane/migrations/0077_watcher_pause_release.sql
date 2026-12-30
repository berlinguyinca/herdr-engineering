-- Record who reviewed each pause independently of the fleet STOP switch.
ALTER TABLE watcher_escalation
    ADD COLUMN IF NOT EXISTS resolved_by text,
    ADD COLUMN IF NOT EXISTS resolved_generation bigint;
