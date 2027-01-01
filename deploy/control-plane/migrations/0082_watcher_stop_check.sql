-- The last Emergency STOP check of each automatic launcher on each host: the only evidence STOP coverage uses.
CREATE TABLE IF NOT EXISTS watcher_stop_check (
    launcher   text        NOT NULL,
    host       text        NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    generation bigint      NOT NULL,
    stopped    boolean     NOT NULL,
    PRIMARY KEY (launcher, host)
);
