### Add: held-back SQL that drops three retired tables

- Why: nothing reads or writes the tables of the retired record group any more, but the first migration still creates them.
- `deploy/control-plane/manual/drop_retired_tables.sql` drops them and the ten foreign keys that point at them. No deployment runs it yet: older releases read one of the tables at every start, so a rollback would fail. `docs/operations/drop-retired-tables.md` says when to turn it into a migration.
