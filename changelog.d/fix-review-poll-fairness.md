### Fix: always-on review poll reviews the longest-waiting head first and parks unreviewable ones

- Why: `poll` walked repos in list order and stopped after `max_per_run`, so berlinguyinca/* repos starved metabolomics-us/* PRs (wcmc-data-portal#64 waited 14 h for its Opus status), and a PR with an empty diff was retried every run, used a slot and failed the run.
- `poll` now collects every open head across all repos and reviews the one waiting longest first (usage-limited heads still go last), and logs how many heads are in scope, how old the oldest is and how many were left when `max_per_run` was reached.
- An empty diff or a diff with nothing reviewable is recorded per head (`permanent_sha`), not retried until the head moves, uses no slot and does not make the run exit 1.
