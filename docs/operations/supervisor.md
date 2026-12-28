# Fleet supervisor

`herdr-eng supervisor` lets one dedicated agent pane watch every agent pane in the fleet (local plus the
saved machines bender, beast, bigmac and futurama), see which ones wait on a human and what the answer is.
v1 is **read-only by default**: nothing is sent to a pane unless you pass `--apply` and the policy says
APPROVE.

## Running the supervisor pane

1. Open a pane with the supervisor agent (claude, codex or pi) and give it `templates/supervisor-agent-prompt.md`.
2. The agent drives these commands:

| Command | What it does |
|---|---|
| `herdr-eng supervisor run --once --json` | one pass: scan, classify, policy, act-or-escalate (dry-run unless `--apply`) |
| `herdr-eng supervisor scan [--machine L] [--json] [--all]` | table or JSON of findings; never sends keys |
| `herdr-eng supervisor digest [--since 24h] [--json] [--capacity]` | periodic digest: shipped PRs/branches, blocked panes, open escalations, approvals and refusals, breakers, stalls with proposed fixes, per-machine load, token ledger, drift watch |
| `herdr-eng supervisor ci [--json] [--repo OWNER/NAME]` | read-only PR and CI watch for the repos the local panes work on; PROPOSED actions only (also a digest section, `--no-ci` skips it) |
| `herdr-eng supervisor conflicts [--json]` | read-only: agent panes sharing a worktree, a repo and branch, a mismatched branch or uncommitted files; recommendations only (also a digest section) |
| `herdr-eng supervisor learn [--json]` | record human takeovers of escalated prompts and write PROPOSED policy rules to `proposals.json`; nothing is applied until the human runs `policy apply-proposal` |
| `herdr-eng supervisor ledger [--since 24h] [--json] [--pricing F]` | read-only token usage and cost estimate per session, pane, harness and model; orchestrator vs executor vs other |
| `herdr-eng supervisor context <pane>` | big-picture record for `<pane id>` or `<machine>/<pane id>` |
| `herdr-eng supervisor policy check\|show [--policy F]` | validate or print the policy |
| `herdr-eng supervisor run --interval 60 --apply` | loop forever and really send approved keys |
| `herdr-eng supervisor pause [--reason R]` / `resume` | kill switch: while paused no key is sent; scan and digest still work |
| `herdr-eng supervisor status [--json]` | pause state, the run loop's heartbeat and pid, open circuit breakers |
| `herdr-eng supervisor breaker reset <pane>` | close one pane's circuit breaker (`w1:p1` means local, or `machine/w1:p1`) |
| `herdr-eng supervisor state [--json]` | the whole state directory, what exists in it; refreshes `journal.md` |
| `herdr-eng supervisor placement [--json]` | read-only: rank machines (disk, memory, panes, builds) for a new pi/qwen4 executor |
| `herdr-eng supervisor handoff-brief` | print a self-sufficient, secret-free briefing for a successor supervisor |
| `herdr-eng supervisor followup add <pane> <note>` / `done <id>` / `list` | things to check later, per pane |

`run` options for the safeguards below: `--heartbeat-max-age S` (default 3 cycles), `--human-quiet S` (default
120), `--human-probe S` (default 2).

Exit codes: `0` ok; `2` invalid policy or usage; `3` no machine could be queried; `4` pane not found.

## How a pass works

1. **Scan**: `herdr agent list` locally and with `--machine <label>` per enabled saved machine. A pane whose
   status is `working` is skipped unless its `state_change_seq` has not moved for `--stall-minutes` (default 20).
   An unreachable machine is reported under `errors`, the rest are still scanned.
2. **Classify** (`classify.py`, pure): the visible screen becomes a `PromptKind` (permission, continue_confirm,
   question_choice, question_freeform, error_stall, usage_limit, auth_required, unsent_input, done_idle, none), an excerpt, the keys that would answer it
   and the requested command or action.
3. **Context** (`context.py`): for every pane that is waiting, the session's objective, repo, branch, PR links,
   handoff origin, last assistant sentence and a drift note, from the session transcript (read-only), cached
   under the state directory for 15 minutes. Remote machines' transcripts are not readable from this host, so
   their records carry a note and no branch; branch-gated approvals therefore escalate there.
