-- Historical evidence for refolds. No change-feed identity or per-event/rank indexes.
-- The ledger FK also clears the baseline on a full projection rebuild.
CREATE TABLE IF NOT EXISTS wg_assertion_baseline (
    aid text NOT NULL,
    event_key text NOT NULL REFERENCES wg_event(event_key),
    source text NOT NULL,
    source_sequence bigint,
    occurred_at timestamptz NOT NULL,
    rank text NOT NULL,
    subject_kind text NOT NULL,
    subject_id text NOT NULL,
    mode text NOT NULL,
    body jsonb NOT NULL,
    PRIMARY KEY (subject_kind, subject_id, aid)
);

-- DOWN:
-- LOCK TABLE wg_assertion, wg_assertion_baseline IN ACCESS EXCLUSIVE MODE;
-- INSERT INTO wg_assertion (aid,event_key,source,source_sequence,occurred_at,rank,subject_kind,subject_id,mode,body)
-- SELECT aid,event_key,source,source_sequence,occurred_at,rank,subject_kind,subject_id,mode,body FROM wg_assertion_baseline;
-- DROP TABLE IF EXISTS wg_assertion_baseline;
