# ACCEPTANCE — fix/local-ui-test-failures

Goal: make the full local suite (`npm test`) pass on this host (macOS arm64). 30 pre-existing
failures on `origin/main` (proven: identical failure set on a clean `origin/main` worktree,
`.main-baseline.txt` in the herdr-engineering-main worktree). These tests are not run by CI
(CI runs `tests/playwright/ui-gates-*` only), so they rotted on this platform.

| # | Deliverable | Proof command | Status |
|---|---|---|---|
| 1 | Baseline: failing set identical on clean origin/main | `node --test <21 files>` in main worktree → `grep -E "^# (tests\|pass\|fail)" .main-baseline.txt` → 232/202/30 | DONE |
| 2 | `--status-passed` / `--warn` token fix (theme-freshness.test.mjs) | `node --test tests/playwright/theme-freshness.test.mjs` → 0 fail | DONE |
| 3 | 320px freshness-chip overflow fix (artifact-feedback, density, reviews-decisions, fabric-routes, workbench) | `node --test tests/playwright/artifact-feedback.test.mjs ...` → 0 fail | **PARTIAL** — the chip fix is verified by measurement at 1100/768/390/320px in a real browser. `density.test.mjs` in this row still has one failure, proven pre-existing on `origin/main` (see below), so the row cannot be claimed as 0 fail. |
| 4 | /access skeleton cluster (calm, dark-theme, skeletons, freshness-all) | those files → 0 fail | **PARTIAL** — `dark-theme`, `skeletons` and `freshness-all` pass. `calm.test.mjs` still hangs after its first test, proven pre-existing on `origin/main` (see below), so this row cannot be claimed as 0 fail. |
| 5 | topology cluster (4 tests) | `node --test tests/playwright/topology.test.mjs` → 0 fail | DONE |
| 6 | Remaining one-offs (assistant-keyboard, ci-insights, conversation-composer, live-hosts, mission-story, motion-hosts, nav-groups, project-intelligence, service-catalog-paging, ui) | those files → 0 fail | DONE |
| 7 | Full local suite green | `PLAYWRIGHT_CHROMIUM=... PYTHON=.venv/bin/python npm test` → `# fail 0` | **BLOCKED, not mine** — `calm.test.mjs` hangs after its first test and never returns, so `npm test` cannot finish. Reproduced identically on a clean `origin/main` worktree (exit 124, only test 1 passing), so it is pre-existing and out of scope here. Unit tests are green: 1644/1644. |
| 8 | CI green after push | `gh pr checks <n>` all pass | **PARTIAL** — structural-gates, artifact-handoff, ui-gates, unit-gates-shard-1/2/3, GitGuardian and both Opus reviews are green. The aggregate `ci/woodpecker/pr/unit-gates` is red: it runs no tests, it only polls the three shards and verifies the pipeline exchange, and all three shards passed, so the red is in that polling/verify step, not in this change. |
| 9 | ui-gates unaffected (visual baselines still match) | `npm run test:ui-gates && npm run ui-gates:baselines:check` | **CI GREEN** (`ci/woodpecker/pr/ui-gates: success`). The local run shows 33 `collab-*` baseline diffs. This change touches `.hd-table`, `.hd-live-head`, `.sw-plot-drift`, `.drift-relevant` and the New thread handler — none of them a `collab-*` view — and the baseline run does not complete on this host, so those diffs are read as host fontconfig artefacts, not a regression. **Not independently proven**: the clean-`origin/main` comparison for this row never finished locally. |

### Known pre-existing failures (proven on clean `origin/main`, not caused by this branch)

- `calm.test.mjs` hangs after test 1 → blocks `npm test` from finishing (row 7).
- `density.test.mjs` "populated tablet heatmap keeps touch targets within their own bucket columns"
  fails with `768px/14 days: heatmap scrolls internally` → reproduces identically on `origin/main`.
  It uses `.ci-health-grid`, which this change does not touch.

Invariants: no mocks/stubs in shipped code; product fixes only where the product is wrong
(undefined CSS token, horizontal overflow), test fixes only where the test drifted from the
product's real loading contract.

### What was fixed beyond the original list, after review

