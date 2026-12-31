### Change: clearer steps for dropping the retired tables

- `docs/operations/drop-retired-tables.md` now names the tests that must change with the drop, and says that the dump taken before a deployment is one of only five that are kept.
- The test that no code queries the retired tables now also finds names with a schema or quotes, `IF EXISTS`, queries over several lines and f-strings.
