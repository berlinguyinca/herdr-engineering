-- An unresolved external delivery must block another draft even after local release.
ALTER TABLE watcher_issue_receipt ADD COLUMN IF NOT EXISTS confirmed_closed_at timestamptz
    CHECK (confirmed_closed_at IS NULL OR issue_number IS NOT NULL);
CREATE INDEX IF NOT EXISTS watcher_issue_outstanding ON watcher_issue_receipt
    (lower(repository), escalation_id) WHERE confirmed_closed_at IS NULL;
-- Position of a release among the settlements. It ends a failure streak without relying on the clock.
ALTER TABLE watcher_escalation ADD COLUMN IF NOT EXISTS released_settlement bigint;
