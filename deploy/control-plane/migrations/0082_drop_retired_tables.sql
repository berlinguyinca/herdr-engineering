-- Drop the retired tables missions, mission_events and mission_stage_runs. Their rows are lost; other tables keep theirs.
--
-- Requires a running release (and rollback target) containing #1355. See docs/operations/drop-retired-tables.md.
--
-- No CASCADE: a reference that is not listed here stops the drop, and the Migrator rolls everything back.

ALTER TABLE plans             DROP CONSTRAINT IF EXISTS plans_mission_id_fkey;
ALTER TABLE sessions          DROP CONSTRAINT IF EXISTS sessions_mission_id_fkey;
ALTER TABLE services          DROP CONSTRAINT IF EXISTS services_mission_id_fkey;
ALTER TABLE artifact_bindings DROP CONSTRAINT IF EXISTS artifact_bindings_mission_id_fkey;
ALTER TABLE artifact_versions DROP CONSTRAINT IF EXISTS artifact_versions_mission_id_fkey;
ALTER TABLE token_usage       DROP CONSTRAINT IF EXISTS token_usage_mission_id_fkey;
ALTER TABLE resource_usage    DROP CONSTRAINT IF EXISTS resource_usage_mission_id_fkey;
ALTER TABLE test_runs         DROP CONSTRAINT IF EXISTS test_runs_mission_id_fkey;
ALTER TABLE reviews           DROP CONSTRAINT IF EXISTS reviews_mission_id_fkey;
ALTER TABLE pull_requests     DROP CONSTRAINT IF EXISTS pull_requests_mission_id_fkey;

DROP TABLE IF EXISTS mission_stage_runs, mission_events, missions;