4. **Policy** (`policy.py`): first matching rule wins; no match is ESCALATE.
5. **Act** (`act.py`): ESCALATE raises one deduplicated attention item per pane and prompt. APPROVE without
   `--apply` is only reported. APPROVE with `--apply` runs these checks in order and sends nothing at the first
   that fails: not paused; only allowlisted keys (`enter`, `y`, `1`); the re-read screen still shows the same
   prompt (excerpt hash); the heartbeat is fresh and its pid alive; no cap or breaker is hit; no human is using
   the pane. Then it sends and checks that the pane left the prompt.

## Safeguards

* **Prompt-injection hardening.** Screen text is data. A dialog counts only as the single, last frame with no
  composer after it; text that addresses or imitates the supervisor, forged confirm lines, mixed-script or
  invisible-character lookalikes and overlong rows classify as `suspect_injection`, which always escalates:
  no policy rule can name it, and `act` refuses to send for it whatever the verdict. A login prompt or usage
  limit on a stale pane is escalated once per pane for 24 hours (`escalated.json`), not on every pass. The
  supervisor pane's own screen quotes these phrases, so a supervisor that scans itself will flag itself: keep
  it out of the fleet it supervises (a separate workspace, or ignore its pane).
* **Kill switch.** `supervisor pause` writes `pause.json` in the state directory; it survives restarts and a
  damaged file still pauses. While paused `act` returns `paused` with the reason, even for the dry-run.
* **Dead-man heartbeat.** `run` writes `heartbeat.json` (pid, time, cycle) at the start of every cycle. `act`
  returns `supervisor_stalled` and sends nothing when there is no heartbeat, it is older than
  `--heartbeat-max-age` (default 3 cycles; 60 s per cycle when not looping) or its pid is not alive. A scan that
  outlasts the limit therefore sends nothing.
* **Human first.** The pane is left alone when it is focused in herdr, when its screen changed between two
  reads `--human-probe` seconds apart while the agent was not working, or when the composer holds unsent text.
  Any sign starts a quiet period (`--human-quiet`, default 120 s, kept in `human.json`) during which the pane
  is not touched; `act` returns `human_active`, which is audited, and the next cycle re-checks.
* **Caps and circuit breaker.** The policy's `limits:` section sets `per_pane_per_hour` (20), `global_per_hour`
  (100), `breaker_threshold` (3) and `breaker_window_s` (3600). Past a cap `act` returns `rate_limited`. When the
  same prompt (excerpt hash) was approved `breaker_threshold` times in the window the pane's breaker opens:
  `act` returns `breaker_open`, raises an attention item and audits it, and nothing more is sent to that pane
  until `supervisor breaker reset <pane>`. State is in `limits.json`; `supervisor status` lists open breakers.

## Self-handoff at 50% context

The supervisor agent runs for days, so it hands itself off. Each round it runs `herdr-eng handoff context`
and, at 50% or more, runs `supervisor state` and `supervisor handoff-brief`, then starts a fresh supervisor
through the existing `herdr-eng handoff` machinery with that brief. All durable state lives in the one state
directory; `journal.md` there is generated from it: open escalations (escalate findings from the audit log in
the last 24 hours, latest per pane and kind; a fresh scan confirms whether they still stand), pending
follow-ups per pane (`followups.json`) and the rules in force (policy rules and limits). The brief adds the
pause state, loop heartbeat, open breakers and action counts, and the commands to continue. It never includes
screen excerpts, and free text (follow-up notes, pause reasons) is redacted for token, key and password shapes.

## Stalls and known fixes

Four more kinds describe a stuck agent rather than a prompt: `stream_ended_loop` (a pi/qwen4 stream that ends
without a finish reason twice or past its retry budget; one occurrence stays `error_stall`), `redraw_garbled`
(three or more rows of escape fragments or replacement characters), `working_stalled` (a `working` pane whose
`state_change_seq` has not moved for `--stall-minutes`; this replaces the earlier `error_stall` label for it) and
`ci_unit_gates_hang` (a `unit-gates` check still pending or running after 60 minutes). Each finding carries
`recommended`, the catalogued fix (`restart_pi_session`, `retry_prompt`, `empty_commit_retrigger_ci`,
`fallback_sonnet`, `escalate`), and `remediation`, what the policy's `remediations:` section lets the supervisor
propose. The default is `escalate` for every kind. The section is strict (unknown kind, non-stall kind or unknown
remediation is a policy error). A stall finding always escalates, whatever the rules say, and **nothing executes a
remediation**: it is only shown in `scan --json`, `digest` and the findings.

