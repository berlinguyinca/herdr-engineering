-- Scoped operator evidence. Do not place task text, credentials or room names here.
ALTER TABLE console_decision ADD COLUMN IF NOT EXISTS visible_until timestamptz;
CREATE TABLE IF NOT EXISTS console_router_attempt (
    tenant text NOT NULL, path text NOT NULL, dispatch text NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    request_fingerprint text, registry_fingerprint text, conflicted boolean NOT NULL DEFAULT false,
    binding jsonb NOT NULL, source_event text NOT NULL, sent_ms bigint NOT NULL,
    checked_ms bigint, visible_until timestamptz, decision_id text,
    PRIMARY KEY (tenant,path,dispatch,attempt),
    FOREIGN KEY (tenant,decision_id) REFERENCES console_decision(tenant_id,decision_id)
);
CREATE TABLE IF NOT EXISTS console_router_receipt (
    tenant text NOT NULL, path text NOT NULL, dispatch text NOT NULL,
    attempt integer NOT NULL, source_event text NOT NULL,
    conflicted boolean NOT NULL DEFAULT false,
    state text NOT NULL, occurred_ms bigint NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant,path,dispatch,attempt,source_event),
    FOREIGN KEY (tenant,path,dispatch,attempt)
      REFERENCES console_router_attempt(tenant,path,dispatch,attempt)
);
