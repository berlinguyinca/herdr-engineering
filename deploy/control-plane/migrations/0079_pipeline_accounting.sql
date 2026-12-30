-- Append-only session accounting for the nightly pipeline. Records observations; grants no launch authority.
CREATE TABLE IF NOT EXISTS pipeline_sessions (
  tenant text NOT NULL,
  session_id text NOT NULL,
  run_id text NOT NULL,
  agent_id text NOT NULL,
  role text NOT NULL,
  pool text NOT NULL,
  cluster text,
  host text NOT NULL,
  job_id text,
  room_ref text,
  herdr_session text,
  worktree_ref text,
  branch text,
  repository text NOT NULL,
  issue bigint CHECK(issue>0),
  task_ref text,
  task_type text NOT NULL,
  started_at timestamptz NOT NULL,
  ended_at timestamptz,
  end_state text CHECK(end_state IN ('completed','failed','cancelled','reaped')),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY(tenant,session_id),
  CHECK((cluster IS NULL)=(job_id IS NULL)),
  CHECK((ended_at IS NULL)=(end_state IS NULL)),
  CHECK(ended_at>=started_at)
);
CREATE INDEX IF NOT EXISTS pipeline_sessions_issue ON pipeline_sessions(tenant,repository,issue,started_at);
CREATE INDEX IF NOT EXISTS pipeline_sessions_live ON pipeline_sessions(tenant,started_at) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS pipeline_session_events (
  tenant text NOT NULL,
  session_id text NOT NULL,
  event_id text NOT NULL,
  seq bigint GENERATED ALWAYS AS IDENTITY,
  kind text NOT NULL CHECK(kind IN ('spawn','claim','heartbeat_lost','proof_posted','verdict','merge',
                                    'revert','respawn','reap','usage','end')),
  at timestamptz NOT NULL,
  provider text,
  tokens bigint CHECK(tokens>=0),
  artifact_ref text,
  verdict text CHECK(verdict IN ('PASS','FAIL')),
  state text CHECK(state IN ('completed','failed','cancelled')),
  cause text,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY(tenant,session_id,event_id),
  FOREIGN KEY(tenant,session_id) REFERENCES pipeline_sessions(tenant,session_id)
);
CREATE INDEX IF NOT EXISTS pipeline_events_kind ON pipeline_session_events(tenant,kind,at);
CREATE UNIQUE INDEX IF NOT EXISTS pipeline_events_outcome ON pipeline_session_events(tenant,session_id,kind)
  WHERE kind IN ('spawn','merge','revert');
CREATE UNIQUE INDEX IF NOT EXISTS pipeline_events_terminal ON pipeline_session_events(tenant,session_id)
  WHERE kind IN ('end','reap');
