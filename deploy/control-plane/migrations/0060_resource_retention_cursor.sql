-- Commit traversal progress atomically with the page deletion. A failed
-- maintenance transaction must retry the same page, including after restart.
CREATE TABLE IF NOT EXISTS resource_retention_cursor (
    event_table text PRIMARY KEY,
    after_actor text NOT NULL,
    after_id text NOT NULL,
    end_actor text NOT NULL,
    end_id text NOT NULL
);
