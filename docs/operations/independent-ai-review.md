# Independent AI review

> **Deprecated (2026-12-30, Issue #1093):** The host-side polling services (`herdr-always-on-review`, `herdr-ai-review`,
> `herdr-eng-fleet-update`, `autospec-fleet-sync`) are retired. They acted as the operator's GitHub user and shared its
> 5,000 REST calls/hour, which the fleet exceeded. The replacement is: local Opus review before push (`herdr-eng ship`),
> Woodpecker as the only CI, GitHub native auto-merge, and CI deploy. No always-on reviewer, no merge daemon, no update
> timers. Run `herdr-eng fleet retire-pollers` to retire the services on a host.

## Current requirement (2026-11-13): `Opus agent review`

Ruleset 25691548 on the default branch now requires a commit status named exactly `Opus agent review`. The review
automation posts it, on the exact head SHA it reviewed, and nothing else should: `always-on-review.py review ... --post`
runs `claude` with the Opus model against that head and posts `pending`, then `success` or `failure`.

- **The `herdr-always-on-review` systemd user timer (the only path).** `deploy/ci-review/herdr-always-on-review.{service,timer}`
  polls open PRs and reviews any head that has no terminal status. A head with a terminal status is never reviewed twice.
  There is no per-PR Woodpecker workflow: it needed an agent and a wrapper that were never set up, so its check stayed pending on every PR.
  Merge latency: the timer fires every 5 minutes (`OnUnitActiveSec=5min`, plus up to `RandomizedDelaySec`), so a PR merges up to
  about 5 minutes plus the randomized delay after its other gates go green; a pass reviews only once `gates.required` are green and merges in that same pass.
  A shorter interval is safe because `poll` is idempotent and takes the PR lock and the host slot. The cost is one `gh` listing per enrolled repository per run.

Never post the status by hand: a hand-posted `success` is a review nobody did.

Repositories enrolled in the unified pipeline (`.herdr/pipeline.yaml`, see `docs/operations/unified-pipeline.md`) change this at `mode: on`: `herdr-eng ship` reviews locally, this script re-reviews only risky changes, and its merge sweep is the only merger. At `mode: off` and `shadow` (herdr-engineering today) nothing described on this page changes.

- The ruleset is still named "Independent AI review" in the GitHub UI, although the context it requires is now `Opus agent review`.
- Anyone with push access can post a commit status, so the identity of the poster is a convention, not enforced.
  Checked 2026-12-03: there is no `opus-review.token` file on bender, beast or the laptop. The statuses are posted by the
  GitHub App `herdr-engineering[bot]` (`status_app`), and the merge uses bender's `gh` login (see "Merge token check" in
  `docs/operations/unified-pipeline.md`).
- Any push moves the head and makes the status stale. The new `synchronize` event starts a review of the new head.
- The `Independent AI review` check below (`deploy/ci-review/ai-review.py`, a deepseek or qwen model) is **no
  longer required**. The script and timer remain, but their status is advisory.
- Trade-off: the old rule that the reviewer be a different model family from the author no longer holds, because
  Opus reviews Claude-authored PRs. The rest of this page describes the advisory script.

---

# Independent AI review (advisory since 2026-11-13)

The ruleset on `berlinguyinca/herdr-engineering` used to require a commit status named exactly `Independent AI review`.
`deploy/ci-review/ai-review.py` posts it. The script sends the PR's diff to a model from a different family than
the author, chosen from the models `llm.metabolomics.us` advertises. Today that means a deepseek or qwen model
reviews Claude's PRs. The script, not the model, then decides the state. Details are in
`deploy/ci-review/README.md`.

## Running it

```bash
cp deploy/ci-review/ai-review.example.yaml ~/.config/herdr-engineering/ai-review.yaml   # edit repos:, model:
python3 deploy/ci-review/ai-review.py review --repo berlinguyinca/herdr-engineering --pr 160 \
    --config ~/.config/herdr-engineering/ai-review.yaml --dry-run      # read + review, post nothing
python3 deploy/ci-review/ai-review.py review --repo berlinguyinca/herdr-engineering --pr 160 \
    --config ~/.config/herdr-engineering/ai-review.yaml --dry-run --max-chunks 1   # try one chunk
python3 deploy/ci-review/ai-review.py review --repo berlinguyinca/herdr-engineering --pr 160 \
    --config ~/.config/herdr-engineering/ai-review.yaml                # post the status (and comment)
python3 deploy/ci-review/ai-review.py poll --config ~/.config/herdr-engineering/ai-review.yaml
```

Requirements:

