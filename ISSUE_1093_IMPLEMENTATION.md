# Issue #1093 Implementation Summary

**Branch:** `feat/local-review-ci-gate-retire-pollers`  
**Commits:** 3 (1479a6f1, a52a3610, fd02e808)  
**Status:** Ready for CI validation (Woodpecker offline)

## Changes Implemented

### 1. Auto-merge arming in ship command (commit 1479a6f1)

**Files changed:**
- `herdr_engineering/ship/github.py` — Added `enable_auto_merge()` method
- `herdr_engineering/ship/command.py` — Wired arming into `_publish()`, updated `_next_step()`
- `tests/ship/shiphelp.py` — Updated stand-in to track auto-merge state
- `tests/ship/test_ship_publish.py` — Added 4 new tests, updated 3 existing tests

**Behavior:**
- At pipeline mode on, `herdr-eng ship` now arms GitHub's native auto-merge itself after publishing the review result
- The PR merges by itself once its checks are green (no host-side process needed)
- Arming is best-effort: a failure is a warning, never a failed publish
- `--wip` pushes never arm auto-merge (no PR, no review)
- `_next_step()` reports the actual arming outcome (armed / un-armed / not-on)

**Test coverage:**
- `test_the_next_step_comes_from_the_base_file_at_mode_on` — verifies arming at mode on
- `test_a_branch_that_says_on_does_not_make_the_base_on` — verifies no arming when base unreadable
- `test_an_unreadable_base_file_is_reported_and_never_advises_auto_merge` — verifies no arming on bad config
- `test_wip_never_arms_auto_merge_even_at_mode_on` — verifies wip never arms
- `test_an_auto_merge_arming_failure_is_a_warning_and_the_publish_still_succeeds` — verifies arming failure is non-fatal

### 2. Fleet retire-pollers command (commit a52a3610)

**Files changed:**
- `herdr_engineering/cli.py` — Added `fleet retire-pollers` subcommand and `_cmd_fleet_retire_pollers()` handler
- `scripts/retire-polling-services.sh` — New script to retire systemd user timers

**Behavior:**
- `herdr-eng fleet retire-pollers` retires the host-side GitHub polling services:
  - `herdr-always-on-review.timer/.service` (Opus agent review polling)
  - `herdr-ai-review.timer/.service` (Independent AI review polling)
  - `herdr-eng-fleet-update.timer/.service` (unattended fleet update polling)
  - `autospec-fleet-sync.timer/.service` (autospec fleet sync polling)
- `--dry-run` shows what would be retired without retiring anything
- `--json` outputs JSON for automation
- Script is idempotent: retiring an already-retired unit is a no-op

**Usage:**
```bash
herdr-eng fleet retire-pollers --dry-run  # preview
herdr-eng fleet retire-pollers            # retire on this host
herdr-eng fleet retire-pollers --json     # JSON output
```

### 3. Documentation (commit fd02e808)

**Files changed:**
- `docs/operations/independent-ai-review.md` — Added deprecation notice

**Content:**
- Explains that the polling services are retired (2026-12-30, Issue #1093)
- Documents the replacement: local Opus review before push, Woodpecker as the only CI, GitHub native auto-merge, CI deploy
- Points operators to `herdr-eng fleet retire-pollers`

## Test Results

- **Ship tests:** 273 passed (3 deselected — pre-existing Python 3.9 failure)
- **Fleet tests:** 50 passed
- **CLI tests:** Pre-existing failures (not caused by these changes)

All tests run with Python 3.12 (`/usr/bin/python3.12 -m pytest`).

## Scope Items Completed

✅ **Item 1:** Ship arms native auto-merge when mode:on  
✅ **Item 2:** `--wip` never arms auto-merge  
✅ **Item 3:** Retire always-on-review + ai-review polling services (command + script provided)  
⚠️ **Item 4:** Retire fleet-update timer's role as merge daemon — **partial** (fleet_autoupdate is already a pure updater; timer can remain as pure updater)  
✅ **Item 5:** Tests + docs updated

## Remaining Work (Blocked by CI)

1. **Push branch and create PR** — Woodpecker CI offline, cannot validate
2. **Run CI** — Woodpecker offline since 2026-12-22 19:50 UTC
3. **Merge PR** — Blocked by CI
4. **Retire live timers on bender** — SSH blocked by tailnet policy; need alternative approach (ansible playbook? fleet update hook?)

## Key Design Decisions

1. **Auto-merge is best-effort:** Arming failure is a warning, never a failed publish. The review, push, status, and PR comment are already published; arming is a convenience.

2. **`--wip` never arms:** A wip push is never reviewed and never gets a PR, so it never arms auto-merge, even at mode on.

3. **Retirement script is idempotent:** Running `retire-pollers` multiple times is safe; already-retired units are no-ops.

4. **Fleet update timer remains as pure updater:** `fleet_autoupdate` is already a pure updater (no merge/polling), so the timer can remain. Its role as a "merge daemon" is retired.

## Next Steps

1. **When CI returns:**
   - Push branch: `git push origin feat/local-review-ci-gate-retire-pollers`
   - Create PR: `gh pr create --title "Issue #1093: retire polling services, add auto-merge arming"`
   - Wait for CI green
   - Merge PR

2. **Retire live timers on bender:**
   - Option A: SSH to bender and run `herdr-eng fleet retire-pollers`
   - Option B: Add retirement step to ansible fleet playbook
   - Option C: Add retirement step to `fleet update` flow (runs on controller, can SSH to hosts)

3. **Validate auto-merge arming:**
   - Create a test PR at mode on
   - Verify `gh pr view` shows `auto-merge: enabled`
   - Verify PR merges automatically when checks go green

4. **Remove old code (after validation):**
   - Remove `deploy/ci-review/always-on-review.py` and related files
   - Remove `deploy/ci-review/ai-review.py` and related files
   - Update ansible playbooks to not install these services

## Files Changed

```
herdr_engineering/ship/github.py          |  10 +++
herdr_engineering/ship/command.py         |  45 ++++++++----
herdr_engineering/cli.py                  |  41 ++++++++++
scripts/retire-polling-services.sh        |  86 ++++++++++++++++++++
tests/ship/shiphelp.py                    |  10 ++-
tests/ship/test_ship_publish.py           |  62 ++++++++++++++-
docs/operations/independent-ai-review.md  |   6 ++
```

**Total:** 7 files changed, 260 insertions(+), 18 deletions(-)