## Placement

`supervisor placement` probes each enabled machine read-only (`df`, `free` or `memory_pressure`, and
`herdr-eng build-coordinate --status` where a build-gates directory exists; remote machines over
`ssh -o BatchMode=yes`, since `herdr --machine` forwards only herdr subcommands) and counts panes by
harness. `choose_machine` returns the best machine and a reason. A machine needs disk headroom (default
the disk-hygiene `lowdisk_min_free_gb`, override `--min-free-gb`), to be under the pane cap
(`--max-panes`, default 12), and not be unreachable, quarantined, memory-critical or have every build
slot busy. Anything a probe cannot report is `unknown`, and an unknown machine is never ranked first.
List machines to park, one label per line, in `<state>/quarantined.txt`.

## Digest, notifications, ledger and drift

`supervisor digest` is built from the audit log, the cached session context and a fresh scan; it is markdown, or
`--json` with the earlier keys kept. `--capacity` adds disk, memory and builds per machine (an ssh probe for saved
machines, so it is opt-in). Everything except escalations goes only into the digest.

**Escalation notifications.** `run` announces an escalated finding (and an opened breaker) once, deduped across
processes by pane + excerpt hash (`notified.json`, 24 hour TTL, the attention dedupe key). The `Notifier` protocol in
`supervisor/notify.py` has three sinks: `FileSink` (`notifications.jsonl` in the state directory, always on,
secret-redacted), `HerdrSink` (`herdr notification show`) and `PhoneSink`. `PhoneSink` is off: herdr-eng has no
configured push channel to reuse, so it is a documented extension point (implement `Notifier`, return `True` only
when the channel took the message) and nothing is ever sent to an external service. The attention center's
`notifications:` config (enabled, minimum severity, quiet hours) decides whether the push sinks fire; the file row is
written regardless.

**Ledger.** `supervisor ledger` reads claude, pi and codex transcripts read-only (a message repeated across content
blocks counts once; a claude subagent file belongs to its parent session) and reports tokens as input, cache write,
cache read and output, split into `orchestrator` (Opus), `executor` (qwen4 on pi) and `other`, plus the executor
share of all tokens. `agent-mine` carries no token data, so it is not a source; the parsing lives in
`supervisor/ledger.py` next to `session_history`. Prices come from a strict YAML table (unknown keys are errors):
the packaged `supervisor/data/supervisor-pricing.default.yaml`, overridden by
`~/.config/herdr-eng/supervisor-pricing.yaml` or `--pricing FILE`. A rule is `match` patterns, a `class`, then either
`local: true` (zero marginal cost, tokens still tracked, the default for qwen4) or prices in USD per million tokens.
The default carries no claude prices on purpose: fill them in from your own plan. A model without a rule, or a rule
missing a price for a token kind that was used, reports tokens with cost `unknown`, never a guess.

