# Management console: what is left of #1256, #1257 and #1260

Checked against `origin/main` at `5b8c228e9` on 2026-12-31. This is a reading of the code and tests. No tests were run. No live system was queried.

Paths below are short. `cp/` is `herdr_engineering/control_plane/`. `t/` is `tests/control_plane/`. `mig/` is `deploy/control-plane/migrations/`.

## The short version

- The rules, the storage and the operator API are built and tested.
- **Nothing uses them to act.** No production code calls `watcher_runner.supervise` or `WatcherGate.reserve`. Only tests do. No watcher target exists. No action adapter is registered.
- Nothing calls `watcher_issues.claim` (issue filing) or `decision_routes.submit_action` (priced exceptions).
- No existing approval card flow asks a policy class. Classes change nothing today.
- Emergency STOP only stops watcher admission. It does not stop any session launch.
- "Approve as class" proposes a class that lives **5 minutes** (`cp/policy_classes.py:56`, `:1269`). Its ceiling is the price of one action. A free action cannot become a class, because a ceiling must be above zero (`:1268`).
- The native app has no control-plane client. It cannot show any of this (`docs/management-handoff.md` in herdr-ios).
- The console branches are merged (PRs #1270 to #1352). The local branches add no unmerged console module or test file.

## 1. Status per checkbox

### #1256 Policy classes

| Checkbox | State | Evidence | Test | Gap |
| --- | --- | --- | --- | --- |
| Class model: name, actions, scope, ceiling, window, creator, suspended | done | `cp/policy_classes.py:152-340`, `cp/class_lifecycle.py:110`, `mig/0071` | `t/test_policy_classes.py:53-130`, `t/test_class_lifecycle.py:94` | Stored in Postgres, not beside the agent rules file. That is fine. |
| Matching action runs without a card and writes an audit record; no match falls back to the card | partly | `cp/policy_classes.py:669` (`evaluate`), `cp/watcher_admission.py:229-315` (attempt row with audit) | `t/test_policy_classes.py:397-446`, `t/test_bound_watchers.py:15` | Only the unused watcher gate calls it. Targets are always `service` (`cp/watcher_admission.py:79`). A refusal makes no card. |
| Lifecycle API: list, create with owner approval, suspend, revoke, widen, narrow; immediate, also for queued actions | partly | `cp/class_lifecycle.py:217-288`; live recheck `cp/watcher_admission.py:188`, `:250` | `t/test_class_lifecycle.py:94`, `:132`, `:238`; `t/test_bound_watchers.py:22`; `t/test_watcher_runner.py:19` | No narrow (revoke and propose again). A new proposal creates no inbox item. |
| "Approve as class" with the narrowest scope | partly | `cp/policy_classes.py:1208`, `cp/decision_routes.py:95`, `:340-430` | `t/test_inbox_class_proposal.py:32`, `:134` | No producer calls it. 5 minute window. One-action ceiling. |
| Weekly audit digest: runs, spend, anomalies, recommendations; in-app and as a digest entry | partly | `cp/policy_classes.py:1377`, `:1620`; `cp/activity_digest.py:494`; `cp/watcher_reports.py:15` (`GET /api/v1/watchers/weekly`) | `t/test_policy_classes.py:735-875`, `t/test_bound_watchers.py:56` | Watcher attempts only. Pull only. No weekly entry, no app view. |
| Tests: matching, ceiling, suspend mid-queue, audit completeness | partly | as above | `t/test_policy_classes.py:363`, `:377`, `:437`; `t/test_watcher_admission.py:82` | No end-to-end test from a real producer. |

Acceptance (a week with zero cards): **not met and not testable today.**

### #1257 Watchers, run caps, Emergency STOP

| Checkbox | State | Evidence | Test | Gap |
| --- | --- | --- | --- | --- |
| Action envelope per target, bound to a class | partly | `cp/watcher_admission.py:52-96` | `t/test_watcher_admission.py:347`, `t/test_bound_watchers.py:15` | No config loads envelopes. No remediation code. |
| Hard run caps over rolling windows, per target, persisted | partly | `cp/watcher_admission.py:275-288`, `mig/0070`, `mig/0076` | `t/test_watcher_admission.py:38`, `:414`; `t/test_bound_watchers.py:214` | Attempts persist. The cap value comes from the caller. Target and agent share one number. |
| Cap or repeated failure: stop, file an issue, one inbox item | partly | `cp/watcher_admission.py:317-390`, `cp/watcher_issues.py:87-165`, `mig/0075`, `mig/0078` | `t/test_bound_watchers.py:37`, `t/test_watcher_issues.py:29`, `:74` | The inbox item is made. Nothing sends the issue. |
| Emergency STOP for watcher actions **and new session launches** | partly | `cp/watcher_admission.py:132-157`, `:237`, `:393-485`; cancel in `cp/watcher_runner.py:86-105` | `t/test_watcher_admission.py:66`, `:104`, `:422`; `t/test_watcher_runner.py:19`, `:146` | Launches are untouched. No urgent inbox item (the reason exists, `cp/decision_inbox.py:45`, but nothing submits it). No CLI command or button. |
| Status per target: healthy, fixing n of cap, needs decision; API and SSE | partly | `cp/watcher_reports.py:107-164`, `cp/api.py:6019` | `t/test_bound_watchers.py:131` | No probe, so no "healthy". SSE is a hint from the serving process only. |
| Seed targets: Pi launcher, Woodpecker auth, backup freshness | missing | only notes in `docs/operations/watcher-issues.md` | none | Signals exist in part: `cp/ci_monitor.py:46` (401), `herdr_engineering/control_plane_backup_status.py:92` (age of the control-plane dump, not the target in the issue). |
| Tests: caps across restart, STOP in flight, issue payload and dedupe | done for the library | as above | `t/test_watcher_admission.py:38`, `t/test_watcher_runner.py:19`, `t/test_watcher_issues.py:29`, `:207` | The staging kill test is missing. |

Two traps in the built code:

- **Deny is permanent.** A denied pause card can never be released (`docs/operations/management-console.md`, "Releasing a single pause"; `t/test_watcher_admission.py:286`).
- **A lapsed class is silent.** An expired or used-up class returns `outside_policy` (`cp/watcher_admission.py:250-272`). No card, no inbox item. The watcher just stops helping.

Also: an attempt left open by a dead supervisor blocks release until code settles it. No route does that.

### #1260 Console boards

| Checkbox | State | Evidence | Test | Gap |
| --- | --- | --- | --- | --- |
| Coordination: host, agent, model, state, elapsed, blocked-on, handoff state | done | `cp/console_boards.py:80-163` | `t/test_console_boards.py:44`, `:78`, `:124` | "Elapsed" is time since the first retained report. Waiting and parked states appear only if a producer reports them. |
| Coordination actions: nudge, restart, reassign, park; gated and audited | missing | `cp/console_boards.py:220` (`"actions": []`) | none | All four. |
| Health: watcher status plus DLQ depth, backup freshness, auth health | partly | `cp/console_boards.py:166-188`, `cp/watcher_admission.py:487` | `t/test_console_boards.py:99` | Hosts and watchers only. |
| Budget: spend per project and provider vs caps, run caps, account quota, routing posture | partly | `cp/console_boards.py:195-219`, `cp/watcher_reports.py:67` | `t/test_console_boards.py:178`, `t/test_bound_watchers.py:214` | No provider split, no account quota, no routing posture. |
| One snapshot, then SSE deltas; sized for a tablet | partly | `cp/api.py:3689`, `cp/console_boards.py:180` | `t/test_console_boards.py:87` | Snapshot and 100-row limit exist. No deltas, only refresh hints. |
| Tests: state transitions, cap check on restart, snapshot/delta consistency | partly | | `t/test_console_boards.py:44`, `:136` | No restart action and no deltas to test. |

## 2. Design for the missing parts

Same Postgres, same server, same tables. Every new feature is off until configured.

### 2.1 Classes that can be used

- A proposal from an approval gets a 7 day window (the current maximum) and a ceiling of at least 1.00 in its currency. Run limits stay in the envelope. Activation still needs the owner.
- The weekly digest offers "renew". It creates a new proposal with the same terms. It never activates it.
- Narrowing stays "revoke, then propose". The digest can prepare that proposal.
- Any operator may suspend. Only the owner approves, resumes, widens and revokes. Stopping should be easy.
- A new proposal made through the API submits one `policy_class_proposal` inbox item.

### 2.2 One admission door for all automatic actions

Extend `WatcherGate`. Do not add a second ledger.

- Data: add `target_kind` (default `service`) to `watcher_attempt` and to `Envelope`, so repo and host scopes work.
- Envelopes live in fleet config, `sections.control_plane.values.action_envelopes`: id, target kind and name, project, action, class, cost, limit, window. A client never sends limits, cost or actor.
- API for producers on other hosts:

```
POST /api/v1/actions/admit   {"envelope": "<id>", "operation_id": "<stable>"}
  200 {"admitted": true, "attempt_id": "...", "expires_at": "...", "generation": 7}
  200 {"admitted": false, "reason": "emergency_stop|outside_policy|cap_exhausted|duplicate|unverified_spend|no_envelope"}
GET  /api/v1/actions/{attempt_id}         {"still_allowed": true}
POST /api/v1/actions/{attempt_id}/finish  {"failure_code": null}
```

- The actor comes from the caller's key. A key may only use envelopes that name it.
- State changes: admitted, then settled (ok, failure code, or interrupted). This is what exists now.
- Refusal with `outside_policy` or `unverified_spend`: the producer shows its normal card. The server also calls `submit_action` for one deduplicated inbox item. For a watcher this item is the only card.
- Failure: any error, timeout or odd reply means "not admitted". A lost reply is never retried with a new `operation_id`.

### 2.3 Watcher runtime and the three targets

- A thread in the control-plane server, like the decision schedule thread. It uses its own database connections and `supervise`. SSE hints then work.
- Config: `sections.control_plane.values.watchers`: target, probe name, envelope id or none, owning repo. No list means no thread.
- Probes and actions are named functions in the repo. Config never holds a shell command.
- Data: migration `0082` adds `watcher_probe(target primary key, state, code, observed_at, since)`. State is `healthy`, `unhealthy` or `unknown`. A stale row reads as unknown.
- A target with no envelope is observe-only. An unhealthy result then opens one escalation (add reason `unhealthy` to the `watcher_escalation` check). One inbox item, one issue, no retry.
- Board status: healthy, fixing (n of cap, action), needs decision, stopped, unknown.
- Seeds, all observe-only at first:
  - Pi launcher: needs scheduler evidence. The launch token works once. Never resubmit the same job.
  - Woodpecker auth: no supported renewal procedure is written down.
  - Backup freshness: the watcher does not authorize a restore or an unscheduled backup.
- Issue delivery: after an escalation, `outstanding`, then `claim`, create the issue, then `linked`. If the result is unclear, search for the marker and stop. A tracker check calls `confirm_closed`. No delivery during STOP.

### 2.4 Pause lifecycle fixes

- `POST /api/v1/watchers/reopen {"target": "..."}` (owner): makes a new card for a denied pause.
- At start, the runtime settles its own lapsed open attempts as `unverified`. It never runs them again.
- A lapsed or suspended class opens one inbox item per target until the class changes.

### 2.5 Emergency STOP for every actor

The switch stays `watcher_control`. The route stays `/api/v1/watchers/stop`. Its meaning becomes fleet-wide.

| Actor | Where it is checked | In-flight work |
| --- | --- | --- |
| Watcher actions, action API | built (`cp/watcher_admission.py:237`) | cancelled within about a second (built) |
| Fabric scheduler execution claim | server side, `cp/scheduler_service.py:444` | claimed jobs are not recalled |
| CI fix dispatch | server side, `cp/ci_fix.py:339` | the runner stops the agent it started |
| Collab spawns, helpers, assistant runtimes, summary fixes | collab service, `cp/collab.py:3354`, `:4133`, `:5881` | `collab-spawn.py` checks again before each agent in a batch |
| Supervisor `dispatch`, `restart`, `run --apply` | host client, `herdr_engineering/supervisor/` | no further keys or prompts are sent |
| Handoff successor launch | host client, `herdr_engineering/handoff_controller/` | the source pane stays open |
| Pi rollout restart, fleet-watch self-restart | host client | no further panes are restarted |
| Terminal gateway `/v1/launch` and handover dispatch (not on main yet) | gateway | refused with a clear message |
| autospec, AGAR Slurm launches | follow-up issues in their repos | until then: **not covered** |
| A command typed by hand in a terminal | not checked | not covered |

Collab runs as its own service. It reads STOP over HTTP like a host client.

Host client contract:

- `GET /api/v1/watchers/stop` right before each launch, 2 second timeout. Never cache "allowed".
- Only `200` with `stopped: false` and a whole-number `generation` allows a launch. Everything else refuses.
- Work that started under an older generation stops at its next step, even after a release.
- Host setting `stop_gate: off | required`. Default off during rollout. A required gate that cannot reach the server refuses.
- Hosts use a new key role that can only read STOP. Today the route needs a viewer or operator key.
- The server records launcher name, last check and generation. The status shows who is covered. Until a launcher appears there, the UI must not call STOP fleet-wide for it.

Engaging STOP (any operator) also submits one urgent `emergency_stop` inbox item. Release stays owner-only with the observed generation. Release restarts nothing.

Known limit: with the database down, STOP cannot be set. Connected actors also cannot be admitted, so they still do nothing. Unconnected ones keep going.

### 2.6 Boards

- Actions: `POST /api/v1/sessions/{session_id}/actions {"action": "nudge|restart|reassign|park", "operation_id": "..."}`. A human tap is its own approval and is audited. `restart` also goes through admission, so caps and STOP apply. `reassign` uses the existing handoff path. `park` sets a flag that watchers respect.
- Dead, fixing, working: a session watcher target carries the `session_id`. The board joins the two.
- Health: add dead-letter count, backup age and auth state from existing checks. Each has `observed_at`. Missing means unknown, not healthy.
- Budget: add provider split, account quota and routing posture as read-only values. Unknown stays null.
- Updates: keep "hint, then fetch the snapshot". Add a `revision` to the snapshot and to each hint. This is simpler than row deltas and cannot drift. It differs from the issue text.
- App access: the gateway proxies boards, decisions and STOP with its own scoped key. The app never holds an operator key.

## 3. Safety

**Today** the system does nothing on its own through these features.

**After this work it may, without asking:**

- probe targets and record results;
- open one inbox item and one deduplicated issue per incident;
- run a named action only with: a configured envelope, an active class that covers it, room under the run cap and ceiling, and STOP off.

It may never approve, resume or widen a class, raise a cap, release a pause or release STOP.

**Limits.** Class window 60 seconds to 7 days, ceiling up to 1,000,000, 200 live classes (`cp/policy_classes.py:42-48`). Run cap 1 to 100 per 60 seconds to 7 days (`cp/watcher_admission.py:70-74`). Costs are admitted estimates, not invoices.

**Who.** Any operator key can propose a class. Only the configured `policy_class_owner` can change authority today, including suspend (`cp/class_lifecycle.py:240`). Section 2.1 opens suspend to all operators. Only `watcher_stop_owner` releases STOP or a pause. Without that setting, STOP can be engaged but not released through the API.

**Control plane unreachable.** Do nothing. No admission, no launch by a connected actor, running watcher actions are cancelled. A finished external action cannot be undone. This makes the control plane a single point of failure for automatic launches. Hand-typed work continues.

**Switch off**, from fastest to most complete: engage STOP; suspend the class; remove the `watchers` or `action_envelopes` config and restart.

**Check before rollout.** All console routes need configured API keys. A server in single-operator mode with no keys refuses them (`cp/api.py:610-617`, `cp/decision_routes.py:442`). This review did not check how the live server is set up.

## 4. Pull requests, in order

Each one ships alone. Tests use a real database and real HTTP.

| # | Content | Acceptance test |
| --- | --- | --- |
| 1 | Usable classes: proposal terms, renew, suspend by any operator, inbox item for a proposal | Approve-as-class of a free and of a priced action gives an inactive 7 day proposal. A second operator can suspend but not resume. |
| 2 | STOP on server claims (scheduler, CI fix), urgent inbox item, `herdr-eng console stop\|status` | With STOP on, both claims refuse and nothing is marked claimed. One urgent item. After release they work. |
| 3 | STOP host client and read-only key role; handoff, supervisor, Pi rollout, self-restart, collab runners | For each launcher: STOP on, server down, and bad reply all start nothing. A batch stops after the current agent. Status lists every launcher. |
| 4 | Watcher runtime, observe-only, three probes, `watcher_probe` | A failing fixture probe shows needs decision, one inbox item, no action. A stale probe shows unknown. Restart adds no duplicate. |
| 5 | Issue delivery and closure check | Against a local fake of the tracker HTTP API: one issue per incident; a lost reply creates no second one. (Decide whether this fake is acceptable under the no-fakes rule, or use a test repository.) |
| 6 | Pause lifecycle fixes | A denied pause can be reopened. A lapsed open attempt is settled. An expired class raises one item. |
| 7 | First action adapter | Staging: kill the process repeatedly. Restarts within cap, then one issue and one item, no pings. STOP mid-test halts it until release. (#1257 acceptance) |
| 8 | Action admission API and the first approval surface | In-scope actions make no card and each has an audit row. Out-of-scope makes one card. Suspend stops the next queued action. |
| 9 | Weekly digest entry, all admitted actions, renew and narrow proposals | A week of seeded receipts gives one entry with correct totals and anomalies, and no per-event ping. |
| 10 | Board signals: health, budget, revision, watcher-to-session link | One snapshot renders all three boards. A killed session shows dead, fixing, working after hint and fetch. Missing sources read unknown. |
| 11 | Board actions | Restart is refused at cap and during STOP. Every action has an audit row. A viewer cannot act. |
| 12 | Gateway proxy, then app screens (herdr-ios) | A control device lists and resolves decisions and engages STOP. A view device cannot. No operator key on the device. Needs the gateway pull requests merged first. |

PRs 1 to 3 close the safety gaps. No automatic action exists before PR 7.

## 5. Decisions for the owner

1. **What does STOP block?** Recommend: every automated launch and every launch from the app. Do not kill running sessions. Do not block commands typed by hand.
2. **Where can STOP be released?** Recommend: the app can engage it. Release only from the CLI with the owner key, so a lost tablet cannot undo a stop.
3. **How long does a standing approval last?** Recommend: 7 days with one-tap renew in the weekly digest. Longer classes would need a change to a deliberate limit.
4. **What is the first automatic action?** Recommend: none until the three probes have run observe-only for a week. Then one restart of a herdr-owned service that is safe to run twice. Keep Pi job launches and credential renewal manual until each has a written procedure.
5. **Which approval cards get classes first?** Recommend: the source of most cards you see now, counted over one week. If that is AGAR rooms, the work starts in the AGAR repo and calls the action API. Without this, #1256 cannot meet its acceptance.
