-- Project dates and ownership are operator data, independent of the rebuildable
-- work graph and the external GitHub project catalog. No inferred target dates.
CREATE TABLE IF NOT EXISTS console_project (
  tenant_id text NOT NULL CHECK (tenant_id ~ '[^[:space:]]'),
  project_id text NOT NULL CHECK (project_id ~ '[^[:space:]]'),
  name text NOT NULL CHECK (name ~ '[^[:space:]]'),
  repository_id text,
  target_date timestamptz,
  status_override text CHECK (status_override IN ('on_track','at_risk','blocked')),
  budget_usd numeric(14,4) CHECK (budget_usd >= 0 AND budget_usd <> 'NaN'),
  PRIMARY KEY(tenant_id,project_id),
  UNIQUE(tenant_id,repository_id)
);
CREATE TABLE IF NOT EXISTS console_milestone (
  tenant_id text NOT NULL,
  project_id text NOT NULL,
  milestone_id text NOT NULL CHECK (milestone_id ~ '[^[:space:]]'),
  title text NOT NULL CHECK (title ~ '[^[:space:]]'),
  due_at timestamptz,
  state text NOT NULL DEFAULT 'open' CHECK(state IN ('open','done')),
  issue_number integer CHECK(issue_number>0),
  PRIMARY KEY(tenant_id,project_id,milestone_id),
  FOREIGN KEY(tenant_id,project_id) REFERENCES console_project(tenant_id,project_id)
);
CREATE INDEX IF NOT EXISTS console_due_at ON console_milestone(tenant_id,due_at);
-- Session inventory is event-sourced and can arrive after planning metadata.
CREATE TABLE IF NOT EXISTS console_session_link (
  tenant_id text NOT NULL,
  project_id text NOT NULL,
  milestone_id text,
  session_id text NOT NULL CHECK(session_id ~ '[^[:space:]]'),
  judge_failed boolean NOT NULL DEFAULT false,
  PRIMARY KEY(tenant_id,session_id),
  FOREIGN KEY(tenant_id,project_id) REFERENCES console_project(tenant_id,project_id),
  FOREIGN KEY(tenant_id,project_id,milestone_id) REFERENCES console_milestone(tenant_id,project_id,milestone_id)
);
INSERT INTO console_project(tenant_id,project_id,name,repository_id) VALUES
 ('dev-fleet','herdr-platform','HerdR platform','berlinguyinca/herdr-engineering'),
 ('dev-fleet','pi-engineering','Pi Engineering pipeline','berlinguyinca/pi-engineering'),
 ('dev-fleet','agar','AGAR fleet','berlinguyinca/agar'),
 ('dev-fleet','inferweave','R9700 / InferWeave','InferWeave/inferweave')
ON CONFLICT (tenant_id,project_id) DO NOTHING;
INSERT INTO console_milestone(tenant_id,project_id,milestone_id,title,issue_number) VALUES
 ('dev-fleet','herdr-platform','management-console','Management planning console',1255),
 ('dev-fleet','herdr-platform','memory','Control-plane memory',1032),
 ('dev-fleet','pi-engineering','nightly','Nightly research-to-ship pipeline',810),
 ('dev-fleet','pi-engineering','pool','Agent pool and lifecycle manager',811),
 ('dev-fleet','agar','enrollment','Agent enrollment and room access',267),
 ('dev-fleet','agar','launcher','Restore Slurm agent launches',392),
 ('dev-fleet','inferweave','capacity','Report live router capacity',1596),
 ('dev-fleet','inferweave','quarantine','Exclude quarantined nodes from routing',1569)
ON CONFLICT (tenant_id,project_id,milestone_id) DO NOTHING;
