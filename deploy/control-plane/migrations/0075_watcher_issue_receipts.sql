-- A claimed but unacknowledged delivery may already have reached the tracker.
CREATE TABLE IF NOT EXISTS watcher_issue_receipt (
    escalation_id uuid PRIMARY KEY REFERENCES watcher_escalation(escalation_id),
    repository text NOT NULL,
    marker uuid NOT NULL UNIQUE,
    claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    issue_number bigint CHECK (issue_number > 0),
    linked_at timestamptz,
    CHECK ((linked_at IS NULL) = (issue_number IS NULL))
);
CREATE INDEX IF NOT EXISTS watcher_settled_target ON watcher_attempt(target,settlement_id DESC)
    WHERE finished_at IS NOT NULL;