- `gh`, signed in as an account that can post statuses and comments on the repo;
- pi's `~/.pi/agent/models.json` with the `metabolomics` provider (its `baseUrl` and `apiKey`);
- PyYAML.

To see which models can be used, list them with `GET {baseUrl}/models`, and set `reviewer.model` to one of the
exact ids.

For unattended runs of this advisory script, install the example user units `deploy/ci-review/herdr-ai-review.{service,timer}`
(`systemctl --user enable --now herdr-ai-review.timer`, and `loginctl enable-linger`). `poll` is idempotent: a
head that already has a terminal status is not reviewed again. Re-run a head by hand with `review`; it posts a
new status and updates the existing comment.

Statuses:

- `pending`: "Review running (model id)".
- `success`: "Approved by \<model id\>: code+security review, 0 blocking (visual review not run)".
- `failure`: "Blocked: N findings — see PR comment (model id)". The comment, marked
  `<!-- independent-ai-review -->`, lists each finding with file:line and why.

If the review itself could not run, nothing terminal is posted and the pending status stays. Causes include a
gateway error after retries, a truncated or malformed answer, and a model that is not advertised; in the last
case no pending status is posted either. `poll` retries that head once the pending status is older than
`poll.pending_stale_minutes` (120). A head that moves mid-review gets nothing; its replacement is reviewed on the
next poll.

## What it checks

- Correctness, security and tests, as the model reports them in `checked`. The status names only the aspects that
  every chunk reported.
- Every blocking finding must cite a file in the PR. A finding on a PR file whose line is not shown in the diff
  still blocks, marked "line unverified". A finding citing a file not in the PR is dropped, and the status says
  "N finding(s) dropped (cited code not in the PR)".
- Independence: the model's family must differ from every model family in the commits' `Co-Authored-By` trailers
  (default author family: claude). This holds for the configured model id and for the model id the gateway says
  answered.

## What it does NOT check

- **No visual review.** There is no screenshot or UI step. The status always says "(visual review not run)", and
  `visual_review: true` is refused. UI changes still need a human or a separate visual check.
- **No tool use, no tests run.** The model reads text and answers; it executes nothing. Running tests is CI's
  job.
- **Skipped files.** Binary, lock and generated files (`skip_globs`) are not reviewed and are listed under "Not
  checked". A PR that has only such files gets no status from this script and needs a human review.
- **Cross-chunk blind spots.** A large PR is cut into 24 KB chunks. Each chunk sees its own diff, plus the full
  text of its changed files at the head SHA: up to 12 KB per file and 24 KB per chunk, with new files excluded
  because the diff already holds them. A bug that spans files in different chunks can be missed.
- **Not a human review.** It is no substitute for one, and it does not approve the PR in GitHub's review sense.

## Always-on review (tier 1 and tier 2)

The always-on process (`deploy/ci-review/always-on-review.py`) adds an advisory `Open-weight pre-review` (pi, open
weights) and the `Opus agent review` (claude, run on every non-draft head without waiting for green checks; the operator approved removing the
green-only gate. Set `gates.wait_for_green: true` in the YAML to restore it: Woodpecker gates, verify and GitGuardian
must then be green, and a `gates.when_present` check such as `ui-gates` only if it exists). Both are configured in YAML only; see `deploy/ci-review/README.md` for backends, pi alias selection and the
security posture.

Pipeline mode on (`.herdr/pipeline.yaml` on the base branch, see `herdr-eng ship`): CI reviews only risky changes.
A head that touches none of the file's `risky_globs` never starts a reviewer; the trusted local review result
approves it. A risky head needs both that local result and CI's own Opus approval, and only a verified `blocking` finding from CI's
review blocks it; other findings are notes in the PR comment and a review with no blocking finding posts success (see
`unified-pipeline.md`, "What blocks a pull request"). The second Codex review is gone: Codex reviews only in place of Opus when
Opus is out of usage, and the status says `Codex fallback: Opus out of usage`. Modes off and shadow keep the old path,
including the second Codex review.

Operating rules:

- A diff over GitHub's 20,000-line limit (`gh pr diff` fails with HTTP 406) is read locally from the review worktree
  instead (merge base to the pinned head), so such PRs are still reviewed.
- Dry-run is the default. Posting needs `post: true` in the config and `--post` on the command line.
- Tier 1 never posts the required context. The ruleset already requires `Opus agent review`; turning on tier 2 posting
  (`post: true` plus `--post`) is a separate operator step, taken after watching dry-run output in `reviews.jsonl`.
- A review that cannot run (timeout, bad JSON, head moved, or gates not green when `gates.wait_for_green` is on) leaves the status `pending`; it is never
  turned green or red by guesswork.
