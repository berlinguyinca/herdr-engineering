# Removal of `herdr_engineering/review_gate/` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the gateway review service (`herdr_engineering/review_gate/`, its tests, command and documents) without breaking the control-plane features that import from it.

**Status: not approved, not scheduled; starts only on the owner's go.** Split out of `2026-11-21-opus-review-gate.md` `(call, awaiting owner)`: the design called this "one pull request", but the package is used by the control plane (design facts 1-3 below), so it needs its own plan, its own owner decision and its own PRs.

**Spec:** `docs/superpowers/specs/2026-11-21-opus-review-gate-design.md`, section "Removing the gateway review service" (`(owner)`: the package is removed as too complicated) and its "Corrections after planning, 2026-11-21". `(owner)` and `(call)` tags refer to it.

**Order inside this plan, before any deletion:**

1. Task 1 comes first: the reference inventory, plus a check on every host that no service runs the package.
2. The owner decides what happens to the dependents: the CI-repair gate (`repair_gate`), `graph_merge_gate`, `graph_evidence_writer`, the dashboard Review Gate page and its API routes, and the capability `review_gate_v1`.
3. Until the owner decides, those dependents stay untouched. Tasks 3 and 4 do not start before then.

**Delivery:** one part, own PRs, after Part 1 of the review gate plan is merged (Task 4 edits the `review-gate` subparser that Part 1 extends). Task 1 needs the owner and stops the plan until answered. 4 tasks.

## Global Constraints

- Python 3.12 package, pytest, ruff (`ruff check`, line length 100). Verify with `python -m pytest <path> -q` and `ruff check herdr_engineering tests`.
- No mocks, stubs or fakes in new tests.
- Work in a git worktree under `~/.local/share/worktrees/`; never commit to main; never push or open a pull request unless the owner asks in that message; nothing under `/tmp`.
- Commit messages end with the attribution line the harness gives.
- Implementation subagents run on Sonnet.

---

## Part 1: Remove `herdr_engineering/review_gate/` (own PR)

This is not a package delete (see "Design facts that did not hold"). It is four tasks in one PR; Task 1 needs the owner and stops the part until answered.

### Task 1: Reference inventory and host check (owner-gated, no code)

