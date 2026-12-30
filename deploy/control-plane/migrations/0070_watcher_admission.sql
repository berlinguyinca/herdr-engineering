-- Coordination only. This migration grants no action and starts no workers.
CREATE TABLE IF NOT EXISTS watcher_control (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    stopped boolean NOT NULL DEFAULT false,
    generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0)
);
INSERT INTO watcher_control (singleton) VALUES (true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS watcher_stop_audit (
    generation bigint PRIMARY KEY,
    stopped boolean NOT NULL,
    actor text NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE SEQUENCE IF NOT EXISTS watcher_settlement_seq;
CREATE TABLE IF NOT EXISTS watcher_attempt (
    attempt_id uuid PRIMARY KEY,
    operation_id text UNIQUE NOT NULL,
    generation bigint NOT NULL,
    target text NOT NULL,
    agent text NOT NULL,
    project text NOT NULL,
    action text NOT NULL,
    policy_name text NOT NULL,
    currency text NOT NULL,
    cost numeric NOT NULL CHECK (cost>=0),
    admitted_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > admitted_at),
    audit jsonb NOT NULL,
    envelope_digest bytea NOT NULL,
    finished_at timestamptz,
    settlement_id bigint UNIQUE,
    CHECK ((finished_at IS NULL) = (settlement_id IS NULL)),
    failure_code text
);
CREATE INDEX IF NOT EXISTS watcher_target_time ON watcher_attempt(target,admitted_at);
CREATE INDEX IF NOT EXISTS watcher_agent_time ON watcher_attempt(agent,admitted_at);
CREATE INDEX IF NOT EXISTS watcher_policy_time ON watcher_attempt(policy_name,admitted_at);
CREATE TABLE IF NOT EXISTS watcher_escalation (
    escalation_id uuid PRIMARY KEY,
    target text NOT NULL,
    agent text NOT NULL,
    project text NOT NULL,
    reason text NOT NULL CHECK(reason IN ('cap_exhausted','repeated_failure')),
    failure_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS watcher_open_escalation ON watcher_escalation(target)
    WHERE resolved_at IS NULL;
