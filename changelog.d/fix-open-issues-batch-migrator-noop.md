### Fix: the Migrator skips comment-only migration files instead of crashing every Postgres fixture

- Why: migration `0059_drop_duplicate_actor_event_indexes.sql` ships as a comment-only hold-back note
  (the DROP statements are deliberately left to a future 0060 after the operator runs
  `scripts/check_index_plans.py`). asyncpg raises `AttributeError: 'NoneType' object has no attribute
  'decode'` on any statement that returns no rows, so `Migrator.apply()` died on that file and every
  test fixture that applies the whole control-plane migration directory errored at setup — the red
  unit-gates shards on PR #1163.
- What users and agents see now: `Migrator` skips migration files that contain no executable SQL
  (comments and whitespace only) without sending them to the driver and without recording a version,
  so a held-back note never blocks a migration run and the operator can still land real statements
  later. Migration runs against a fresh database apply all 55 executable migrations and are idempotent.