**Drift watch.** Per local pane with a session, a TF-IDF cosine compares the objective with the last `--drift-window`
prompts (default 5) from the `summary history` prompts. The objective is the first REAL prompt: handoff briefings
("Resume this private herdr handoff", `# Handoff`, "This session is being continued"), file pointers ("read
/path/brief.md"), skill expansions (`# Title` text), slash-only commands and anything under six meaningful words are
skipped, so a session that starts from a handoff is anchored on its first typed request. A session is flagged only when
it has at least `--drift-min-prompts` real prompts (default 10), at least three real prompts in the window, and a
similarity under `--drift-threshold` (default 0.10); a missed drift is preferred to a false alarm. It appears under
"consider a fresh session" with the prompt numbers and the similarity. A drift already published by `summary publish`
in the session's `.graph.json` sidecar is reported as it is. It is a lexical heuristic: it can miss a drift that reuses
the objective's words and flag a legitimate pivot, so treat it as a prompt to look, not a verdict. Nothing here runs
`summary report` or `publish`.

**PR and CI watch.** `supervisor ci` takes the repos, branches and PR links of the local panes (read-only git facts and
the session contexts), reads each pull request with `gh pr view/list` under the user's own login, and classifies it:
converged-and-green, red, pending, pending-too-long (default 60 minutes, `ci.pending_too_long_minutes`),
blocked-on-human (hold label, draft, conflict, changes requested, a failed review gate, or green CI that GitHub still
reports blocked or behind) and no-required-checks. CI is per repo: only `ci/woodpecker/*` contexts count; GitHub
Actions runs are ignored and never recommended. For a red PR the failing step's log tail is read from Woodpecker with the
read-only token file (`~/.config/woodpecker/token`; the token is never printed or stored, tails are redacted) and the
cause is classified as flaky/hang (a `unit-gates` log cut short with no test summary), lint, test or infra. Each finding
carries the recommended action and the one the `ci:` policy allows: retrigger with an empty commit, fix and push, ship
via `herdr-eng ship`, merge when green (arm `gh pr merge --auto --squash`), or escalate. Nothing is executed. Where
`.herdr/pipeline.yaml` is `mode: on`, `ship` arms auto-merge and GitHub merges, so a merge is never proposed and a fix goes through `herdr-eng ship`;
held, draft, conflicting and `--admin`-only cases always escalate. The `ci:` section of the policy is strict YAML; every
action that pushes or merges defaults to `escalate` until the policy says `propose`.

**Conflicts.** `supervisor conflicts` uses each pane's foreground directory and `git --no-optional-locks` to find two or
more agent panes in one worktree, panes on one repo and branch from different checkouts, a pane whose branch differs
from the branch its session recorded, and panes in different worktrees with overlapping uncommitted files. The
recommendation is serialize, separate worktree (under `~/.local/share/worktrees`) or escalate; nothing is changed.

**Learning loop.** An escalated prompt that vanishes from a pane that is still there, with no key sent by the supervisor,
is a human takeover. `supervisor run` and `supervisor learn` log it to `takeovers.jsonl` (harness, prompt kind, command
shape, repo, what the pane did next; no screen text). `learn` clusters takeovers (three or more, two followed by work)
into PROPOSED approve rules in `proposals.json` with evidence counts; the human's answer is not observed, so a human
reviews each one. `supervisor policy apply-proposal` merges one (see the apply-path table), and only for a closed command
shape: a read-only test, lint or build program, plus a fixed subcommand where it has one, plus only that command's
listed flags and plain relative file words. No program takes arbitrary arguments and no option takes a free value
(`--config=/etc/x`, `--basetemp=/home/u/w`, `--out=~/x` never match; a file word has no `=`, `:`, `~` or `..` and does not
start with `-` or `/`). `npm run`, `pnpm run` and `yarn run` are never learnable (any script name), only `npm test`,
`pnpm test` and `yarn test`; formatters and linters only in check mode (`prettier --check`, `black --check` or `--diff`,
`ruff format --check`, `cargo fmt --check`, `tsc --noEmit`; no `--write`, `--fix`, `-w`, `-i` or `--in-place`).
Commands off the list are not proposed.

## Peer approvals

The supervisor exists so the owner is not the approval bottleneck. When policy escalates a pane prompt and the escalation is
**peer-approvable**, the supervisor files a request in a durable inbox instead of waiting for the human. Another of the owner's
own sessions (a pane or agent the owner drives) answers it with one command; the `run --apply` loop then sends the keys once.
The how-to for the answering session is [peer-approvals-howto.md](peer-approvals-howto.md).

**What is peer-approvable.** Only a plain ESCALATE of a yes/no permission or continue prompt, and only when marked: the policy
`peer.approvable_reasons: [default]` (no rule matched, an unknown command; the packaged default policy sets it) or an escalate
rule with `peer_approvable: true`. The default is false. Nothing in `guard-*`, `suspect-injection` or `stall` can be marked.

**Hard floor, never released by a peer** (it stays with the human, checked again when a request is filed and when it is used):
protected, credential, agent, git, CI, policy and approvers paths; force push, `--admin`, merges, anything naming main, master,
trunk, develop, release or prod; production deploys, rollouts and infra tools; credential or token minting; permission or
privilege changes (`chmod`, `chown`, `sudo`, allowlists); deletes, and any delete on a remote machine; payments; pipes into a
shell; questions and multi-line actions. Blast-radius caps, the circuit breaker, the kill switch, the heartbeat gate, the human
lock, the pane re-check and the branch gate all still run after an approval.

**Request.** `<state>/peer/requests/<id>.json`: id (`pa-xxxxxxxx`), pane and machine, harness, kind, the exact action text, the
rule that escalated, the action hash, created and expires (default 900 s, `peer.ttl_s`). The hash is the SHA-256 of pane, harness,
kind, action text and the prompt's excerpt hash, so it names one action at one pane. `run` reports `peer_pending` meanwhile and
does not raise a human escalation. When a request expires unanswered, is denied or is used, the same prompt goes to the human
as a normal escalation and no new request is filed for it for an hour.

**Response.** `supervisor approvals approve <id> --by <session> --hash <action_hash>` (or `deny <id> --by <session>`) writes
`<state>/peer/responses/<id>.<nonce>.json`. It is accepted only when every one of these holds:

1. The author is on the allowlist `~/.config/herdr-eng/supervisor-approvers.yaml` (`approvers: [name, ...]`). It lives
   outside the agent-writable policy, must be mode 0600, owned by the current user, in a directory that is not group/world
   writable, and not a symlink. No supervisor code path writes it, and `.config/herdr-eng` and `supervisor-approvers*` are
   protected paths, so an agent edit of it escalates. Create it by hand. Without it peer approvals are off.
2. It names an open request id and the full action hash of that exact action (no wildcard, no prefix, no class approval).
3. It is single use: the first valid answer wins through an exclusive marker in `done/`; a copied response is replayed and ignored.
   A send that was only deferred (pause, cap, human at the pane, dry run) releases the marker; keys sent, a changed prompt or
   branch burn it.
4. It is not expired (its time lies inside the request's lifetime) and not authored by the requesting pane itself.
5. Transport (file inbox): the inbox is `<state>/peer`, mode 0700 and owned by the current user, with `requests`, `responses`,
   `done`, `rejected` inside it. A symlinked or group/world-accessible inbox, subdirectory or file is refused, and then no
   request is filed and the human gets the escalation. Response files must be 0600 and owned by the current user.

Text never counts: a pane screen saying the user approved, a `by: user` or `note` field, and a subagent hand-back are ignored.
Rejected responses are moved to `rejected/` and audited (`peer_rejected`, `peer_response` with `accepted: false`).

A peer approval also passes every guard a rule APPROVE passes (`approve_guard`: foreground cwd, repo containment, content-path safety),
at filing and again at use. A claim whose loop died before settling is reclaimed after 120 s.

**Honest limit of the file inbox.** It proves the response was written by this OS user, not which session wrote it: any process
of the same user (including an agent pane) can write a well-formed file with an allowlisted name. The allowlist, the hash
binding, the self-approval refusal and the hard floor bound the damage, and the supervisor agent is told never to write there,
but a hostile same-user agent is out of scope (the same threat model as the review loop). AGAR is not wired: there is no AGAR
client in this repository, so no author-authenticated AGAR transport was invented. Add it as a second transport when a real
client exists; it must verify the server-attached author, not message text.

**Not wired.** Apply-path refusals of `dispatch run` and `restart run` (policy `allow_apply`, plan hash replays, cooldowns) are
policy gates, and approving them would loosen permissions, so they are not peer-approvable.

**Audit.** Every request, answer, rejection, expiry and outcome is an event in `audit.jsonl` with author, hash and result:
`peer_request`, `peer_response`, `peer_rejected`, `peer_expired`, `peer_outcome`, plus the usual `action` row whose rule id is
`peer-approved:<id>`.

**Commands.** `supervisor approvals list|pending [--json]|show <id>|approve <id> --by S --hash H|deny <id> --by S`. `approve`
without `--hash` prints the request and refuses. The CLI never sends keys; only `run --apply` does.

## Policy

Default file: `~/.config/herdr-eng/supervisor-policy.yaml` (override with `--policy`); when absent the shipped
packaged default (`herdr_engineering/supervisor/data/supervisor-policy.default.yaml`) applies; `supervisor policy init` copies it to the user path without overwriting. Keys per rule: `id`, `verdict` (approve|escalate|ignore), `reason`,
`harness[]`, `kind[]`, `action` (regex on the requested command), `cwd_glob[]`, `machine[]`, `branch` (regex that
must match the session's git branch; an unknown branch, or one read more than 30 s before the decision, never matches). Unknown keys are an error.

The default approves read-only commands, test/lint/build, `herdr-eng ship`, git work and edits on non-protected
branches (not main, master, trunk, develop, release*, prod*), and removing worktrees under `~/.local/share/worktrees`.
No approval changes the current branch: `git switch` and `git checkout` always escalate. A `git push` is approved only
with an explicit remote and ref (never bare, never `HEAD`). A command that names a protected branch as the target of a
push, merge, switch, rebase or pull is escalated. It always escalates force push, recursive deletes elsewhere, docker removal, credential or secret handling, deploys and production,
anything mentioning bender, rollout or herdr-deploy, payments, sudo, questions, errors and every unrecognised
prompt. An APPROVE whose action has a second line that is not a plain sentence is downgraded to ESCALATE
(`guard-multiline`), because a second line could be another shell command.

**What the read-only approval no longer covers.** These escalate: `git show`, `git blame`, `git cat-file`, `git grep`,
`git log -p`, revision or range words in `git diff` and `git log`, `gh pr diff` without `--name-only`, and
`gh run view --log` (each can print file contents without naming a path). `cat`, `head`, `tail`, `grep` and `rg` need a
literal relative file word (no glob, brace, `~`, `$` or quote; globs escalate to a human) whose extension is allowlisted (`py pyi ts tsx js jsx mjs cjs go rs scala sbt java kt c h cpp hpp cc
rb sh sql html css md rst txt toml yaml yml json ini cfg lock`, plus the bare names `README LICENSE Makefile Dockerfile
CHANGELOG`); an absolute or `~` word escalates. The path is also checked on disk: a directory (a vendored `chart.js/`),
a symlink that resolves outside the pane's cwd or to a protected path, an unknown cwd or a resolution error all escalate (`guard-protected-path`). A pane on a remote or unknown machine always escalates
content-printing reads (`cat`, `head`, `tail`, `grep`, `rg`, `git diff`) because the supervisor cannot inspect its filesystem; name-only shapes are unchanged.

## Safety model

* Dry-run by default; `--apply` is required to send anything.
* Fail closed: unknown prompt, unknown or stale branch, changed screen or unlisted key means no send.
* A branch-gated approval (git work, edits) is decided on the branch read live from the pane's checkout in that scan, never on the
  15-minute context cache, and `act` re-reads the branch immediately before sending: a changed, unreadable or remote branch
  aborts the send (`aborted_branch_changed`) and raises an escalation. The branch is read from the foreground process's
  directory (which must sit inside the pane's start cwd and be on the same branch). Right before sending, the pane is re-listed:
  a changed agent, session or directory aborts the send, and a pane that gained focus since the scan is not sent to.
* Screens are never sent anywhere; the audit log keeps a 400 character excerpt and its hash.
* The supervisor must not edit its own permission settings or the policy without human approval.
* v2 plans (dispatch, restart, permsync) are proposals; see the apply-path table below.

## v2: plan generators

Everything below is a PLAN generator. Plans are read-only, deterministic (no LLM call inside the supervisor) and
audited; nothing is executed unless a human passes an explicit flag AND the policy section allows it AND the guard
layers agree. Opus is for orchestration only; max/ultra effort and Fable are never selected unless the policy flags
`dispatch.allow_max_effort` / `dispatch.allow_fable` are set.

* `supervisor ci [--timing] [--max-seconds N] [--workers N] [--no-cache]`: bounded concurrent PR and CI reads, a TTL
  cache in the state directory, partial results flagged when the budget runs out, and a distinct `ci_unreachable`
  cause when Woodpecker cannot be read.
* `supervisor dispatch plan --goal <text|file> [--repo R] [--json]` and `dispatch run <plan.json> [--apply]`: one
  `/autospec-define` step on claude and N `/autospec-run` steps on pi with qwen4, each placed on the best machine
  (never an unknown, quarantined or open-breaker machine). Routing is validated on every plan and again at run:
  `/autospec-define` runs under claude only; `/autospec-run` runs under pi with qwen4 only. A violation names the
  step and says to escalate. The qwen4 model and autospec profile come from the policy `dispatch:` section.
  Every orchestrator cwd and step worktree must be an absolute, resolved path of plain segments under the policy
  `dispatch.worktree_root` (default `~/.local/share/worktrees`). With `--apply`, each launched step's worktree is
  created first (`git -C <repo> worktree add <path> -b feat/<name>` off the repo's default branch; `--repo` must then
  be a local checkout path); if that fails or the path already holds something else, the apply is refused and audited
  with nothing launched.
* `supervisor restart plan [--pane P|--machine M] [--json]` and `restart run <plan.json> [--apply]`: the minimal
  ladder per stalled pane (send resume prompt; clear and re-prompt through a handoff briefing; restart the harness
  through the handoff; spawn a fresh pane on a better machine). Every ladder starts with a durability check
  (uncommitted, unpushed or unknown state needs a handoff artifact first) and the human-first lock (a pane a human
  focused or typed in recently is never touched). Usage-limit and login panes are escalated, never restarted; a
  model or harness switch is only proposed to an equal or larger context window, never smaller.
* `supervisor permsync plan [--json] [--sync-repo P] [--local-only]`: compares the permission allow lists of claude,
  codex, opencode and pi across saved machines with the canonical `policy/permissions.yaml` of the ai-sync repo
  (default `~/.ai-sync`). With no canonical policy it refuses; it never guesses. It never proposes broadening beyond
  canonical, never proposes allowing force-push, main, production deploys, credentials, sudo, rm -rf, payments or
  bender rollouts, never reads credential files and masks credential-bearing rules. `permsync apply` is a stub that
  refuses and points at `ai-sync`.

### Safety model of every apply path

| Path | Default | Needs flag | Needs policy | Guard layers checked | Executes |
| --- | --- | --- | --- | --- | --- |
| `supervisor run` (approve prompts) | dry-run | `--apply` | rule says APPROVE | pause, heartbeat, human lock, rate limit, breakers, screen re-read | allow-listed keys to the pane |
| `supervisor dispatch run` | validate and audit only | `--apply` | `dispatch.allow_apply: true` | routing re-validated, pause, heartbeat, breakers on used machines, pane caps, unplaced steps refuse | local machine only, absolute local repo: create worktree, create tab (new idle pane in the right cwd verified), start agent (bounded readiness wait), send prompt (orchestrator plus dependency-free steps, or `--only`); the plan hash is checked once before the launch loop; only the gate and `LimitGuard` are re-checked per item |
| `supervisor restart run` | validate and audit only | `--apply` | `restart.allow_apply: true` | pause, heartbeat (from an applying loop), human lock re-checked per pane, per-pane cooldown (`restart.cooldown_s`), plan re-validated, local panes only | only the `send_resume` rung; every other rung is plan-only and refuses |
| `supervisor permsync apply` | refuses | n/a | `permsync.allow_apply` (still refuses) | n/a | nothing; use `ai-sync` |
| `supervisor policy apply-proposal` | prints the proposal | `--confirm-id learned-<id>` and `--yes` (or a terminal yes) | n/a | closed read-only command shapes only (no free arguments), `--policy` limited to the user policy dir | atomic merge into the policy file, `.bak` kept |

The send gate needs a fresh heartbeat from a loop that runs with `--apply`; a dry-run loop does not count. A corrupt `limits.json` counts as an open breaker until an operator fixes or removes it. Remote machines are plan-only: `dispatch run --apply` and `restart run --apply` refuse them.

Never pass `--apply` from an agent pane: the agent proposes plans and shows them to the human.

## Audit log

`$HERDR_ENGINEERING_STATE/supervisor/audit.jsonl` (default `~/.local/share/herdr-engineering/state/supervisor/`),
append-only JSONL: one `finding` row per non-ignored finding and one `action` row per action with `ts`, `pane`,
`excerpt_hash`, `rule_id`, `verdict`, `keys` and `result`
(`dry_run`, `escalated`, `already_escalated`, `aborted_screen_changed`, `paused`, `supervisor_stalled`,
`human_active`, `rate_limited`, `breaker_open`, `sent_verified`, `sent_unverified`, `send_failed`, ...).
The same directory holds the context cache, `stall.json`, `escalated.json`, `pause.json`, `heartbeat.json`,
`human.json` and `limits.json`.

## Known gaps (v1)

* Permission prompt fixtures for claude and codex are synthetic (`synthetic_*.txt`); no live prompt was on any screen when they were captured. Pi has no known permission dialog; only `(y/n)` style confirms are recognised.
* Attention items live in the in-process attention center, so they are visible to a long-running `run --interval`, not across processes.

## Tests that need the herdr binary

`tests/supervisor/test_herdr_sink_contract.py` has two kinds of test. The fixture-based parsing tests
(`parse_created_pane` against recorded `herdr tab create` output in `tests/supervisor/fixtures/herdr/`) run in the default
gate. The contract tests that start an isolated headless `herdr` server (a private session, never the running one) carry the
pytest marker `herdr_live`: the Woodpecker runners have no `herdr` binary, so the default gate deselects the marker
(`addopts` in `pyproject.toml`). Run them on a machine with herdr installed:

```sh
.venv/bin/python -m pytest tests/supervisor/test_herdr_sink_contract.py -m herdr_live
```
