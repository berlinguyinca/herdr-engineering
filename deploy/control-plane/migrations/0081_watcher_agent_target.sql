-- The operator budget report reads the latest attempt of each agent and target pair.
CREATE INDEX IF NOT EXISTS watcher_agent_target_time ON watcher_attempt(agent,target,admitted_at DESC,attempt_id DESC);
