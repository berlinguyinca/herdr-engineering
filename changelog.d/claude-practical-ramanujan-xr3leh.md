### Fix: `herdr-eng ship` really arms native auto-merge

- Why: arming used REST `PATCH pulls/{n}` with `{"enabled": true}`. GitHub answers 200 and ignores the field, so `ship` printed "Native auto-merge is armed" while nothing was armed. With the polling merge services retired (#1093), no pull request merged by itself.
- `ship` now arms through the GraphQL `enablePullRequestAutoMerge` mutation (squash) and reads `auto_merge` back from the pull request. An accepted request that leaves the pull request un-armed is reported as a warning, never as armed. A second `ship` of an already armed pull request does not arm it again.
- The `gh` stand-in used by the ship tests now behaves like GitHub: the REST `enabled` field is ignored and only the mutation arms.
- Six tests in `tests/ship` that loaded `deploy/ci-review/always-on-review.py` are removed with it: #1202 deleted the script and left them failing on `main`. They compared the server script with `ship`'s reviewer and checked the wording of its "checked" comment; `ship`'s own reviewer command line is still covered.
- The `ship --help` test puts the checkout on `PYTHONPATH`, so it tests the checkout and not whichever copy is installed, and passes where none is.
