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

3. Move the file to `deploy/control-plane/migrations/` under the next free number, in a pull request of its own. Update
   the path in `tests/control_plane/test_drop_retired_tables.py`.
4. Deploy it.

The `mission_id` columns of other tables stay, with their values. Only the foreign keys to `missions` go. If a database
has a foreign key that the file does not know, the migration fails and changes nothing.
