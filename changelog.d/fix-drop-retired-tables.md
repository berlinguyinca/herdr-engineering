### Remove: Drop three unused tables from the retired record group

- Migration 0082 drops the tables and their ten foreign keys. Sessions and other records keep their historical references.
- Before deploying 0082, upgrade to a release containing #1355 so the previous release can still start after rollback. See `docs/operations/drop-retired-tables.md` for the preflight checks.