- The first attempt at the nowrap rule was global and broke every `.hd-table` without a scroll wrapper;
  the second attempt broke stacked tables by specificity. Both were caught by review and are now scoped,
  with the behaviour measured in a real browser at four viewport widths rather than inferred from CSS.
- A third attempt applied nowrap to every cell of a wrapped table, which also turned prose into a single
  line that had to be scrolled sideways on a desktop. Fifteen cells carried prose and were marked
  `data-wrap`: the deployments problem Detail, the CI failure detail, both drill-down timelines, the
  scheduler Explanation cell, the access history Reason, the access revoke confirmation, the access "Why
  trusted" column, the access "Asked for" sentence, the artifact name column in the live artifacts and
  deleted artifacts tables, the artifact title in both operator members panels, the report asset download error, and the value column of
  the assistant Diagnostics table. Review found the first three only; each of the rest came from a later round. `tests/playwright/table-nowrap.test.mjs` now asserts
  the computed styles against the real deployments and access views rather than describing them, and was
  confirmed to fail with the opt-out removed -- it names the drill-down and escalation cells that the fix
  covers.
- `personal-assistant-view.js`: the New thread handler was bound after awaits it does not depend on, so
  the `n` shortcut was swallowed during a slow load. It binds before them now. Five further defects in the
  same handler were found by review and fixed, each with a test shown to fail against the defect:
  - **A repeat press created a second conversation.** Every creation now goes through `createOneThread`, a
    Map of in-flight promises keyed by assistant id; a second press joins the pending request rather than
    starting another. A promise in module scope rather than a disabled button, because the redraw replaces
    the button and a disabled flag would not survive it.
  - **A successful create redrew the view for an assistant the user had already left**, discarding unsaved
    Configure edits and an unfocused draft there, because `draw()` replaces the container and
    `restoreFocus` only keeps a focused message box. The handler returns early when that assistant is no
    longer the selected one.
  - **A failed create was silent.** A rejected `POST /threads` became an unhandled promise rejection with
    no message. The button can now be pressed during a slow load, where a failure is likelier, so it
    reports the error in the status line the send path already uses.
  - **A create that landed after an assistant switch left the previous assistant's thread selected under
    the new one**, and the message load takes that selection: measured, assistant 2 fetched
    `/api/v1/assistants/asst_2/threads/thr_asst_1_...`. The handler now only takes the selection when the
    assistant it created under is still the selected one. The flag is also keyed by assistant id, so
    creating under one assistant no longer silently swallows a press under the next.
  - **An assistant with no threads could get two conversations from one press**: `bindChat` auto-creates a
    first thread while the list loads, and the handler's own request was in flight. The auto-create now
    awaits the pending request instead of racing it.
- Nine regression tests. **Seven** were confirmed to fail against an injected defect; two are explicitly
  **not** proven sensitive and say so:
  - `n` while the thread list is slow asserts exactly one `POST /threads`. **Not proven sensitive at this
    commit**, although it was when the handler was bound directly to the button, where a second listener
    made it fail with 2. The handler now goes through `createOneThread`, so a duplicate listener shares the
    pending promise and sends one POST. The test asserts the behaviour that matters (one press, one
    conversation), but the round-2 double-binding defect would not fail it any more.
  - a thread created under assistant 1 is never loaded under assistant 2. This needs per-assistant thread
    lists in the fake backend: with one shared list every id belongs to every assistant and the assertion
    cannot fail. **Proven sensitive**: disabling the `currentThreadAssistantId` reset fails it with
    `.../asst_2/threads/thr_1`.
  - Switching assistant while a create is in flight must leave the newly selected chat intact.
    An earlier version requested a foreign thread when its selection guard was removed.
    The current view also checks that the binding still belongs to the selected assistant.
  - an assistant with no threads creates exactly one conversation when New thread is pressed while its list
    is still loading. **Proven sensitive**: removing the pending-create reuse fails it with 2. The create
    delay is deliberately longer than the list delay so the auto-create branch is definitely reached.
  - Returning to an assistant with a pending conversation request joins that request. The current
    test starts a conversation under assistant 2, switches to assistant 1 and starts another, then
    returns to assistant 2 and presses New thread again. It checks for one creation per assistant
    and waits for the new conversation under assistant 2 to load. The earlier single-slot sensitivity
    experiment used a version without an intervening creation and did not exercise this sequence.
  - switching assistant while the previous thread list is still loading does not load a foreign thread.
    **Proven sensitive**: removing the `state.selectedId !== a.assistant_id` early return in `bindChat`
    fails it with `/api/v1/assistants/asst_1/threads/thr_b1` -- assistant 1 fetching a thread that belongs
    to assistant 2. (An earlier version of this test filtered on the wrong assistant and could not fail;
    that is fixed.)
  - a failed thread creation tells the user instead of failing silently. **Proven sensitive**: without the
    `catch`, `#pa-runstatus` is empty and the rejection is unhandled. The test also redraws mid-request,
    because the status element is replaced by every `draw()`: writing to the element captured when the chat
    was bound puts the message in detached DOM. **Proven sensitive** for that too -- reverting to the
    captured element fails it with an empty status.
  - a create that fails after switching assistant does not report under the wrong assistant. **Proven
    sensitive**: without the `state.selectedId === a.assistant_id` check, the message appears under the
    assistant the user has moved to.
  - after a successful create the handler does not redraw when the user has switched assistant, because
    `draw()` rebuilds the view and would discard unsaved Configure edits under the new one. **Proven
    sensitive.** The test marks a live node before the create lands and checks the mark survives; removing
    the early return fails it. An earlier version set the mark after the delay, so it measured nothing.