- Install on any host with `gh`, `git`, the `claude` login and pi configured: copy the example config and the
  `herdr-always-on-review.{service,timer}` units, then `systemctl --user enable --now` the timer. The interim host is
  beast; a dedicated node later needs only the same files. Watch it with `herdr-review-pane.example.sh` in a herdr pane.
- Cost: only tier 2 spends Opus tokens, once per head it reviews (every head by default, only green heads with `gates.wait_for_green`); `reviews.jsonl` records cost and duration.

### Fan-out to whiteale, reviewer accounts and out of usage

Added 2026-12-16 (owner: "the reviewer should be running on the whiteale cluster as well, so they can scale"; "if we are
out of usage, we don't shut everything down"). All of it is configuration (`accounts`, `executor`, `usage`, `alerts`
in the YAML, see `always-on-review.example.yaml`); without those keys nothing changes. Code: `review_fanout.py`
(coordinator side) and `review-worker.py` (cluster side, Python 3.9, standard library only).

**One coordinator, many executors.** `poll` stays the only place that lists PRs, claims a head, decides and posts, so
exactly-once holds as before: a review takes the PR's lock and one of `executor.workers` host slots, and a head with a
terminal status is never reviewed again. With `workers > 1` the poll runs that many reviews at once (threads; each git
fetch and `worktree add` on a shared clone takes the clone's lock). With `executor.kind: slurm` each reviewer run (one
per pass) becomes a Slurm job:

1. the coordinator records a claim for the run in `state_dir/fanout.json` (job id, head, deadline), then
2. `git push`es the pinned head into the cluster's mirror and sends the job (model, system prompt, prompt, time cap,
   account kind and secret NAME, never a command line or a secret) over SSH to the gate, a forced command
   (`review-worker.py gate`) that accepts only `ping`, `git-receive-pack` into the mirror (only
   `refs/herdr-review/<id>`), `submit`, `status`, `result`, `cancel` and `cleanup`;
3. the gate checks every field, refuses a secret NAME the cluster does not list, refuses when `max_jobs` of its jobs
   are queued or running (the coordinator then retries later, no strike), and `sbatch`es on partition `low` with
   `--mem`, `--export NONE`, the time cap plus 10 minutes;
4. on a compute node (never the head: `forbidden_hosts`), the job checks out exactly the pinned commit into its own
   scratch directory (no `.git`, symlinks written as plain files, no submodules), reads the account's secret from
   `~/.config/herdr-engineering/secrets/<NAME>` (0600, the node's home), and runs the same read-only `claude`
   command line as here (`review-worker.py` builds it; a test holds it equal to `herdr_engineering/ship/reviewer.py`)
   with a scrubbed environment, private `HOME`/`TMPDIR`/`CLAUDE_CONFIG_DIR` and the secret as
   `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` only. The result (exit status, stdout, stderr tail, the secret
   replaced by `[REDACTED]`) is written 0600 next to the job and the scratch directory is removed;
5. the coordinator polls `status`, reads `result`, then `cleanup`s the job and drops the claim. The verdict is parsed,
   checked and posted here exactly as for a local run.

A coordinator that dies while a job runs leaves its claim; the next pass on that head adopts the job (whatever pending
status the dead run posted) instead of submitting a second one. A claim past its deadline is cancelled and the head is
reviewed afresh. An adopted job is booked to the account it was submitted with; a claim whose job never reached the
cluster (killed between claim and submit) is submitted afresh. A job still pending after `queue_timeout_s`, a busy or unreachable cluster, is no strike against the
PR (no cooldown).

Why the coordinator stays on bender: it holds what posting needs (the GitHub App key for `status_app`, the `gh` login
for merges, `state.json` and `reviews.jsonl` with the cooldown and budget history) and its work is light; the
whiteale head is failover-only and runs nothing but the gate, and running the coordinator as a Slurm job would put the
App key on shared storage and make the one place that posts depend on queue time. It can move later: it needs only
this checkout, the config and those credentials.

whiteale gotcha (measured 2026-12-16): the head's `/home` is its local disk, the nodes' `/home` is BeeGFS, which the
head sees as `/mnt/beegfs/home`. Every path in the worker's config (jobs, mirrors, secrets, the `claude` binary and the
script itself) is therefore the `/mnt/beegfs/home/...` path, valid on both. Jobs also took about 30 s each on top of
their work (probe jobs 18521, 18525, 18528, 18529), so a review on Slurm takes about 30 s per pass longer than here.

