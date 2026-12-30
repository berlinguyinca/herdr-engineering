### Fix: validate runtime inventory during rollout

- The earlier compatibility checks in #1217 have been superseded by the session control contract.
- `docs/operations/unified-pipeline.md` now says what happens: `herdr-eng ship` arms native auto-merge, which waits only for the checks branch protection requires. The CI re-review and merge sweep are described only as removed code that a host runs until it is retired.
