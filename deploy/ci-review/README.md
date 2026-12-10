# ci-review: the `Independent AI review` status

> As of 2026-11-13 the required status is `Opus agent review`, posted by `always-on-review.py`, run by the `herdr-always-on-review` systemd user timer (the only path; the status token is a 0600 host file); this script's status is advisory. See `docs/operations/independent-ai-review.md`.

The repository ruleset used to require a commit status named exactly `Independent AI review`. `ai-review.py` posts it.
Before this script, the operator posted it by hand. Operator guide: `docs/operations/independent-ai-review.md`.

```
ai-review.py review --repo OWNER/NAME --pr N [--config FILE] [--dry-run [--max-chunks K]]
ai-review.py poll   [--repo OWNER/NAME ...] [--config FILE] [--dry-run]
```

Files:

- `ai-review.example.yaml`: every configuration key and its default. Configuration is YAML plus CLI flags; there
  are no new environment variables.
- `herdr-ai-review.service` and `herdr-ai-review.timer`: example `systemd --user` units that run `poll` every 5
  minutes. Nothing installs them.

## The reviewer

The reviewer is a model that the pi provider's OpenAI-compatible gateway advertises. By default that is
`llm.metabolomics.us`, through the `metabolomics` provider in `~/.pi/agent/models.json`. The script calls
`POST {baseUrl}/chat/completions` itself: one request per chunk, no tools, no files, no harness.

The model is chosen with `reviewer.model` and must be an exact id from `GET {baseUrl}/models`. The default is
`deepseek_v4-flash-modality-text-quant-mxfp4`. It is checked as advertised before anything is posted, and its
family (deepseek, qwen, ...) must differ from the author's.

**The key.** The script reads `apiKey` from that provider. It accepts a literal or `$NAME`/`${NAME}`; a `!command`
is refused, and nothing from models.json is run.
- It is sent only as `Authorization: Bearer …`. That is what pi's OpenAI client sends, whether or not
  `authHeader` is set.
- It goes only to the `baseUrl` host, over https with TLS verified. `http.client` is used, so no redirect is
  followed (a 3xx fails the chunk) and no proxy from the environment is used.
- Plain http is an explicit opt-in: `reviewer.allow_plain_http_hosts` lists exact IPv4 literals in the tailnet
  range `100.64.0.0/10`. Only a baseUrl `http://<listed ip>[:port]/path` is then accepted. A hostname, IPv6, a
  public address, another private range (10/8, 172.16/12, 192.168/16, loopback) or a non-canonical literal is
  refused at config load; a tailnet IP not in the list is refused too. The default is an empty list: https only.
  See `docs/operations/independent-ai-review.md` for what that costs.
- It is never written to a file, argv, the environment, a log, a prompt, a comment or a status. It is redacted
  from every message the script prints, including gateway error bodies that echo it.
- The baseUrl must be `https://host[:port]/path` (or the allowed `http://` form above), without credentials or a
  query. A provider with custom
  `headers` is refused.

**One request.**
- There are two messages. The `system` message holds the instructions. The `user` message holds everything from
  the PR between two random fence lines: title, description, file list, diff, and the full-file context.
- `response_format` is `json_schema`, the strict verdict schema; the gateway accepts it.
- `max_tokens` is 32768. Thinking is off by default (`reviewer.thinking: false` sends
  `chat_template_kwargs.enable_thinking=false`). With thinking on, deepseek spent all 32768 tokens reasoning on
  24 KB chunks and never answered (`finish_reason=length`); with it off, it answered in 15 to 30 s per chunk.
  The same switch is what pi sends for `compat.thinkingFormat: qwen-chat-template`; on the `development`
  provider's qwen3.8-27b (llama.cpp) it gave 0 reasoning tokens, while a top-level `enable_thinking: false` was
  ignored (2026-10-23).
- A stream that closes with neither `[DONE]` nor a `finish_reason` (seen: a node answering 200 with an empty
  stream) is retried like a 5xx.