**Accounts.** `accounts:` lists reviewer credentials, tried per run: `failover` (config order) or `round_robin` (least
recently used first). `login` is this host's own `claude` login (local executor only; it is never sent to the
cluster); `oauth_token` is a `claude setup-token` token of a (second) subscription; `api_key` is an Anthropic API key,
normally with `daily_budget_usd` (counted in `state_dir/accounts.jsonl` from the cost claude reports). An account that
reports a usage limit is skipped for `usage.retry_minutes` and the same review goes on with the next account. Locally a
token account runs with a private `CLAUDE_CONFIG_DIR`, so the host's stored login is never used for it. Which fallback
is enabled (second subscription, API key with a cap, or Codex, which still stands in for Opus only on risky heads at
pipeline mode on) is the owner's decision; the API-key path is implemented and stays off until an account of that
kind is listed and enabled.

**Out of usage degrades, it does not stop.** When every account is out (a run hit the limit, or all are marked):

- the head that hit it, and every later head in that poll and in later polls that needs a reviewer, gets a pending
  `Opus agent review` status "Reviewer out of usage since YYYY-MM-DD HH:MMZ, retrying" (once per head and outage) and
  is remembered, so the first poll with quota reviews it whatever pending status it carries;
- heads that need no reviewer are still decided: at pipeline mode `on` a non-risky head with a clean local result is
  approved and merged as usual, and a risky one gets Codex in place of Opus as before;
- an alert is raised once per outage and once on recovery: a row in `state_dir/alerts.jsonl` and the log always, a
  herdr toast (`alerts.herdr_toast`, the supervisor's `herdr notification show` sink) and `alerts.command` (gets the
  row as JSON on stdin) when configured.

**Observability.** Each poll writes one summary line to the log and `state_dir/poll.jsonl`: heads in scope, oldest
wait, reviews run, workers and the most busy at once, the executor, each account's state (available, out of usage
until, daily budget used) and since when the reviewer is out of usage. `reviews.jsonl` rows carry `usage.account` and,
for Slurm, `usage.node`. `poll.jsonl` is the source for a ci.mcp view later.

**Capacity.** Measured on bender 2026-12-09..17 (520 Opus reviews): median 138 s, p90 214 s per review. On Slurm add
about 30 s per pass (2 passes configured): about 200 s, so roughly 18 reviews an hour per worker: 4 workers about 70/h,
8 about 140/h, against about 10/h today. Raise `poll.max_per_run` with the workers (about 4 x workers), or a run stops
early. Quota, not workers, is the real limit (0 reviews on 2026-12-07..08 and 12-13..15): more workers spend a
subscription's allowance faster, so add accounts before adding workers.

**Enable (owner steps; nothing of this is live).**

1. On a machine with a browser, for each subscription that should review: `claude setup-token`, then put the token on
   whiteale (BeeGFS home, as the nodes see it) by name, never on a command line:
   `ssh <whiteale-head> 'umask 077; mkdir -p /mnt/beegfs/home/$USER/.config/herdr-engineering/secrets && cat > /mnt/beegfs/home/$USER/.config/herdr-engineering/secrets/REVIEW_CLAUDE_OAUTH_TOKEN_1'`
   (paste, Ctrl-D), or add it to the Ansible vault as `vault_review_workers_secrets` (preferred: rebuildable).
   For an API key: the same with `REVIEW_ANTHROPIC_API_KEY`.
2. On bender: `ssh-keygen -t ed25519 -N '' -f ~/.ssh/herdr_review_gate -C herdr-review-gate`; put the public key into
   `review_workers_coordinator_pubkey` (fiehnlab-slurm-cluster, `group_vars/head.yml`), list the secret NAMEs in
   `review_workers_allowed_secrets`, set `review_workers_worker_ref` to the herdr-engineering commit that holds
   `deploy/ci-review/review-worker.py` (and its sha256), then converge
   `ansible-playbook playbooks/review-workers.yml --check --diff` and without `--check`.
3. Check the gate from bender: `ssh -i ~/.ssh/herdr_review_gate <user>@<whiteale-head> ping` answers
   `{"ok": true, "jobs": 0, ...}`.
