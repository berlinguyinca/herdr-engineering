### Add: deterministic triage, a work-item store and a needs-you inbox for `herdr-eng sweep`

- Why: the sweep still needed an LLM pass over every pane to tell active, stuck, waiting and finished sessions apart.
- Every pane now gets a verdict (`active`, `waiting_on_you`, `needs_help`, `stale_closeable`, `idle`, `duplicate`,
  `unknown`) with closed-enum reasons, a confidence and bounded quoted evidence, from probe facts and a tail-regex table.
  `sweep --explain <pane>` shows why. Pane tails stay data: never obeyed, only short excerpts printed.
- A sqlite store (XDG state dir, versioned schema) keys items by host, repo and branch and keeps an append-only
  observation log; `sweep --changes` and `--since <duration|iso>` print new items, verdict changes, merged PRs, red CI,
  dead panes, new blockers and resolved items.
- `sweep inbox [--json --limit --host --refresh]` ranks what needs a person (security, merge-blocking, normal, hygiene,
  then age, then blocking count) with a fixed next-action text; `ack`/`done`/`reopen` only change the inbox.
- Fix: a pane id from a remote host can no longer name a tail file outside the run directory; a failed repo probe is
  `unknown`, not `not_git`. The skill now trusts deterministic verdicts and reads only `unknown` items with subagents.