- `stream: true`. The gateway ends a request that produces no tokens for a while (`inference_idle_timeout`), and
  reasoning tokens keep a slow answer alive. Only `content` deltas count as the answer; `reasoning_content` is
  ignored.
- `finish_reason=length` or an empty answer is retried once, then the chunk fails.
- 5xx and connection errors are retried 4 times, with a backoff of 5 s doubling each time. A `Retry-After`
  header wins, capped at 60 s.
- 429 means the model's single slot is taken (deepseek and qwen serve one request at a time; another review may
  hold the slot for minutes). It is waited out separately, for up to `reviewer.busy_wait_s` (default 1800 s) in
  total, and does not use up `retries`. If the gateway stays busy past that, the run fails and posts no terminal
  status; `poll` retries the head once its pending status goes stale.
- The answer's `model` field must also be of an independent family. The status names that id.
- Chunks run one at a time (`reviewer.parallel: 1`), because the gateway is shared.

## What one review does

1. **Pins the head.** It reads the PR (`gh pr view`), including its head SHA and the commit messages. It reads
   the diff (`gh pr diff`), then reads the head again. If the head changed, it stops. It reads the head once more
   before the comment and once more before the status. If the head moved at any point, it posts nothing for either
   SHA; the next `poll` reviews the new head.
2. **Checks independence.** The author families come from the `Co-Authored-By:` trailers, using the same table as
   the model ids: claude, codex/openai, gemini, qwen, deepseek, llama, mistral, glm, kimi. With no trailer, the
   author is `author_default_family` (`claude`). The run is refused, posting nothing (exit 2), when the model's
   family is unknown or is one of the author families.
3. **Chunks the diff.** Files are grouped in path order under `chunk_bytes` (24 KB). A larger file is cut at hunk
   boundaries, then at line boundaries, and each piece keeps the file header and gets correct `@@` line numbers.
   Binary files and files matching `skip_globs` (locks, minified, generated, images, archives) are not sent. Each
   one is listed under "Not checked". A diff with nothing left to review is never approved: the run fails and
   nothing is posted.
4. **Adds context.** For each changed file in a chunk, it adds the file's full text at exactly the head SHA
   (`gh api …/contents/PATH?ref=SHA`). New files are skipped, because the diff already holds all of them.
   - Each file is cut at `context_bytes_per_file` (12 KB), and a chunk's context at `context_bytes_per_chunk`
     (24 KB), so a request stays at about 48 KB plus the PR body. That is about 15k tokens, well inside the
     262,144-token context of one slot. The real limit is time: a reasoning model's thinking grows with the
     prompt. On the gateway, 16 KB prompts answered in 1 to 3 minutes, while a 64 KB prompt was still reasoning
     after 13 minutes.
   - A file that cannot be fetched is noted under "Not checked"; it does not fail the run.