4. On bender, in `~/.config/herdr-engineering/always-on-review.yaml`, add `accounts:` (the NAMEs from step 1), set
   `executor: {kind: slurm, workers: 4, slurm: {host: <user>@<whiteale-head>, max_time_s: 7200}}` (`max_time_s` = the
   role's `review_workers_max_time_s`; a tier `time_cap_s` above it is refused at load), `usage: {retry_minutes: 30}`,
   `poll: {max_per_run: 16}`, `alerts: {herdr_toast: true}`; update bender's checkout
   (`~/fleet/herdr-engineering`) to a commit with this change. Then one forced review of a test PR:
   `python3 ~/fleet/herdr-engineering/deploy/ci-review/always-on-review.py review --repo OWNER/NAME --pr N --tier tier2 --config ~/.config/herdr-engineering/always-on-review.yaml --force`
   (dry run, no `--post`) and read its `reviews.jsonl` row (`usage.node` names a compute node). The timer picks the
   config up on its next run. To fall back, set `executor.kind: local` (the accounts keep working here).

### Prompt v2, passes and replay

Both tiers now get the operator's project rules and a review checklist (`deploy/ci-review/review-checklist.yaml`). A blocking finding must quote evidence that exists in the diff or the pinned file, otherwise the script downgrades it to a note. Tier 2 can run several focused passes (general, tests, security, migrations in the example config), which multiplies cost and time; `passes: []` restores one review. `always-on-review.py replay` scores a tier against a corpus of PRs with known outcomes, posts nothing, is resumable and runs one case at a time; the intended corpus is thousands of PRs across the org's repos, built with `corpus build`. Details: `deploy/ci-review/README.md`.

## Limits: advisory strength

- **Prompt injection.** The diff, the PR title and body, and the file contents are untrusted. The model has no
  tools, files, network or key, so an injection can only skew its verdict text. The mitigations:
  - the content sits in the user message between random fences, labelled as data, and never in the
    instructions;
  - the answer must match a strict schema, or the run fails;
  - the poster decides the state, drops findings on files outside the PR (and says so), and lets the model narrow
    its claims but never widen them;
  - one failed chunk fails the whole run.

  None of this stops a successful injection from producing "0 blocking". Treat `success` as "an independent
  model found nothing", not as proof.
- **The key lives on the host that runs the script.** It is read from `~/.pi/agent/models.json` and sent only
  as the `Authorization` header, to that provider's https `baseUrl` host. Redirects are not followed. The key is
  redacted from every message.
- **Plain http to a tailnet node is an explicit opt-in.** `reviewer.allow_plain_http_hosts` takes exact IPv4
  literals in `100.64.0.0/10`, for example `["100.64.8.6"]` for pi's `development` provider
  (`http://100.64.8.6:8390/v1`). Hostnames, IPv6, public addresses and other private ranges are refused, and so
  is a tailnet IP that is not listed. The default is empty: https only. With a listed host:
  - the key, the diff and the verdict cross the tailnet as plain HTTP. WireGuard still encrypts the link between
    the two machines, but anything on either end can read them: a proxy or sniffer on the reviewing host, the
    node's own process and logs, and any tailnet member that the ACLs let reach that port;
  - a tailnet address is only as trustworthy as the tailnet's membership and ACLs. If another device takes over
    that IP, it receives the key.

  It is acceptable when the node is a lab machine on our own tailnet, the key is a per-node key for that gateway
  only (not the `llm.metabolomics.us` key), and https is not available. One example is the 2026-10-23 review of
  PR #160 while `llm.metabolomics.us` was down. It is not acceptable for a key that also opens a public gateway,
  or for an IP the tailnet ACLs expose to devices we do not run. Remove the entry when https is back.
- **The gateway is shared, and its capacity comes and goes.** Chunks run one at a time. Measured on 2026-10-22
  against PR #160 (40 files, 36 chunks at 24 KB):
  - with thinking off (the default), deepseek answered in 15 to 31 s per chunk;
  - with thinking on, it spent all 32,768 tokens reasoning and never answered (`finish_reason=length`);
  - a 64 KB prompt was still reasoning after 13 minutes;
  - routes sometimes ended mid-answer (`upstream_transport_error`), and qwen's single slot answered 429;
  - for a while the gateway advertised no models at all.

  Route failures and 5xx responses are retried with backoff; 429s are waited out for up to `reviewer.busy_wait_s` (1800 s) without using the retries. A stream that closes unfinished (no `[DONE]`,
  no `finish_reason`) is retried the same way. A model that is not advertised fails the run before anything is
  posted.
- **qwen on the `development` provider.** That provider sets `compat.thinkingFormat: qwen-chat-template`. pi then
  sends `chat_template_kwargs.enable_thinking`, which is the switch this script already sends, so no other switch
  is needed. Measured on 2026-10-23 against qwen3.8-27b: 0 reasoning tokens with the switch, and about 670
  characters of reasoning without it. A top-level `enable_thinking: false` was ignored. In those probes the
  answer named `qwen3.8-27b-vision-c120k-2x`, not the requested
  `qwen3.8-27b-modality-text-ctx-c128k-quant-q4_k_m`; the id depends on which backend serves the request. Any
  qwen id keeps independence, and the status names the id that answered.
