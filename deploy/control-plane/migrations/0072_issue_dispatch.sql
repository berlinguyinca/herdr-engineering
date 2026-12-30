-- Explicit delivery evidence is independent of ordinary issue lifecycle events.
CREATE TABLE IF NOT EXISTS console_issue_dispatch (
    tenant text NOT NULL,
    dispatch text NOT NULL,
    repository text NOT NULL,
    issue_number bigint NOT NULL CHECK (issue_number>0),
    PRIMARY KEY (tenant,dispatch),
    UNIQUE (tenant,repository,issue_number)
);
CREATE TABLE IF NOT EXISTS console_issue_attempt (
    tenant text NOT NULL,
    dispatch text NOT NULL,
    attempt integer NOT NULL CHECK (attempt>0),
    sender text NOT NULL,
    recipient text NOT NULL,
    sent_ms bigint NOT NULL CHECK(sent_ms>=0),
    threshold_seconds integer NOT NULL CHECK(threshold_seconds BETWEEN 1 AND 86400),
    PRIMARY KEY (tenant,dispatch,attempt),
    FOREIGN KEY (tenant,dispatch) REFERENCES console_issue_dispatch(tenant,dispatch)
);
CREATE TABLE IF NOT EXISTS console_issue_receipt (
    tenant text NOT NULL,
    dispatch text NOT NULL,
    attempt integer NOT NULL,
    source_event text NOT NULL,
    state text NOT NULL CHECK (state IN ('sent','accepted','running','done','declined','blocked','failed','expired','cancelled')),
    occurred_ms bigint NOT NULL CHECK(occurred_ms>=0),
    observed_ms bigint NOT NULL DEFAULT floor(extract(epoch FROM clock_timestamp())*1000)::bigint,
    PRIMARY KEY(tenant,dispatch,attempt,source_event),
    FOREIGN KEY(tenant,dispatch,attempt) REFERENCES console_issue_attempt(tenant,dispatch,attempt)
);
CREATE UNIQUE INDEX IF NOT EXISTS console_single_issue_send
    ON console_issue_receipt(tenant,dispatch,attempt) WHERE state='sent';
