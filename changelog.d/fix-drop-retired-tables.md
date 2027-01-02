### Remove: Retire the three unused mission tables

- Migration 0082 drops the tables and preserves historical references on sessions and other records.
- Upgrade through a release containing #1355 before applying 0082 so the previous release can still start after rollback.
