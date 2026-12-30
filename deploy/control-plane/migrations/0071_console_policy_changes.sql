-- No grants are seeded. Each lifecycle change retains the actor and the
-- complete operation payload. Durable decisions are separate from replay.
CREATE TABLE IF NOT EXISTS console_policy_change (
    tenant_id text NOT NULL,
    name text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    operation text NOT NULL CHECK (operation IN ('propose','approve','suspend','resume','revoke','widen')),
    actor text NOT NULL,
    changed_at timestamptz NOT NULL,
    body json NOT NULL CHECK (json_typeof(body)='object'),
    PRIMARY KEY(tenant_id,name,version),
    CHECK ((version=1)=(operation='propose'))
);