5. **Parses each verdict strictly.**
   - The answer must be one JSON object with exactly `blocking`, `minor`, `checked` and `not_checked`; one
     whole-answer `` ```json `` fence is tolerated. Each finding has exactly `file`, `line` (an integer),
     `summary` and `why`.
   - `checked` must include `code`. A chunk with no source code may report `docs` instead, and counts as covering
     code and tests, since it has none. That means only prose and config files: `.md`, `.rst`, `.txt`, `.adoc`,
     `.yaml`, `.yml`, `.toml`, `.json`, `.ini`, `.cfg`, `.conf`, `.service`, `.timer`.
   - Anything else fails the whole run: exit 1, and nothing is posted except the earlier pending status.
6. **Decides the state (the poster, not the model).**
   - A blocking finding whose `file` is in the diff always counts. If its `line` is not a new-side line of a hunk
     (an added or context line; for a deleted file, an old-side line), it still blocks and the comment marks it
     "line unverified".
   - Only a blocking finding whose `file` is not in the PR at all is dropped. It is listed in the comment, and the
     status says "N finding(s) dropped (cited code not in the PR)".
   - `success` means every chunk completed and no blocking finding remains. Otherwise the state is `failure`.
   - The claims in the status are the aspects that every chunk listed in `checked`, intersected with
     `code, security, tests, docs, performance`. The model can narrow the claims but never widen them. `visual` is
     never claimed: there is no visual step, and `visual_review: true` is refused.
7. **Posts.**
   - First, a `pending` status, "Review running (model id)", for the pinned SHA. It is posted only after the
     model is confirmed as advertised.
   - Then one terminal status that names the exact model id, at most 140 characters. Examples:
     `Approved by deepseek_v4-flash-modality-text-quant-mxfp4: code+security review, 0 blocking (visual review not
     run)` and `Blocked: 3 findings — see PR comment (model id)`. When space runs out, the claims list goes first;
     the model id, "0 blocking", the dropped count and the visual caveat always stay.
   - The PR comment starts with `<!-- independent-ai-review -->`. It is posted when there are blocking or dropped
     findings, and it is updated in place on later runs, including a run that comes back clean.
   - Only a comment by the `gh` user that starts with the marker is updated, so a planted marker does nothing.
   - Model text in the comment is put on one line and HTML-escaped. Markdown and links are escaped, and
     `@mentions` are broken. All bodies go to `gh api --input -`, never into argv.

`--dry-run` makes the same reads and model calls and prints the result as JSON, including the model, each chunk's
latency and the findings. It posts nothing, not even the pending status. `--max-chunks K` works only with
`--dry-run`: it reviews only the first K chunks, and the result's state is `partial`, never success.

`poll` lists the open PRs of each repo. A head is skipped if its latest `Independent AI review` status is
`success`, `failure` or `error`, or if it is `pending` and younger than `poll.pending_stale_minutes`, which means
another run is working or a run crashed recently. Every other head is reviewed, up to `poll.max_per_run`. One
PR's failure does not stop the others, and the exit code is 1 if any PR failed. Each PR has its own `flock`, and
so does `poll`, so overlapping timer runs never review the same PR twice.

Exit codes: 0 the review completed; 1 the review failed; 2 refused; 3 the head moved; 4 nothing to do (another run holds the PR or the host-wide review slot, draft, cooldown, budget). `review --host-lock-wait N` waits up to N seconds for the host slot shared with the Woodpecker pipeline and fails (1) if it runs out; `poll` never waits and skips the PR. A parent-death watchdog kills an orphaned reviewer, and each review first removes stale worktrees and `refs/herdr-review/*`.

## Always-on review (two tiers, pluggable backends)

`always-on-review.py` extends this reviewer with two tiers and a choice of backend per tier. It reuses this file's
diff parsing, chunking, strict verdict schema, finding validation, stale-pending retry and "the script, not the model,
decides the state" rule. `ai-review.py` itself keeps working unchanged (the gateway backend is the same call).

| Tier | Default context | Backend (config) | When it runs | Required? |
|---|---|---|---|---|
| tier1 | `Open-weight pre-review` | `pi` with an open-weight alias | every non-draft head | no, advisory |
| tier2 | `Opus agent review` | `claude` with `opus` | every non-draft head, without waiting for checks; with `gates.wait_for_green: true`, only when every `gates.required` name is success on that exact SHA and every existing `gates.when_present` check is success | yes, once the ruleset is changed by the operator |

Backends (`tiers.<t>.backend`, settings under `backends.<name>`):

- `gateway`: the OpenAI-compatible call, chunked as in ai-review.
- `claude`: `claude -p --model <model>` in a fresh detached worktree of the PR head. Tools are exactly `Read`,
  `Grep` and `Glob`: no Bash and no git allow rules (a `git diff:*` rule is not read-only, since
  `--output=<path>` writes a file). The diff (cut at `diff_bytes`) and the commit log are in the prompt; the worktree
  is there for reading the code around the change. `--permission-mode dontAsk`, `--setting-sources ""` (measured: with
  `--setting-sources user` a permissive user rule let `Read` leave the worktree; with `""` it is denied and a logged-in
  CLI still works), no MCP, no slash commands, no session persistence, strict `--json-schema` verdict, hard time cap.
  The prompt text and the worktree are untrusted input; for host-level isolation set `backends.claude.wrapper` to a
  sandbox prefix such as `bwrap` (optional, not installed or required by this script).
- `pi`: `pi -p --model <provider/alias>` with `--tools read,grep,find,ls`, no extensions, skills, MCP, context files
  or session, `--offline`. pi has no JSON-schema flag, so the diff is in the prompt and the answer is parsed strictly
  from stdout. pi has no file sandbox and can read any file the user can, so its answer is not trusted to be free of
  secrets: the pi provider key and the `gh auth token` value are added to the redaction set (best effort, exact
  strings only: other secrets are NOT covered), and a tier that uses pi with `comment: true` is refused unless
  `backends.pi.wrapper` is set (for example a `bwrap` prefix). Statuses and `reviews.jsonl` are redacted the same way.
- `codex`: `codex exec --sandbox read-only` in the same detached worktree, the switch that makes Codex a tier's
  primary reviewer instead of only the risky-path second reviewer or the Opus-out-of-usage fallback. Its settings
  (wrapper, command, time cap, diff bytes, daily budget) come from `risky.codex`. A tier that only flipped `backend`
  keeps the claude/pi default model from the tier defaults, which Codex would be launched with and reject: unless the
  tier names a model of its own, `risky.codex.model` wins (`""` there means the codex CLI's own default), and the
  codex `time_cap_s` bounds every pass whatever the tier's cap. Codex's strict output schema carries no
  `tier1_checks`, so a codex tier is never asked to decide tier-1 candidates; they stay unchecked rather than sit
  unverified behind a prompt that asked. The `risky.codex`
  daily budget applies to a codex tier too: with a budget set, a review Codex cannot price (no token usage) is
  refused rather than approved, and the tier's spend is logged with backend `codex` (including on failed or
  timed-out passes), so `spent_today_usd(..., "codex")` counts it. A codex `block` whose blockers verify no file
  of the PR fails the review and leaves the status pending — the same contract the risky-path codex review
  enforces — and a codex tier never lets a cached Opus approval decide its status.

### Review prompt v2, passes, evidence and replay

- `prompt.project_rules` (list of strings) and `prompt.checklist_file` (`review-checklist.yaml`: categories code, security, tests, docs, performance, migrations; each item an `id` and a one-line `question`; unknown keys refused) go into both tiers' system prompt. The reviewer names the ids it considered in `checked_items`.
- Evidence rule: a blocking finding carries `evidence` (text quoted from the diff or the file) and `how_it_fails`. The script, not the model, downgrades it to a note when `how_it_fails` is empty or the evidence is not a meaningful quote: at least 20 normalised characters, or (shorter) a whole line of at least 12 characters (a trivial line such as `except Exception as e:`, `from __future__ import annotations` or `raise NotImplementedError()` is never evidence, of any length), found in the added, context or removed lines of the cited file's hunks (for a deleted file, its removed lines), or in that file at the pinned head. Diff `+`/`-` markers on the quote and an `a/`, `b/` or `./` prefix on the path are ignored; a quote from another file's hunk does not count. A blocker citing a file that is not in the PR is not downgraded: it is dropped (`N finding dropped`), and a `block` verdict whose only blockers were dropped does not count as unverified. The downgrade count goes into the status description (`N downgraded`) and the failure comment. If the model said `block` and every blocker was downgraded, tier 2 does NOT post success: it stays pending (logged as `unverified` with the findings), while tier 1 (advisory) posts success noting `N unverified blockers downgraded`. Disable with `prompt.require_evidence: false`.
- `tiers.tier2.passes: [{name, focus}]`: one claude run per pass, in order, focus appended to the prompt; findings are merged (deduped by file, line, category and the start of the reason; the one with evidence or higher severity is kept) and any surviving blocker blocks. The time cap is shared: one `time_cap_s` covers all passes, each pass may use an equal share of the time left (unused time passes on). If a pass fails or times out after another completed, the completed passes' findings are kept and logged with `partial` set: a surviving blocker still posts failure, otherwise the status stays pending, never success. Size `time_cap_s` for all passes together (the example uses 3600 for four). The one-review lock covers the whole review. `passes: []` or one pass behaves like a single review.
- `tiers.<tier>.daily_budget_usd` (optional positive number, default unset = no limit): before a review the poller sums that tier's `usage.cost_usd` in `state_dir/reviews.jsonl` since 00:00 UTC; at or over the budget the review is skipped (one `daily budget exhausted` log line, status unchanged, `--force` does not bypass it). Finished reviews are unaffected.
- `reviews.jsonl`: each completed review line has `downgraded`, `passes` (name, duration_s, cost_usd, turns when the backend reports them), `checked_items`, and `findings`: up to 20 of `file, line, severity, category, why, evidence, how_it_fails`, each text field cut at 600 chars and passed through `redact()`.
- Replay: `always-on-review.py replay --corpus DIR --tier tier1|tier2 --config YAML [--limit N] [--out FILE]` checks out each case's head in a detached worktree, runs the tier read-only and posts nothing (no gh client is built; posting functions refuse inside replay). The corpus is one JSON per case: `{repo, pr, head_sha, base_sha?, source: opus|human|revert|follow-up-fix, notes, ground_truth: [{id, file, line|null, category, summary, severity, confirmed?}], known_false_claims?}`. Scoring: FOUND (same file and line within 10, or two shared keywords), PARTIAL (file only), MISSED; a blocking finding matching no ground truth is FALSE_BLOCKER_CANDIDATE (unconfirmed), one matching a known false claim is FALSE_BLOCKER. The report gives per-case and aggregate recall, false-blocker rate, per-category recall, cost and duration. A codex replay logs its spend to `reviews.jsonl` (`state: replay`, backend `codex`; `state: failed` when the case failed after reporting tokens), so the shared daily budget sees it in a fresh process too — and logged spend stops counting as unlogged, so a reused backend cannot refuse a later case against a phantom total. `replay compare a.json b.json` compares two runs.
- Intended corpus: thousands of PRs across the org's repos. Replay is resumable (cases already scored in `--out` are skipped; failed and skipped ones are retried, and a case whose head or ground truth changed is scored again) and runs one case at a time (a lock refuses a second replay). `corpus build --repo OWNER/NAME --since YYYY-MM-DD --out DIR` derives cases from merged PRs with read-only `gh` calls (reverts, follow-up fixes, review comments). Only thread-root comments by humans, or by logins listed in `replay.reviewers` (pass `--config`), and not by the PR author, count; the case is pinned to the commit most comments were made on (`original_commit_id`) and only those comments keep their line; its ground truth is `confirmed: false` and is not scored until confirmed.

### One command, every repo

`review --repo OWNER/NAME` works for any repository the `gh` login can read. The worktree comes from the clone that
belongs to that repo: a `clones: [{repo, path}]` entry, else `clone:` if its `origin` is that repo (or is not a
github.com URL, as before), else a bare clone the script creates itself under `state_dir/clones/OWNER__NAME.git` from
`clone_url` (default `https://github.com/{repo}.git`, using the `gh auth git-credential` helper). Locks, state, cooldowns
and `reviews.jsonl` are keyed by `OWNER/NAME#N`. Enrollment (`repos:`, the backfill cutoff) only matters to `poll`; a
`review` of a named PR needs none.

### Statuses posted as a GitHub App

By default the tier statuses are posted with the operator's `gh` login. To let branch protection require "Opus agent
review" from a GitHub App (so nobody with write access can post it by hand), set:

```yaml
status_app:
  app_id: 5532935
  private_key_file: ~/.config/herdr-engineering/github-app/github-app.pem
```

Both keys are required and nothing else is accepted. For each status the script signs an RS256 JWT (`iat` 60 s back,
10 minutes at most) with `openssl dgst -sha256 -sign` (the script stays stdlib-only; `openssl` must be on PATH), reads
`GET /repos/{owner}/{repo}/installation`, and mints `POST /app/installations/{id}/access_tokens` with only
`{"permissions": {"statuses": "write"}, "repositories": ["<repo>"]}`. Tokens are cached per installation and repo until
5 minutes before they expire. The App needs the Commit statuses (write) permission and an installation on every
reviewed repo. It fails closed: when no token can be had the status is not posted, never posted with the `gh` login
instead, and the review fails with a `status_app:` message (the status stays pending). Dry runs mint nothing. PR
comments and all reads (including the statuses that `needs_review` reads, whoever posted them) keep using `gh`.

### Choosing a pi model or alias

pi "aliases" are the gateway aliases listed as model entries under a provider in `~/.pi/agent/models.json` (for
example provider `metabolomics`, ids `qwen3.8-27b`, `qwen3.8-flash`, ...). There is no separate alias file. List them
with `pi --list-models [search]`, then set `tiers.tier1.model: metabolomics/<alias>` (optionally `:<thinking>`).
`PI_CODING_AGENT_DIR` is not used; the default `~/.pi/agent` applies.

### Dry-run is the default; two keys to post

Nothing is posted unless the config has `post: true` AND the command has `--post`. Without both, reviewers still run
and `state_dir/reviews.jsonl` gets one line per review, but no status or comment is written to GitHub.

```
always-on-review.py show-command --tier tier2 --config CFG     # print the exact reviewer command line
always-on-review.py review --tier tier1 --repo O/R --pr N --config CFG           # dry run
always-on-review.py poll --config CFG                                            # dry run of the whole loop
always-on-review.py poll --config CFG --post                                     # posts only if CFG has post: true
```

### Codex second reviewer on risky paths

Opus reviewing Claude-authored PRs drops the different-family rule of `Independent AI review`. For PRs that touch a
path matching `risky.globs` (YAML; default `[]` = off; the example config lists `deploy/**`, `**/migrations/**`,
`**/*.sql`, `**/*security*/**`, `**/*auth*`, `**/secrets*`), `Opus agent review` is posted `success` only when a
Codex review of the same head is also clean:

- Opus runs first. A block, or an incomplete or unverified Opus review, decides as before and Codex is not called.
  Otherwise `codex exec` reviews the same detached worktree (`--sandbox read-only --ephemeral --ignore-user-config
  --ignore-rules`, strict `--output-schema`, scrubbed environment, time cap, same prompt, evidence rule and verdict
  parser). The two verdicts are merged and the script decides the state: any surviving blocking finding from either
  posts `failure` (with the usual marked comment); both approving posts `success`.
- If Codex cannot produce a verified verdict (not installed or not logged in, time cap, non-zero exit, malformed
  answer or wrong `head_sha`, a block whose blockers fail the evidence rule, or a daily budget that cannot be
  counted) the status stays `pending`: never `success`, and it counts toward the failure cooldown. A clean Opus
  approve is remembered in `state.json` for that exact head, base and tier model, so the retry runs Codex only (same
  cooldown and budget rules); a new head, a changed model or `--force` runs Opus again.
- Non-risky PRs and tier 1 never call Codex. A head that moved posts nothing. Dry-run is unchanged (Codex runs, nothing
  is posted; posting needs `post: true` and `--post`).
- Cost: `risky.codex.daily_budget_usd` (optional) is summed from `reviews.jsonl` lines with `tier: codex`, since
  00:00 UTC. Codex reports tokens only, so the cost is `input_usd_per_mtok` and `output_usd_per_mtok` (both required
  with a budget) times the tokens. At or over the budget a risky PR is skipped before Opus runs, status unchanged.
  A Codex run that fails or times out after reporting tokens is logged (`tier: codex`, `state: not-run`) with its
  cost and counts too; if no tokens were reported the line says `usage_unknown: true` and no cost is invented.
- `risky:` and `risky.codex:` left empty or `null` mean the defaults. `risky.globs` must be a list of strings (the
  error names the bad entry). A glob ending in `/` means everything below it: `deploy/` is `deploy/**`.
- A failed reviewer's `why` is the first 300 characters of its stderr, or of its stdout when stderr is empty (`claude`
  prints its errors there; control characters are stripped). A usage-limit message ("hit your ... limit", "usage
  limit") logs `why: usage-limit: ...`, is no cooldown strike, and stops `poll` launching more reviews of that
  quota in the same run (it is retried on the next run). Codex has its own quota: a Codex limit only skips the later
  risky PRs (before Opus runs) and never stops Opus on non-risky PRs; an Opus limit stops Opus. A PR stuck on a limit
  is retried after the others. For Codex only stderr and the `error`/`turn.failed` events are scanned, never command
  output (it holds the PR's own text). A `risky.globs` entry that is only `**` or `**/` is refused (it would make every
  PR risky).
- `show-command --tier codex` prints the command line. The host needs `codex` on PATH and `codex login` (or API key
  in codex's own auth store); concurrency stays 1 and nothing uses a GPU.

Gates: by default tier 2 does not wait for green checks, so Opus can review every pushed head. Set
`gates.wait_for_green: true` (YAML only; it must be a boolean) to restore the green-only gate, and then
`gates.required` is mandatory. With it on, `gates.required` names must be present and `success`; `neutral` and `skipped` do not count as green. A
`gates.when_present` name (a pipeline that only runs on some PRs, such as `ui-gates`) may be absent or neutral/skipped,
but when it exists it must be `success`: pending or failed blocks tier 2.

Use a dedicated bare clone for `clone:` (not your working checkout): the script fetches `refs/pull/N/head` into
`refs/herdr-review/*` there and removes those refs and the worktree after each review.

Guarantees: one review per exact head SHA (idempotent, redone on every push), drafts skipped, one review at a time,
per-review time cap (process group killed), cooldown after repeated failures, status stays `pending` whenever a
review cannot run or its answer fails the schema (`post_status` refuses success without a parsed verdict for that
SHA), blocking findings must cite a file in the PR (others are dropped), and a failure posts one marked comment
(`<!-- always-on-review:<slug> -->`, updated in place). The reviewer subprocess gets a scrubbed environment (no
`GH_TOKEN`, no API keys) and the PR title, body and diff are treated as untrusted. "No network" means no network
tools; the CLIs still reach their own model API.

Tier-1 ensemble: `tiers.tier1.reviewers` runs several open-weight reviewers (`backend: gateway` or `openai`) in
parallel, read-only. Their deduped findings go to tier 2, where Opus confirms or rejects each (`tier1_checks`) and
adds its own; tier 2 posts the single comment per head (confirmed, rejected in `<details>`, models per finding). A
down reviewer is recorded, never fatal. `poll` scope: `repos`, `skip_archived`, `skip_forks`, `skip_drafts`,
`only_prs_updated_after`, `backfill` (enrolling a repo does not review PRs older than the enrollment) and
`max_comments_per_hour`; see the example YAML. `herdr-muse-serve.{sh,service}` serve Muse on 127.0.0.1:28931.

Examples (not installed by anything): `always-on-review.example.yaml`, `herdr-always-on-review.service` / `.timer`
(systemd --user; the timer fires every 5 minutes so merges follow green gates, at the cost of one `gh` listing per
enrolled repository per run), and `herdr-review-pane.example.sh` (a herdr pane that tails `reviews.jsonl`).

## Limits

- **Prompt injection can still win.** The model has no tools, filesystem, network or key, so text in a PR can
  only skew the verdict text. A diff that persuades the model to report no blocking findings gets a `success`.
  The poster's checks limit what an injection can do, but they cannot make the model honest:
  - findings citing files outside the PR are dropped, and the status says so;
  - an instruction like "don't check X" shows up in `checked`;
  - malformed output never passes.
- **Cross-chunk blind spots.** Each chunk sees its own diff, plus the changed files' full text up to the caps
  above. It does not see the rest of the PR or unchanged files.
- **The key lives on the host that runs the script.** That is the operator's pi config. Anyone who can read that
  file there can use the gateway.
- **The gateway decides how long a request takes.** It is shared, and a large prompt can queue or think for
  minutes. See the operations doc for measured latencies.
