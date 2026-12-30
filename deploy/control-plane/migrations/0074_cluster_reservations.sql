-- No native launch authority. Policies are replaced atomically under a tenant lock.
CREATE TABLE IF NOT EXISTS console_capacity_policy (
  tenant text NOT NULL,
  revision bigint NOT NULL CHECK(revision>0),
  actor text NOT NULL,
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  previous jsonb NOT NULL,
  policy jsonb NOT NULL,
  PRIMARY KEY(tenant,revision)
);
CREATE TABLE IF NOT EXISTS console_cluster_hold (
  tenant text NOT NULL,
  operation text NOT NULL,
  cluster text NOT NULL,
  revision bigint NOT NULL,
  cpus integer NOT NULL CHECK(cpus>0),
  gpus integer NOT NULL CHECK(gpus>=0),
  memory_mib integer NOT NULL CHECK(memory_mib>0),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  released_at timestamptz,
  PRIMARY KEY(tenant,operation),
  FOREIGN KEY (tenant,revision) REFERENCES console_capacity_policy(tenant,revision)
);
CREATE INDEX IF NOT EXISTS console_cluster_active ON console_cluster_hold(tenant,cluster) WHERE released_at IS NULL;
