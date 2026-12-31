-- Links a pipeline session to the capacity hold it ran under. Additive, no table rewrite, safe to re-run.
--
-- DOWN:
--   ALTER TABLE pipeline_sessions DROP COLUMN IF EXISTS reservation;

ALTER TABLE pipeline_sessions ADD COLUMN IF NOT EXISTS reservation text;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'pipeline_sessions_reservation_fkey' AND conrelid = 'pipeline_sessions'::regclass) THEN
    ALTER TABLE pipeline_sessions ADD CONSTRAINT pipeline_sessions_reservation_fkey
      FOREIGN KEY (tenant, reservation) REFERENCES console_cluster_hold (tenant, operation);
  END IF;
END $$;
