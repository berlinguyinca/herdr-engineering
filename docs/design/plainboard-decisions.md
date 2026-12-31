# Decision semantics from PlainBoard (#1360, input to #1258 and #1256)

## Verdict

- Adopt: optional decisions, a recommendation, a deadline, one reminder, self-decide only with a recorded reason.
- Self-decide may apply to one new item type only: a choice between options that are already allowed.
- No item type that exists today may self-decide. All of them wait for the owner.
- A deadline never applies the recommendation by itself.
- This needs a migration and a change to the #1258 rule that only exceptions enter the inbox. The owner must approve that.

Read on 2026-12-31. PlainBoard at commit [`c32ddb84`](https://github.com/hthoene/plainboard/tree/c32ddb84703bf128a9da99926926ef333bb6b2b2). Our paths are in this repository.

## What PlainBoard does

- A decision is `optional` or normal. Only optional ones may carry `recommended_option` and `decide_by` (`app/plainboard/services/decisions.py:45`, `app/plainboard/models.py:1545`).
- The team waits for a normal one. Only the user may answer it (`decisions.py:168`).
- The manager agent may answer an optional one, with a reason (`decisions.py:170`). It is recorded as "decided for the user".
- After `decide_by` the manager agent is woken once (`app/plainboard/orchestration/standstill.py:83`, marked in `reminded_at`).

Corrections to #1360 and #1347:

- Nothing "expires into the recommendation". The manager decides then, and may choose something else. The user can still answer first.
- The one reminder goes to the manager agent, not to the user.
- Without a deadline, the decision comes up again when the whole team is idle (`app/plainboard/services/standstill.py:71`).
- "Self-decide" means the manager agent decides. PlainBoard itself never takes the recommendation.

## What we have today

#1258 is merged. It is not a queue of blocking questions. It is an exception-only, batched inbox.

- Four item types: `out_of_class`, `policy_class_proposal`, `escalation`, `money_decision`. Routine items are refused (`herdr_engineering/control_plane/decision_inbox.py:29`, `:335`, `:514`).
- Answers are fixed: `approve`, `deny`, `approve_as_class` (`decision_inbox.py:48`, `deploy/control-plane/migrations/0069_console_decisions.sql`).
- Only an operator can read or resolve over HTTP (`decision_routes.py:442`).
- Every digest shows all pending items again, up to 100 (`decision_routes.py:278`). Digests run at 08:00 and 18:00 by default.
- No field says whether work waits. There is no recommendation, deadline or reason.
- Production producers I found file escalations only: unaccepted dispatch (`router_evidence.py:636`) and exhausted repair cap (`watcher_admission.py:330`). `submit_action` (`decision_routes.py:95`) is documented but I found no caller in the code or tests.
- Policy classes are evaluated for watcher remediation (`watcher_admission.py:274`). General class execution is still open in #1256.

## The decision object

| Field | Meaning | Today | Change |
|---|---|---|---|
| `optional` | Nothing waits for it | none; `routine` means "audit only" | new column, default false |
| `options` | What can be chosen | the three fixed answers | keep for v1 |
| `recommended_option` | Producer's suggestion | none | new, `approve` or `deny` only |
| `decide_by` | When the producer may self-decide | none | new `timestamptz` column, optional only |
| `resurfaced_at` | The one reminder | none | new column |
| `decided_by_kind` | `operator` or `agent` | only `actor` text in `console_resolution` | new column, default `operator` |
| `reason` | Why the agent decided | none | new column, required when `agent` |

Rules:

- Normal is the default. A missing or unknown value means normal.
- Do not reuse `visible_until`. It hides an item (`0073_router_evidence.sql`), it does not expire a choice.
- Send the deadline as a duration and compute the time once, at insert. A retried submit must produce the same snapshot (`decision_routes.py:253`).
- `approve_as_class` is never a recommendation and never a self-decision. It creates authority.
- "Resurface once": pending items already repeat in every digest. So at `decide_by`, mark the item once and tell the producer once. No extra alert to the owner.
- A self-decision goes through a trusted server path, not the operator route. It takes the same row lock. The first answer wins.
- A self-decision is shown in the weekly audit digest (#1256) with its reason. It authorises nothing: the action is checked against its class when it runs.

## Which classes may self-decide

| Item | Self-decide? | Why |
|---|---|---|
| New type `optional_choice`: reversible choice inside work already approved, no spend, no new target | Yes, after `decide_by`, with a reason | Grants nothing |
| `out_of_class` | No | No class covers it, so there is no authority to use |
| `policy_class_proposal` | No | #1256 requires the owner |
| `money_decision` | No | It exists only above the ceiling |
| `escalation`: `judge_double_fail`, `security_sensitive_action`, `emergency_stop` | No | Safety |
| `escalation`: `self_healing_cap_exhausted`, `dispatch_unaccepted` | No | The automation already failed or got no answer |
| Anything that touches the protected class, merges, deploys, deletes, credentials or people outside | No | Cannot be undone, or widens trust |

An action inside an active policy class needs no decision at all (#1256). Do not file one.

## Changes this implies

1. Spec update: admit `optional_choice` as a fifth type, non-urgent, shown after the exceptions, not in the urgent count.
2. Migration: the columns above, plus a check that `agent` requires a reason.
3. `DecisionDraft` gets the new fields with defaults, so stored snapshots still restore.
4. API and app (herdr-ios #41 boundary): show "optional", the suggestion and the deadline.
5. Tests: an agent cannot resolve any other type; a self-decision needs a reason; one reminder survives a restart; owner and agent answering at once gives one result.

## Open questions

- Does the owner accept non-exception items in the inbox at all?
- Are free-form options needed, or is approve/deny enough? Free options change the database check and the clients.
- May a self-decision be overturned later, and who undoes the work?
- Should optional items count in the badge?
