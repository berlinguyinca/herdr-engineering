# Drop the retired mission tables

`deploy/control-plane/manual/drop_retired_tables.sql` drops `missions`, `mission_events` and `mission_stage_runs`.
Nothing in the current code reads or writes them. The file is not a migration yet, because the order matters:

- Releases from before #1355 run `SELECT * FROM missions` at every start.
- `deploy.sh` applies migrations to the live database while the previous release still runs, and a rollback returns to
  that release. If the tables were gone, it could not start.

To drop them:

1. Deploy a release that contains #1355, and keep it. Continue only when a rollback would also return to such a release.
2. Count the rows. They are lost for good, except in the dump that the next deployment takes before it migrates:

   ```sql
   SELECT (SELECT count(*) FROM missions), (SELECT count(*) FROM mission_events), (SELECT count(*) FROM mission_stage_runs);
   ```

   That dump does not last: a deployment keeps only the newest five `predeploy-controlplane-*.dump` files. If any count is
   not 0 and the rows matter, copy the dump to another folder right after the deployment.

3. Move the file to `deploy/control-plane/migrations/` under the next free number, in a pull request of its own. From
   then on, a test database that has every migration no longer has these tables, so that pull request must also change
   the tests that still use them. Tried on 2026-12-31, after migration 0081, these failed in `tests/control_plane/`:

   - `test_drop_retired_tables.py`: update the path, and apply only the earlier migrations before the drop.
   - `test_missions_retired.py`, `test_record_group_retired.py` and `test_session_only_replay.py`: they insert old rows to
     show that these stay unread.
   - `test_projection_streaming_replay.py`: it reads every structured table, `missions` included.

   Some of them skip unless `HERDR_PERF_PG_DSN` names a throwaway Postgres, so set it when you run them. The trial covered
   the database tests that mention missions, not the whole suite and not `tests/test_deploy_scripts.py`.
4. Deploy it.

The `mission_id` columns of other tables stay, with their values. Only the foreign keys to `missions` go. If a database
has a foreign key that the file does not know, the migration fails and changes nothing.
