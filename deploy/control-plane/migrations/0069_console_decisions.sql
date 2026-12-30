-- Private decisions never enter the global event journal. A source reference
-- is immutable across retries, including retries after a resolution.
CREATE TABLE IF NOT EXISTS console_decision (
    tenant_id text NOT NULL,
    decision_id text NOT NULL,
    source_ref text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    routine boolean NOT NULL,
    urgent boolean NOT NULL,
    snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot)='object'),
    PRIMARY KEY(tenant_id,decision_id),
    UNIQUE(tenant_id,source_ref)
);
CREATE INDEX IF NOT EXISTS console_decision_delivery ON console_decision
    (tenant_id,urgent DESC,created_at,decision_id) WHERE NOT routine;
CREATE TABLE IF NOT EXISTS console_resolution (
    tenant_id text NOT NULL,
    decision_id text NOT NULL,
    resolved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor text NOT NULL,
    resolution text NOT NULL CHECK (resolution IN ('approve','deny','approve_as_class')),
    via_voice boolean NOT NULL,
    snapshot jsonb NOT NULL,
    handoff jsonb,
    PRIMARY KEY(tenant_id,decision_id),
    FOREIGN KEY(tenant_id,decision_id) REFERENCES console_decision(tenant_id,decision_id),
    CHECK ((resolution='approve_as_class')=(handoff IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS console_voice_challenge (
    tenant_id text NOT NULL,
    decision_id text NOT NULL,
    actor text NOT NULL,
    resolution text NOT NULL,
    proof bytea NOT NULL,
    shown_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(tenant_id,decision_id,actor),
    FOREIGN KEY(tenant_id,decision_id) REFERENCES console_decision(tenant_id,decision_id)
);
