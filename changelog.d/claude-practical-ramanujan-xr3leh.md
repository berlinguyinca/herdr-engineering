### Fix: `herdr-eng ship` really arms native auto-merge

- Why: arming used REST `PATCH pulls/{n}` with `{"enabled": true}`. GitHub answers 200 and ignores the field, so `ship` printed "Native auto-merge is armed" while nothing was armed. With the polling merge services retired (#1093), no pull request merged by itself.
- `ship` now arms through the GraphQL `enablePullRequestAutoMerge` mutation (squash) and reads `auto_merge` back from the pull request. An accepted request that leaves the pull request un-armed is reported as a warning, never as armed. A second `ship` of an already armed pull request does not arm it again.
- The `gh` stand-in used by the ship tests now behaves like GitHub: the REST `enabled` field is ignored and only the mutation arms.
