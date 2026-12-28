# Issue #1093 Pre-Merge Checklist

## Status: Blocked on Woodpecker CI (offline ~2 weeks per operator)

## Completed
- [x] PR #1201 opened (branch: feat/local-review-ci-gate-retire-pollers)
- [x] GitGuardian check passed
- [x] Auto-merge arming implemented and tested (5 tests, 276 total pass)
- [x] Fleet retire-pollers command implemented and tested (3 new tests added)
- [x] Documentation updated (deprecation notice + implementation summary)
- [x] All 276 ship+fleet tests pass on Python 3.12

## Blocked (requires Woodpecker CI online)
- [ ] Woodpecker CI validation (ci.metabolomics.us offline ~2 weeks)
  - Webhook delivery failed (connection_error/502)
  - 4 required checks pending: structural-gates, artifact-handoff, unit-gates, ui-gates
  - Once online: empty push will re-trigger webhook
- [ ] Verify auto-merge arming on test PR (requires ship flow with valid approval)

## Post-Merge Steps (operator action required)
- [ ] Retire live polling timers on bender
  - Command: `herdr-eng fleet retire-pollers` (or `--dry-run` first)
  - SSH blocked by tailnet policy; operator must run on bender or use ansible
  - herdr-eng-fleet-update.timer already disabled on bender (operator directive 2026-12-14)
  - Other 3 timers (herdr-always-on-review, herdr-ai-review, autospec-fleet-sync) are live
- [ ] Remove deploy/ci-review/ files
  - Polling scripts: always-on-review.py, ai-review.py
  - Systemd units: herdr-always-on-review.{service,timer}, herdr-ai-review.{service,timer}
  - Example configs: always-on-review.example.yaml, ai-review.example.yaml (optional)
  - Update docs/operations/independent-ai-review.md (currently has deprecation notice)
- [ ] Verify github-fleet-automerge role retirement
  - Search: `grep -rn "github-fleet-automerge" .` (found in CHANGELOG.md only)
  - fleet_autoupdate.py is already a pure updater (no merge/poll logic)
  - "Merge daemon role" was behavioral, not a separate code artifact

## Known Pre-Existing Failures (not caused by this branch)
- tests/ship/test_ship_command.py::test_ship_help_says_what_wip_and_the_command_do
  - Uses subprocess with sys.executable (Python 3.9 on some hosts, lacks deps)
  - Fails identically on origin/main; deselected in test runs
- ~5 tests/test_cli.py failures (test_feed_pi_uses_host_url, etc.)
  - Environment/fixture issues; fail on origin/main

## Test Command
```bash
/usr/bin/python3.12 -m pytest tests/ship/ tests/test_fleet.py -q \
  --deselect tests/ship/test_ship_command.py::test_ship_help_says_what_wip_and_the_command_do
```

## Next Actions
1. Wait for Woodpecker CI to come back online (~2 weeks)
2. Re-trigger webhook: `git commit --allow-empty -m "ci: retrigger" && git push`
3. Monitor checks: `gh pr checks 1201`
4. Once CI green: verify auto-merge arming on test PR (requires ship flow)
5. Merge PR #1201
6. Operator runs retire-pollers on bender
7. Remove deploy/ci-review/ files (separate PR or follow-up)
