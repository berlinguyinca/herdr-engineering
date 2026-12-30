### Fix: Check runtime inventory across a fleet upgrade

- Review of #1217 exposed a gap in the handling of older runtimes. They could omit a required inventory or silently lose previously owned work after reload.
- The rollout began blocking incomplete inventories and reporting missing work separately from records intentionally retired by an upgrade to session-only operation.
- `docs/operations/unified-pipeline.md` now says what happens: `herdr-eng ship` arms native auto-merge, which waits only for the checks branch protection requires. The CI re-review and merge sweep are described only as removed code that a host runs until it is retired.
