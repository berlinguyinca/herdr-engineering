# CI and reviews in HerdR

CI and Reviews are native navigation pages with the same outcome tabs, project grouping and detail treatment as Missions and Sessions. Overview contains compact summaries. Related links carry repository/revision or explicit mission/session references; a port or working-directory basename is never proof of association.

## Woodpecker

The connector targets the installed Woodpecker v3.18 API. It discovers the authenticated user's repositories, checks recent pipelines in a single background poll, retains last-known runs on failure, and reports discovery progress, per-repository errors, freshness and authentication failure separately. A pending/running pipeline is not declared stalled just because time passes. Logs use the stored log API, are bounded and redacted, and retain a link to the full provider output.

The Woodpecker address and personal access token live in the `ci` section of the central fleet config (`herdr-eng fleet config init` asks for them; file mode 0600). The token inherits its user's access; use an appropriately restricted account. The browser never receives it.

`deploy/control-plane/deploy.sh` mounts the central file read-only into the web container; no separate credential file or compose override is needed.

Retry/cancel are disabled unless `control_plane.ci_actions: true` is set in the central fleet config. When enabled, they still require HerdR's operator role and Woodpecker push permission. The correct upstream operations are POST restart and POST cancel; cancel does not delete pipeline history. Runner inventory is optional and requires additional upstream privileges. Missing runner permissions do not disable repository monitoring.

Shared projects can span repositories: `HERDR_ENGINEERING_PROJECT_REPOS_FILE` points to a JSON object mapping canonical identities to a common project ID, for example `{"github.com/team/frontend":"product", "github.com/team/backend":"product"}`. Defaults preserve the full forge/repository identity. Provider numeric IDs distinguish equal repository names on different forges.

## Plannotator

Plannotator owns the review UI and decisions. HerdR retains review subjects, immutable plan/revision links, runtime addresses, host liveness and outcome receipts in its existing PostgreSQL event log. The actual upstream CLI runs on the host owning the work; no arbitrary repository commands are executed by the web server. Its dynamic ready URL is advertised to HerdR and opened through the native review inspector.

The host launcher and exact usage are documented alongside the implementation. A missing/expired launcher heartbeat means the runtime is stale, not that a reviewer has stopped thinking. A changes-requested decision is a review outcome; it is not an execution failure or an approval for a different revision.

## Merge gating: PR plus main, and main's own run

Branch protection `strict` ("branch must be up to date") is removed. It forced a rebase and a fresh ~45-minute run after every other merge. The two guarantees it gave are now made by CI itself:

- **A pull request run tests PR + current main.** Woodpecker checks out only the PR head, so each PR pipeline (`unit-gates`, `ui-gates`, `artifact-handoff`, `structural-gates`) runs `scripts/ci/integrate-main.sh` right after `checkout` (after the `freshness` guard). On a `pull_request` event it fetches `origin/main` and merges it into the checked-out head with a throwaway identity; if main is already contained it does nothing; on a conflict it aborts, names the conflicting files and fails with "rebase or merge main into your branch". Push, cron and manual runs skip it. `CI_COMMIT_SHA` is never rewritten, so the freshness guard and the applicability diff (`git merge-base`, so it still sees exactly the PR's changes) behave as before. The merge is throwaway; what lands on main is still GitHub's squash of the PR.
- **Every push to main runs the full suite, sharded.** The same three workflows as a pull request (`.woodpecker/unit-gates-shard-{1,2,3}.yml`, event `push` branch `main`, cluster `hive-heavy`, concurrency limit 1 per shard) plus the `unit-gates` aggregate run on the commit as pushed (`integrate-main` and `applicability` are no-ops on a push; a superseded push writes `.ci-main-superseded` and every step skips). It replaced the unsharded `unit-gates-main.yml` (43 min median). There was no documented reason for it to stay unsharded. The contexts are not required checks.

In repositories not enrolled in the unified pipeline, merges are made with `gh pr merge --auto --squash`: GitHub merges when the required checks are green, without an up-to-date branch.

Repositories enrolled in the unified pipeline (`.herdr/pipeline.yaml`) at `mode: on`, herdr-engineering once cut over, are merged by CI only (`gh pr merge --squash --delete-branch --match-head-commit <sha>` from the merge sweep); nobody arms auto-merge there. See `docs/operations/unified-pipeline.md`.

### A "superseded by newer push" run on main

Pushes to main queue (limit 1). When a queued run starts, `scripts/ci-pipeline-freshness.sh` compares its commit with `git ls-remote origin refs/heads/main`. If main has moved, the run prints `superseded by newer push`, writes `.ci-main-superseded` and exits 0, so the pipeline ends green and no false critical "CI failed - herdr-engineering main" appears while the newer head's run (~45 min) is in progress. The `unit-gates` step sees the marker, skips: a green superseded run does not mean its commit was tested. Only the newest head's run carries a verdict. A superseded pull-request run is unchanged and still fails (exit 1) so the newer PR pipeline is the one that counts.

### Pull requests opened before this landed

Woodpecker reads the pipeline YAML from the PR head, so an open PR forked before the `integrate-main` step existed has no such step and tests only itself. Rebase or merge main into every such PR before branch protection `strict` is turned off.

### A repository posting no checks at all

When branch protection requires `ci/woodpecker/pr/*` but a PR shows **zero** checks, the server is usually fine and the repository has lost its GitHub webhook. With no webhook GitHub never notifies Woodpecker, so the pipeline YAML is never fetched, no config is cached and no pipeline is created. Checks already posted for an unchanged head still count towards branch protection, so only PRs that need a new run are blocked.

Diagnose before touching branch protection. The hook must be present *and* active *and* subscribed to `pull_request`; an inactive hook or one missing that event produces the same zero-check symptom:

```bash
gh api --paginate "repos/OWNER/REPO/hooks" --jq 'def first($s; $sep): (($s | split($sep))[0] // "");
def lastof($s; $sep): (($s | split($sep)) | last // "");
def pathof($s): (($s | split("/")) | .[1:] | join("/")) // "";
def is_scheme($s): ($s | test("^[A-Za-z][A-Za-z0-9+.-]*$"));
def parts($u):
  (if ($u | type) == "string" then $u else "" end) as $s
  | first(first($s; "?"); "#") as $noquery
  | ($noquery | split("://")) as $sc
  | (if ($sc | length) > 1 and is_scheme($sc[0]) then true else false end) as $has_scheme
  | (if $has_scheme then ($sc[1:] | join("://")) else $noquery end) as $rest
  | (first($rest; "/")) as $authority0
  | (lastof($authority0; "@")) as $authority
  | ($authority | split(":")) as $acolons
  | { scheme: (if $has_scheme then ($sc[0] // "") else "" end),
      host: ((($acolons[0]) // "") | ascii_downcase),
      port: (if ($acolons | length) > 2 then "malformed" elif ($acolons | length) == 2 then $acolons[1] else "" end),
      path: ("/" + pathof($rest)) };
.[]
  | (.config.url // "") as $u
  | parts($u) as $p
  | select($p.host == "ci.metabolomics.us")
  | { id: .id, active: .active, events: ((.events // []) | join(",")),
      scheme: $p.scheme, host: $p.host,
      port: (if $p.port != "" then $p.port
             elif ($p.scheme | ascii_downcase) == "http" then "80"
             elif ($p.scheme | ascii_downcase) == "https" then "443"
             elif $p.port == "malformed" then "malformed"
             else "n/a" end),
      path: $p.path }'
```

The query and fragment are stripped from the whole URL before anything is split on `://`, so a query holding an absolute URL cannot be mistaken for a scheme separator: `ci.metabolomics.us?x=a://b@c/p` would otherwise report host `c`. A scheme is only reported when the text before `://` is itself scheme-shaped, so a `://` inside a path does not become a separator: `ci.metabolomics.us/a://b` reports host `ci.metabolomics.us` and path `/a://b` rather than hiding the hook. That matters separately: for a scheme-less hook such as `ci.metabolomics.us/api/hook?access_token=SECRET`, a bare hostname matches a scheme-shaped token regex, so an unbounded scheme field would print the whole URL — credential included — as the scheme. Gating on a real `://` makes that hook report an empty scheme instead, which is the correct reading: it has none.

The query is removed before the authority is parsed. Otherwise a query can land in the port field — `https://ci.metabolomics.us:8443?x=a/b` reports port `8443?x=a` when parsed the other way round. Userinfo is stripped too, since reading the port first turns the password of `https://u:p@ci.metabolomics.us:8443/…` into the port.

An authority with two colons is reported as `malformed` rather than silently truncated to its first port, so `https://ci.metabolomics.us:8443:9/x` cannot be read as a healthy hook on 8443.

An explicit port is always shown as configured. Only when the port is *omitted* does the scheme decide: `http` defaults to 80, `https` to 443, and any other scheme to `n/a`, because `ssh://ci.metabolomics.us/x` is not a TLS endpoint and printing 443 for it would invent a port that was never configured. `ssh://ci.metabolomics.us:22/x` still reports 22.

Output is an object of scheme, host, port, path and events, never the URL. The scheme is printed because it selects the default port and identifies the listener: a hook on `http://` is not the HTTPS endpoint Woodpecker serves, and without it the two are indistinguishable in the output. The hook URL carries `?access_token=` holding a token signed with the repository's secret, so emitting `.config.url` publishes a credential into a terminal, ticket or log. The default port follows the scheme, so `http://` yields 80 rather than 443, and a hook at the host root reports path `/` instead of aborting the diagnostic. Every indexed split is guarded, so a hook with a missing, null or non-string URL is skipped rather than fatal — one malformed entry must not hide the valid hook, and `split("?")` on an empty string yields `[]`, whose first element is null.

This reports host, port, path and events without ever emitting the URL. That matters: the hook URL carries `?access_token=` holding a token signed with the repository's secret, so printing `.config.url` verbatim publishes a credential into a terminal, ticket or log.

The expression strips userinfo, the scheme and the query rather than splitting on `/` alone. Each part is load-bearing: splitting only on `/` accepts `https://ci.metabolomics.us:8@evil.org/x`, reading the port before stripping userinfo reports the password of `https://u:p@ci.metabolomics.us:8443/…` as the port, and keeping the query lets `https://ci.metabolomics.us?x=a/b` report `b` as the endpoint. The default port follows the scheme, so `http://` yields 80 rather than 443.

Matching the host is not enough on its own: a hook on the Woodpecker host pointed at some other path delivers nothing to CI, so read the path too and expect `/api/hook`. A wildcard subscription counts as subscribed. GitHub accepts `events: ["*"]` in place of an explicit list and then delivers pull request events, so a hook showing `events=*` is subscribed and must not be reported as an event mismatch. Subscribed is not the same as wired: subscription says nothing about whether the hook is active or aimed at the right endpoint. Host, port, scheme and path together show the hook is *addressed* to Woodpecker's endpoint. That is a configuration check, not proof of delivery: only a recorded delivery for a fresh event shows GitHub actually sent one. A wildcard alone settles only the event question.

`--paginate` matters: without it only the first page is fetched, so an empty result is not proof of a missing webhook on a repository with many hooks. An empty result means no Woodpecker webhook only if the request itself succeeded. A failed call — expired token, rate limit, wrong owner — also prints nothing, so check the exit status before drawing any conclusion from an empty result. A paginated call can also print earlier pages and then fail, so a *non*-empty result is not proof of completeness either — a matching hook on page one does not rule out another on a later page. Given a fully successful call, the result still assumes the host is spelled in a form this expression normalises (a trailing DNS root dot is not); eyeball the unfiltered listing before concluding, keeping the same redaction, because an unfiltered `.config.url` carries the hook token. If a hook is listed, check `active` and the event list, then generate a fresh event (push a commit, or close and reopen the PR) before reading the deliveries — a *missing* delivery only means something once you know GitHub had an event to send while the hook was active; an empty log on an idle repository proves nothing. If the event was generated and no `pull_request` delivery appears, that is a delivery problem the presence probe cannot see.

Confirm the server is healthy by asking whether *other* repositories are still building; a shared Woodpecker instance keeps working while one repository is silent. Two traps worth knowing, both hit while diagnosing this on 2026-12-13:

- **The server journal is sparse, not stale.** `woodpecker-server` logs errors and notable events, not a line per pipeline: one day produced 279 journal lines against 107 pipelines, with the log silent for hours while pipelines ran throughout. A quiet journal is weak evidence in *both* directions — it does not mean the server stopped, and it does **not** mean the webhook path is healthy, because a missing webhook is itself the failure that leaves nothing to log. Use it only for what failed; the pipeline rows establish what ran and the check list establishes what posted.
- **`token is unverifiable: error while executing keyfunc: sql: no rows in result set` is noise, not this fault.** Those lines continue while other repositories' pipelines succeed. They are not evidence of database corruption, and an empty `configs` table for a repository is a *consequence* of the missing webhook, not a cause.

The webhook carries a hook token signed with the repository's `hash`; re-registering the repository through the Woodpecker UI is the durable fix, since Woodpecker then owns the secret. Hand-signing a token to recreate the hook works, but a later repository re-sync can silently clobber it.

PRs opened before the webhook returned do not re-fire on their own. Close and reopen them (which emits a `pull_request` event) rather than pushing an empty commit, so no throwaway commit enters the history.

### CHANGELOG merges

`.gitattributes` sets `CHANGELOG.md merge=union`, so two branches that add different bullets under `## [Unreleased]` merge with both lines kept. The union driver applies to local merges, including the CI integrate step; it does not apply to GitHub's server-side merge button, which can still report a conflict.

The CI merge sweep merges through GitHub (`PUT /repos/{slug}/pulls/{number}/merge` with `merge_method: squash`, in `herdr_engineering/review_gate/github_app.py`), so a CHANGELOG conflict still blocks it. Pull requests therefore add a fragment file under `changelog.d/` instead of editing CHANGELOG.md (see `changelog.d/README.md`); `scripts/changelog.py collect` folds the fragments into CHANGELOG.md at release time, and `check` runs in the unit tests.

## Verification boundaries

Automated contract tests verify denied permissions, correct action HTTP methods, log decoding/redaction, snapshot failure retention, single-flight progress, durable receipt replay and native UI outcomes. Live validation uses read-only CI calls. Retry/cancel are never fired simply to test connectivity, and test plan approval is not approval of product code.

## Stability, tests and rendered pipelines

The CI page includes retained run outcomes and measured durations, success rate (successful / passed-or-failed runs), latest test inventories by repository and branch, count changes and history, current failing tests with recurrence/first failure/last pass, and slow tests. Inconsistent outcomes require both passed and failed observations on the same revision; they are investigation evidence rather than a claim that environments were identical. Repository, branch, period and search filters scope the reports independently of outcome tabs.

Selecting a run from the original run list gives its pipeline the page width and temporarily hides the retained metrics overview. The project-health tree can instead share the width with the selected pipeline. Reported dependencies render as arrows with parallel branches; when the provider omits dependencies, workflow groups explicitly state that execution order is unknown. Failed steps are red, successful steps green, and running, queued, skipped and blocked steps retain text labels. Select a step for bounded logs. The test table shows the latest report attempt with search and pagination; report attempts remain inspectable.

Publish structured JUnit reports using the [CI report upload guide](ci-test-reports.md). Missing reports remain distinct from zero tests. History is a bounded observation window, not a complete provider backfill: up to 200 reports and 2,000 run observations, with a 16 MiB budget per kind. Report publication and observed run changes use the existing durable event sink when configured; without it, the UI explicitly identifies memory-only storage. Durable-sink failures leave observations retryable and surface a partial-history warning. Restart recovery replays retained evidence from the event log.

## Run-time histograms and project/language averages

Open **Run durations · histograms, project & language averages** on the CI page. It shows successful-run duration distributions and mean execution time by project and current primary repository language. Each group includes its sample count; **Chart data** provides all groups, exact histogram counts, mean, median and nearest-rank p95. Plots show the ten groups with the highest means. Small samples do not provide reliable tail estimates.

Measurements run from provider start to finish, include setup/build/test/cache work, and exclude queued time. These are pipeline execution times, not compile-only benchmarks. Failed, canceled, skipped, active and invalid-duration runs are excluded from these successful-run statistics. Provider/repository/run identity removes duplicate observations. Repository, branch, period, search, mission and session filters apply across outcome tabs.

Language comes from explicit provider repository metadata or the existing cached GitHub primary-language discovery. It describes the repository today, not every build step or the language at a historical revision; missing metadata remains **Unknown**. Discovery stays in the background and CI handlers do not make per-repository GitHub requests. Statistics cover the displayed bounded observation window, with retention, stale, partial and memory-only warnings preserved; they do not claim complete historical coverage.

## Project health heatmap and PR tree

The CI page starts with a project-by-time heatmap. Choose **Last 24 hours**, **Last 24 runs**, **7 days**, **14 days**, or **30 days**. Hourly history covers the exact trailing 24 hours split at UTC hour boundaries; edge hours can be partial. Daily windows include today. Last 24 runs means the latest 24 matching provider runs for each project, with no date cutoff; its columns are ordinal positions rather than shared dates.

Default-branch builds are selected initially. Pull requests and All runs are explicit scopes; a PR targeting main is not silently counted as a main-branch push. The provider must report a default branch. Search, branch, route repository/mission/session context, and failures-only filtering remain explicit. Saved window/scope/search preferences and tree expansion survive navigation; a selected last-run cell stays pinned to its provider run when newer runs arrive.

Green means successful completed runs without failures; red means failed runs without successes; amber means both. Active runs have a blue marker. Canceled, skipped and unknown outcomes remain distinct from pass/fail. Complete empty buckets represent no activity; incomplete buckets are marked with question marks or dashed coverage borders. Hover or focus a cell for exact counts and UTC boundaries, or open the accessible exact-count table. Coverage issues identify provider errors, incomplete inventory, pagination validation or safety limits.

Select a cell to narrow the tree. Expand **project → PR or branch → run**, then choose a run to open the existing pipeline. Workflow and step details load for the selected run, not for every project. PR association requires explicit provider evidence; missing identity is labeled unavailable. Parent rows distinguish the latest outcome within the selection from failures anywhere in that selection. Closed tree groups do not render run descendants; open groups page 100 rows at a time. Use Tree + pipeline, Tree only or Pipeline only to allocate space; the original run list opens the wide inspector.

`GET /api/v1/ci/history` is a viewer-readable background projection separate from durable JUnit report storage. It reads bounded pages from Woodpecker, revalidates pagination boundaries and exposes per-repository coverage. The history cache is **memory-only** and rebuilds after a restart; this does not remove durably stored test reports. Limits are 500 repositories, 60 pages/3,000 runs per repository, 20,000 total runs and 16 MiB of serialized run rows. Limits describe serialized data rather than total process memory. Safety limits, provider errors and missing dates never imply complete history. Existing completed prefixes normally refresh their head page; retained nonterminal pages are rechecked, and older outcomes are rescanned after five minutes. Live provider detail remains the authority for an individual run. The `pipelines` list is paged: `limit` (default 1000, max 2000) and `offset` select a window, and the reply carries `pagination` (`total`, `limit`, `offset`, `next_offset`, `truncated`); `repos` and `coverage` are repeated on every page. Clients that send no parameters get the first 1000 runs and must follow `next_offset` for the rest (the web client does this automatically).

## Which commits an agent produced

The agent detail page's story lists the CI runs and pull requests the server can attribute to that agent, or says "No commit link recorded" with the reason. `GET /api/v1/sessions/<id>/commits` derives this read-only from records the server already holds (never from terminal contents): a run is linked when its revision equals the commit the agent reported (`match: commit`), or when it is on the agent's branch in its repository and was created while the agent worked (its first report to its last report plus 30 minutes, or until now while active), and no other agent worked on that repository and branch at an overlapping time (`match: branch_window`). Pull-request records follow the same rule. Shared branches (main, master, ...) and contested branches are `ambiguous` and link nothing unless the agent's own reported commit matches exactly.
