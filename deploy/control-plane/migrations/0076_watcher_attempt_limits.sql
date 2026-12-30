-- Older receipts have no recorded cap. Never infer a historical limit from today's policy.
ALTER TABLE watcher_attempt ADD COLUMN IF NOT EXISTS attempt_limit integer
  CHECK (attempt_limit BETWEEN 1 AND 100);
ALTER TABLE watcher_attempt ADD COLUMN IF NOT EXISTS window_seconds integer
  CHECK (window_seconds BETWEEN 60 AND 604800);
