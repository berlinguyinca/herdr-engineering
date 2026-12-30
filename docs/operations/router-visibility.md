# Handoff evidence and pipeline milestones

This proposal for #1261 defines input for the boards API (#1260). It adds no
collector, dispatch authority or live policy. The delays below are proposed
defaults pending operational measurement.

## What each path can show

| Path | Evidence available today | Missing evidence and owner | Acceptance delay |
| --- | --- | --- | --- |
| AGAR rooms | A directed proposal is sent. Recorded acceptance includes scheduled work. Running and done have separate states. An explicit refusal in work history means declined. | #1273 correlates authorized handoff and work history records. Ignore ordinary chat, reads and wake signals. | 15 minutes |
| Autospec | A versioned handoff artifact identifies work. Publication alone supplies none of the five delivery states. | [Autospec #5055](https://github.com/berlinguyinca/autospec/issues/5055) adds a dispatch receipt and per-attempt acceptance, execution, completion and refusal. | 30 minutes |
| GitHub issues | An explicit assignment to the intended worker supplies a possible sent timestamp. There is no binding here between that assignment and a worker attempt. | #1272 binds dispatch to issue identity and requires authenticated worker receipts for accepted, running, done and declined. Closure and reassignment cannot substitute. | 30 minutes |
| Muse to fleet | For requests already in the control-plane registry, queued or claimed means sent, accepted means accepted, in_progress means running, completed means done and rejected means declined. There is no verified end-to-end Muse correlation. | #1273 records dispatch and binds the five registry states to the destination attempt. Untracked relays remain unknown. | 15 minutes |

Evidence reviewed includes AGAR handoff state and work history (#383),
the Autospec implementation handoff v1 contract (#3440 and #3441) and
[registry transitions](../../herdr_engineering/control_plane/handoffs.py).
The Autospec conformance receipt certifies a consumer revision. It says
nothing about whether that consumer took a particular job.

## Ledger projection

Validate every immutable observation against the [event schema](../contracts/router-event.schema.json).
Use opaque, scoped references for sender, recipient and task. Resolve them only
after viewer authorization. Authenticate the source and derive tenant and actor
server-side. Never copy prompts, room names or host details into the feed.

Group by tenant, path, dispatch and attempt. A retry after failure or a new
recipient starts a new attempt. Keep task, sender, recipient and the threshold
fixed within an attempt. Deduplicate by group plus source event ID. Quarantine
conflicting replays. Retain source and ingestion times as UTC epoch milliseconds.
Rebuild from source history on out-of-order delivery. An older event cannot
reopen a terminal attempt. Conflicting terminal evidence requires reconciliation.
Show blocked separately. Failure, expiry and cancellation end an attempt without
asserting refusal. Keep missing observations unknown.

When a fresh source confirms the attempt is still sent after its first durable sent time plus
the frozen threshold, upsert one #1258 decision keyed by the group. Include the
authorized task link, both parties, attempt, path, sent time, deadline, latest
evidence and available policy-checked actions. Recheck inside the same transaction
as the upsert. Acceptance, execution evidence, blocking, supersession or a terminal
outcome clears that decision. A stale or inaccessible feed reports unknown and
cannot trigger a decision. Never relay the request through an operator chat.

## Read-only pipeline board

Use stable milestone keys under their owning planning projects (#1259). Resolve the
following sources server-side. Restrict evidence links to authorized viewers.

| Key | Issue | Required service evidence |
| --- | --- | --- |
| pool | [pi-engineering #811](https://github.com/berlinguyinca/pi-engineering/issues/811) | Manager reconciles desired and observed workers |
| runner | [pi-engineering #873](https://github.com/berlinguyinca/pi-engineering/issues/873) | Job attempt has payload start and terminal outcome |
| membership | #1125 §1 | Worker joins both session and room, then leaves or is reaped |
| reservations | #1125 §2 | Planner enforces current limits, including zero capacity |
| identity | #1125 §1 | Per-job identity issued and revoked with audit evidence |
| enrollment-delegation | AGAR #350 (D4) | Scoped enrollment delegation succeeds inside scope and rejects outside scope |

For each row return issue state, service verdict, evidence reference and last
observation time. Missing, stale or inaccessible inputs yield unknown. A current
failed check yields blocked. Require a completed issue and passing evidence for
verified. Otherwise show pending with the outstanding condition. Never infer
three successful checks from closure of #1125 alone. The board has no status
write endpoint. D4 tracks scoped delegation only.

The pool and runner keys belong to `pi-engineering`. Membership, reservations
and identity belong to `herdr-platform`. The `agar` project has two separate
records. Its existing `enrollment` milestone tracks general access, while
`enrollment-delegation` tracks D4. Only the latter belongs on this board.
Migration 0068 adds the missing references without assigning dates. The
planning state alone does not verify a service. Requeues within one attempt
keep the first dispatch time.
