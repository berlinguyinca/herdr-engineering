# Deploy migration 0082 safely

Migration `0082_drop_retired_tables.sql` permanently drops `missions`, `mission_events` and `mission_stage_runs`.
The migration runs while the previous release is still serving. Releases before #1355 read `missions` on startup.

1. Verify that the running release and the deployment's rollback target both contain #1355.
   If either predates #1355, first deploy and keep an intermediate release with #1355 and without 0082.
2. Check the live counts immediately before deployment.

   ```sql
   SELECT (SELECT count(*) FROM missions), (SELECT count(*) FROM mission_events), (SELECT count(*) FROM mission_stage_runs);
   ```

   If any count is nonzero, stop and review the rows with the operator. Preserve any needed data in a separate backup.
   The deploy script retains only the newest five predeploy dumps.
3. Obtain deployment approval. After the migration, verify that all three results below are null.

   ```sql
   SELECT to_regclass('missions'), to_regclass('mission_events'), to_regclass('mission_stage_runs');
   ```

The migration preserves historical `mission_id` values in other tables. It removes only the known foreign keys.
An unexpected dependency aborts the transaction. Investigate that dependency before retrying.
Rolling back the application does not restore the tables.
