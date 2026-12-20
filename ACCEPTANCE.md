# ACCEPTANCE — fix/local-ui-test-failures

Goal: make the full local suite (`npm test`) pass on this host (macOS arm64). 30 pre-existing
failures on `origin/main` (proven: identical failure set on a clean `origin/main` worktree,
`.main-baseline.txt` in the herdr-engineering-main worktree). These tests are not run by CI
(CI runs `tests/playwright/ui-gates-*` only), so they rotted on this platform.

| # | Deliverable | Proof command | Status |
|---|---|---|---|
| 1 | Baseline: failing set identical on clean origin/main | `node --test <21 files>` in main worktree → `grep -E "^# (tests\|pass\|fail)" .main-baseline.txt` → 232/202/30 | DONE |
| 2 | `--status-passed` / `--warn` token fix (theme-freshness.test.mjs) | `node --test tests/playwright/theme-freshness.test.mjs` → 0 fail | TODO |
| 3 | 320px freshness-chip overflow fix (artifact-feedback, density, reviews-decisions, fabric-routes, workbench) | `node --test tests/playwright/artifact-feedback.test.mjs ...` → 0 fail | TODO |
| 4 | /access skeleton cluster (calm, dark-theme, skeletons, freshness-all) | those files → 0 fail | TODO |
| 5 | topology cluster (4 tests) | `node --test tests/playwright/topology.test.mjs` → 0 fail | TODO |
| 6 | Remaining one-offs (assistant-keyboard, ci-insights, conversation-composer, live-hosts, mission-story, motion-hosts, nav-groups, project-intelligence, service-catalog-paging, ui) | those files → 0 fail | TODO |
| 7 | Full local suite green | `PLAYWRIGHT_CHROMIUM=... PYTHON=.venv/bin/python npm test` → `# fail 0` | TODO |
| 8 | CI green after push | `gh pr checks <n>` all pass | TODO |
| 9 | ui-gates unaffected (visual baselines still match) | `npm run test:ui-gates && npm run ui-gates:baselines:check` | TODO |

Invariants: no mocks/stubs in shipped code; product fixes only where the product is wrong
(undefined CSS token, horizontal overflow), test fixes only where the test drifted from the
product's real loading contract.