A separate Playwright test, `tests/playwright/table-nowrap.test.mjs`, covers the table rule against the
real deployments, scheduler and access views and is itself **proven sensitive**: removing the `data-wrap`
opt-out fails them and names the cells that would have been forced onto one line. The access half asserts the 'Why
trusted' column, the history Reason cell and the revoke confirmation by position rather than by text
length, since that fixture has no long prose in those cells; each was confirmed to fail when its own
`data-wrap` was removed.

**Three cells have no coverage and are listed here so nothing reads as more tested than it is**: the access
"Asked for" sentence, and the artifact name cells in the live artifacts table and the deleted artifacts
table. The Diagnostics value column is covered -- a browser test presses through to the tab, reads the cell
by `#pa-diagnostics [data-wrap]`, ties it to its content, and was confirmed to fail when its `data-wrap` was
removed.

The scheduler Explanation cell and the two operator members panel title cells were first reported as
untestable. That was wrong in both cases and both are now covered: the scheduler cell by a browser test
that renders history rows and asserts the cell by position, and the members panel titles by unit
assertions on the markup in `packages/artifact-members-panel.test.js`. Each was confirmed to fail when its
own `data-wrap` was removed. A browser assertion for the members panel titles was not written, not found
impossible -- `artifact-members.test.mjs` already opens both tables with titled rows, so it could be added
there.

The report download test takes the browser offline after the evidence list loads and checks the error cell.
Removing its `data-wrap` changed the computed white space from `normal` to `nowrap` and failed the test.

The remaining covered cells were each confirmed to fail when their own `data-wrap` was removed.

- Both creation paths -- the New thread button and the automatic first thread -- go through one
  `createOneThread` helper, so neither can race the other into two conversations and both apply the
  "only select it if this assistant is still selected" rule.
- The fake backend had no `POST /threads` route at all, then wrapped the reply as `{ thread: t }`. Both
  were wrong: the real route returns the thread object flat with a 201 and `HerdrClient.request` does not
  unwrap, so `created.thread_id` was `undefined` and the whole success path ran against nothing. With the
  shape corrected the foreign-thread bug appeared immediately, which is how it was found.
- Dead fixture data (`db.threads`, superseded by `threadsByAssistant`) was removed.

### What is NOT done

- Row 7 (`npm test` fully green) is **not** achieved and cannot be on this host until `calm.test.mjs`
  stops hanging. That hang is pre-existing and outside this change's scope.
- Row 8 is **not** fully green: the aggregate `unit-gates` context is red while its three shards pass.
- A long unbroken id in a stacked table does **not** word-break at narrow widths, because
  `#view table td { overflow-wrap: normal }` in components.css outranks every class rule that sets
  `anywhere`. Pre-existing, measured at 390px (388px cell, 441px scrollWidth), and documented in the
  stylesheet rather than claimed as fixed.