**Files:**
- Create: `docs/superpowers/plans/2026-11-21-review-gate-removal-inventory.md` (the list, with the owner's decisions)

- [ ] **Step 1:** Regenerate the reference list: `git grep -n -i "review_gate\|review-gate\|herdr/review-gate\|ReviewGate" -- . ':!docs/superpowers' ':!uv.lock'` and sort by path into: delete outright, extract first, edit, historical (leave). Start from the paths in "Reference paths" at the end of this plan.
- [ ] **Step 2:** Confirm no host runs the service. For each host in the fleet config, run `systemctl --user list-units --all | grep -i review-gate`, `ps aux | grep -i "review-gate\|review_gate"` and `herdr-eng fleet status` (or the equivalent in `deploy/control-plane/README.md:530-549`); record host, command and output. Check `fleet-config.example.yaml:280` keys in the real fleet config of every host.
- [ ] **Step 3:** Ask the owner (through the coordinator): do the gate-only features go with the package? These are `graph_merge_gate`, `graph_evidence_writer`, `repair_gate`, `intel_*` gate callers, the dashboard Review Gate page and API routes, and the `review_gate_v1` capability. Record the answer in the inventory. Do not start Task 2 before it.
- [ ] **Step 4:** Commit the inventory `docs: review gate removal inventory`.

### Task 2: Extract the shared GitHub client

**Files:**
- Create: `herdr_engineering/github_app_client.py` (moved from `review_gate/github_app.py`: `GitHubAppClient`, `commit_status`, `check_runs`, open-PR listing; not `merge_pr_sha`)
- Modify: `herdr_engineering/control_plane/assistant_hub/preconditions.py:271`, `herdr_engineering/control_plane/project_intelligence_api.py` (`github_app_fn`, `open_prs`), `herdr_engineering/control_plane/api.py` (imports), and every other importer found in Task 1
- Test: the existing tests of those modules, unchanged except imports

**Interfaces:**
- Produces: `herdr_engineering.github_app_client.GitHubAppClient` with the same public methods and signatures as today (read them in `review_gate/github_app.py` first and copy them exactly).

- [ ] **Step 1:** Run the existing tests of the importers: `python -m pytest tests/control_plane/test_assistant_hub_preconditions.py tests/control_plane/test_assistant_hub_*.py tests/test_github_auth.py -q`. Expected: PASS; this is the baseline.
- [ ] **Step 2:** Move the client; leave `review_gate/github_app.py` importing from the new module so nothing breaks mid-PR.
- [ ] **Step 3:** Repoint every importer outside `review_gate/` to the new module.
- [ ] **Step 4:** Rerun step 1's command plus `python -m pytest tests/control_plane -q -x`. Expected: PASS.
- [ ] **Step 5:** Commit `refactor: GitHub App client leaves the review gate package`.

### Task 3: Remove the gate-only dependents (as the owner decided in Task 1)

**Files:**
- Modify or delete, per the inventory: `control_plane/graph_merge_gate.py`, `graph_evidence_writer.py`, `repair_gate.py`, `repair_policy.py`, `ingest.py:19,349` (`RESERVED_ENTITY_PREFIXES`), `control_plane/api.py` (`_start_review_gate` 1424-1500, builders 1485-1579, capability `review_gate_v1` 1738, routes), `fleet_config.py:146-150`, `fleet_config_cli.py:1515`, `settings_catalog.py:37`, `github_auth.py` (capability `review_gate` at 92 and 295), `packages/app.js`, `packages/review-gate-view.js`, `packages/service-catalog.js:13`, `packages/service-catalog.test.js:17`, `tests/playwright/*review-gate*`
- Keep the `review-gate` extra in `pyproject.toml:15` until Task 4 (it supplies PyJWT/cryptography, which `github_auth` and federation signing need: rename it to `jwt` in Task 4, do not delete).

- [ ] **Step 1: Write the failing tests:** `test_catalog_matches_js` (`tests/test_settings_cli.py`) is the existing parity test and must stay green after removing the service from both `settings_catalog.py` and `service-catalog.js`; add `test_fleet_config_rejects_review_gate_key_with_message` (a removed key in YAML fails with one line, as Task 10 of the review gate plan does for `risky:`; reason: a silent ignore hides the removal).
- [ ] **Step 2:** Run `python -m pytest tests/test_settings_cli.py tests/test_central_config_servers.py tests/control_plane/test_service_capabilities.py -q`. Expected: baseline PASS; after step 1's new test, FAIL.
- [ ] **Step 3:** Remove in the order: UI and Playwright, API routes and capability, dependents, config keys. Run the matching tests after each group. Anything the owner said to keep stays and keeps its import from `github_app_client`.
- [ ] **Step 4:** Run `python -m pytest tests -q -x --deselect tests/review_gate` and `npm test` (the JS tests in `packages/`) if present. Expected: PASS.
- [ ] **Step 5:** Commit `refactor: remove gate-only control-plane features`.

### Task 4: Delete the package, its command, tests and documents

**Files:**
- Delete: `herdr_engineering/review_gate/` (18 files), `tests/review_gate/` (21 files), `docs/review-gate.md`, `deploy/fabric-stack/Dockerfile:34` line, `docs/design/dashboard-refresh` review-gate images if unreferenced
- Modify: `herdr_engineering/cli.py` (remove `worker`, `pool`, `check-skips` at 999-1012 and handlers 4075-4150, `_require_durable_review_gate` 4929-4942 and its call 5150; keep `request`, `prompt`, `enroll`), `pyproject.toml:15` (rename the extra `review-gate` to `jwt`), `.github/workflows/agent-communications.yml`, `build-metrics.yml`, `cargo-host.yml`, `scripts/ci/unit-gates.sh:55` (extra name), `uv.lock` (regenerate with `uv lock`), `deploy/control-plane/README.md`, `deploy/control-plane/fleet-config.example.yaml:280`, `README.md:677`, `docs/operations/*` and `docs/contracts/*` mentions found in Task 1, `CHANGELOG.md`
- Leave untouched: historical `docs/specs/**` and `docs/superpowers/plans/2026-1*/*review-gate*` files (listed in the inventory; flagged, Open point 2)

**Interfaces:**
- Produces: `git grep -n "herdr/review-gate\|herdr_engineering.review_gate\|review_gate_v1"` returns only the historical files and the CHANGELOG entry.

- [ ] **Step 1: Write the failing test** `test_no_review_gate_package_references` in `tests/test_review_gate_removed.py`: runs `git grep -l` for `herdr_engineering.review_gate` and `herdr/review-gate` over tracked files minus an explicit allowlist (historical docs, the CHANGELOG, this test) and asserts the result is empty; plus `test_removed_subcommands_are_gone` (`herdr-eng review-gate worker` exits 2 with argparse's invalid choice; `request` still parses).
- [ ] **Step 2:** Run `python -m pytest tests/test_review_gate_removed.py -q`. Expected: FAIL.
- [ ] **Step 3:** Delete and edit as listed. Remove `merge_pr_sha` with the package (read-in-code: only `review_gate/service.py:513`, its definition in `review_gate/github_app.py:503` and the tests call it). Add the CHANGELOG entry under `## [Unreleased]` in the file's own style (`### Refactor: removed the gateway review service`, bullets: what went, that `Opus agent review` is the one gate, link to the spec). The line the review gate plan wrote into `docs/review-gate.md` goes with that file.
- [ ] **Step 4:** Run `python -m pytest tests -q -x`, `ruff check herdr_engineering tests`, `uv lock --check`, and the Playwright suite the repo runs for UI changes (`npx playwright test tests/playwright`). Expected: all PASS.
- [ ] **Step 5:** Commit `refactor: remove herdr_engineering/review_gate`.

---

## Design facts that did not hold

Copies of the entries of the review gate plan that concern this removal. Each is marked R (read in the code) or I (inferred). Facts 1, 2, 3, 6 were re-checked with `grep` and `sed` in this worktree on 2026-11-21; the others are carried over from the first draft of the plan.

1. R, re-checked: `merge_pr_sha` (`review_gate/github_app.py:503`) is not shared; only `review_gate/service.py:513` (and `github_app.py:501`, inside the package) and tests call it. It is removed with the package.
2. R, re-checked: the package is shared far more than the spec says. `GitHubAppClient` is used live by `control_plane/assistant_hub/preconditions.py:271` and project intelligence (`github_app_fn`, `open_prs`); `graph_merge_gate.py:23-24` imports `review_gate.decision` and `review_gate.models`; `graph_evidence_writer.py:35`, `repair_gate.py`, `ingest.py:19,349`, `fleet_config.py:146-150`, `settings_catalog.py:37`, `github_auth.py` (capability `review_gate`) and the dashboard page depend on it. Removal needs the extraction in Task 2 and an owner decision in Task 1.
3. R, re-checked: the `review-gate` extra in `pyproject.toml:15` supplies PyJWT and cryptography that `github_auth` and federation signing need; it is renamed, not deleted.
4. R: the design's removal list omits `docs/review-gate.md` (28 mentions of the gate), the dashboard Review Gate page, and 21 test files in `tests/review_gate/` plus about 16 more tests elsewhere.
5. R: `review_prompt.py:225-242` has the "PASS requires an empty findings list" semantics but its vocabulary is `PASS`/`FAIL`, not `approve`/`block`; the semantics hold, the words do not.
6. R, re-checked: the "not enabled anywhere" support cited as `docs/specs/herdr-lineage-assistant-integration-20261028-20261029T034105Z/traceability.md:10` says "the section is not enabled anywhere" in a row about the CI failure -> repair -> merge gate (spec 10.4, `graph_merge_gate`); it does not say the gateway service is off. Task 1 checks hosts.

## Open points for the coordinator

1. Task 1, step 3 needs the owner's answer whether the graph merge gate, repair gate, evidence writer, dashboard page and capability `review_gate_v1` go with the package. Until then they stay untouched, and Tasks 3 and 4 do not start.
2. Historical `docs/specs/**` and old plans mention the gate (about 17 files). The plan leaves them untouched.
3. Whether any host runs the service is unknown until Task 1, step 2 is done (design fact 6).

## Reference paths (`review_gate`, read-in-code via `git grep`, `docs/superpowers` excluded)

Package: `herdr_engineering/review_gate/` (`__init__`, `config`, `coordinator`, `decision`, `entities`, `fingerprint`, `github_app`, `main_verify`, `models`, `notifier`, `pool`, `queue`, `registry`, `review_prompt`, `service`, `skips`, `store`, `trigger`, `worker`). Source importers: `cli.py`, `control_plane/api.py`, `assistant_hub/preconditions.py`, `dashboard_proxy.py`, `federation_sign.py`, `graph_evidence_writer.py`, `graph_merge_gate.py`, `ingest.py`, `intel_assistant.py`, `intel_bridge.py`, `intel_incidents.py`, `intel_webhook.py`, `project_intelligence_api.py`, `repair_gate.py`, `repair_policy.py`, `request_metrics.py`, `fleet_config.py`, `fleet_config_cli.py`, `github_auth.py`, `settings_catalog.py`. Build and CI: `pyproject.toml`, `uv.lock`, `scripts/ci/unit-gates.sh`, `.github/workflows/{agent-communications,build-metrics,cargo-host}.yml`, `deploy/fabric-stack/Dockerfile`, `deploy/control-plane/{README.md,fleet-config.example.yaml}`. Frontend: `packages/{app.js,review-gate-view.js,service-catalog.js,service-catalog.test.js}`, `packages/herdr-web-components/review-gate.test.js`, `tests/playwright/{fabric-routes,motion-hosts,nav-availability,nav-groups,review-gate-page,settings}`. Tests: `tests/review_gate/*` (21), `tests/control_plane/{test_review_gate_api,test_review_gate_reviewer_api,test_ci_repair_rereview_gate,test_repair_gate,test_graph_merge_gate,test_graph_evidence_writer,test_graph_evidence_liveness,test_assistant_hub_preconditions,test_ci_pr_merged,test_ingest,test_intel_incidents,test_repair_policy,test_api,test_service_capabilities,test_t16_herdr_gaps,test_t16_security}.py`, `tests/architecture/test_overlays.py`, `tests/{test_central_config_servers,test_github_auth,test_settings_cli}.py`. Docs: `CHANGELOG.md`, `README.md:677`, `docs/review-gate.md`, `docs/adr/ADR-0008-independent-server-federation.md`, `docs/contracts/{federation-export,lineage-events}.md`, `docs/design/dashboard-refresh/{index,proposal}.html` and two jpgs, `docs/operations/{collaboration-network,lineage-continuity-runbook,lineage-release-checklist}.md`. Historical, left alone: `docs/specs/**` files (about 17) and `docs/superpowers/plans/*review-gate*`.
