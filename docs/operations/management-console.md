# Management console operator guide

Use the native app for session questions and the control plane for fleet-wide
exceptions. This guide tracks [#1255](https://github.com/berlinguyinca/herdr-engineering/issues/1255).
Before relying on a management action, check that the connected server and
app both expose it. A spoken message sent to a terminal can start real work.

## Voice commands available in the inspected app

These instructions match HerdR iOS revision `71c1ade`. The
[voice directory](https://github.com/berlinguyinca/herdr-ios/blob/71c1ade/HerdrKit/Sources/HerdrKit/VoiceDirectory.swift)
can read agent status and switch sessions. The
[Talk loop](https://github.com/berlinguyinca/herdr-ios/blob/71c1ade/HerdrKit/Sources/HerdrKit/Talk.swift)
handles messages and answers. Check the selected agent and host before dictating.

**Check status.** Say **Workbench agent status** or **Workbench list agents**.
The app reports the number of top-level agents, flags stale status, and reads
up to six current entries. This local read needs no confirmation. To change
sessions, say **Workbench switch to** followed by the agent name. Add **on**
and the computer name if needed. An ambiguous or stale match leaves you in place.

**Review a decision.** When Talk offers another agent's pending question, say
**Workbench review decision** or **stay here**. Switching requires the same
agent to still be waiting. It sends no answer. For an answerable question,
say the option number or words, or dictate the requested text. After readback,
say **confirm answer** within 15 seconds. If the question changes or the app
requires on-screen input, answer on screen.

**Send a message.** By default, after 1.8 seconds of silence an ordinary
message enters a two-second countdown. Further speech can restart dictation.
A short addition can trigger readback. To require review, enable **Read messages
back before sending in Talk** in
[Voice settings](https://github.com/berlinguyinca/herdr-ios/blob/71c1ade/App/VoiceSettings.swift).
Say **confirm message** within 15 seconds of readback. With **Add a word to each confirmation**
enabled, append the spoken check word to either confirmation. Use the exact
phrase shown. A confirmed message or answer has a final two-second countdown.
Speaking during this final countdown cancels the reviewed send. Say **cancel**
to discard a review. Saying **stop** in Talk does not halt the fleet.

The six management operations below have no dedicated voice confirmation
in this revision. Unprefixed speech may be sent to a terminal as a message.

| Intended flow | Dedicated voice action | What to use now |
| --- | --- | --- |
| Inbox batch | Unavailable | Inspect the attention list for individual session questions. |
| Fleet status | Unavailable | Say **Workbench agent status** for an agent summary. Inspect the Health board separately. |
| Watcher report | Unavailable | Read the affected service's latest health check and logs. |
| Emergency STOP | Unavailable | Run `herdr-eng console stop`, read what it does [not cover](#emergency-stop), and pause those targets separately. |
| Approve as class | Unavailable | Review the individual request. A single approval creates no standing authority. |
| Move milestone | Unavailable | Change the target date in the owning tracker and verify the recorded change. |

## Board definitions and rollout checks

These are the intended contracts for #1256–1261. Check each capability in the
deployed build before treating a missing value as a healthy state.

| Board | Source and interpretation |
| --- | --- |
| Projects and timeline | Project and milestone records provide the target dates. Explicit session links establish membership. Count blocked sessions and overdue open work separately. An undated item stays in project detail. |
| Coordination | Current session records and accepted handoff receipts identify the host, agent and waiting reason. A sent handoff needs an acceptance receipt before it can count as running. |
| Health | The latest successful probe and persisted remediation attempts determine healthy, fixing or needs decision. An unavailable probe gives no evidence of recovery. |
| Budget | Price recorded input, output and cached tokens using configured provider rates. Unknown prices and absent caps stay unknown. A displayed estimate cannot authorize spending. |
| Inbox | Count unresolved exceptions by stable `decision_id`. Use `session_id` for context. A session question, failure or completion stays in native [#41](https://github.com/berlinguyinca/herdr-ios/issues/41). |
| Weekly audit | Group execution receipts by approval class. Check targets, results and spend against the allowed scope, time window and ceiling. Investigate first-time targets, repeated failures and near-limit spend before considering a wider class. |

## Dispatches awaiting acceptance

An overdue attempt with fresh, authorized evidence of delivery can produce
one nonurgent `dispatch_unaccepted` item. Compare the attempt number and
deadline with the [dispatch receipts](router-evidence.md). Verify the worker
has not already accepted the assignment before requesting follow-up.
The decision records a preference and never retries a delivery. An expired
grant hides the item. Check the source again before assuming work resumed.

## Controls to verify before enabling automation

See [watcher admission and Emergency STOP](watcher-admission.md) for operator access, owner release and rollout limits.

1. A new approval class requires explicit owner confirmation. Review exact actions,
   repositories, hosts, services, spend limit and expiry. Approve as class prepares
   a narrow proposal. Activation is a separate decision.
2. Suspend a class to stop its next queued action. Verify the next execution checks
   current authority. Revoke a class that must remain disabled.
3. Watchers may use only a documented restart, reauthentication or requeue action
   for a configured target within an active class and run cap. They cannot grant
   themselves permission, widen the scope or reset a cap.
4. [Emergency STOP](#emergency-stop) blocks watcher admission, fabric
   scheduler execution claims, automatic CI fix dispatch and the host launchers
   whose [stop gate](#host-stop-gate) is required, and cancels cooperative
   operations running through the watcher supervisor. Other launchers and
   detached processes can still run. Pause them separately and
   confirm that each target stopped. Only the owner may release the switch.
5. Check the morning and evening exception batches for policy proposals,
   out-of-class actions, escalations and spending above a ceiling. Immediate
   notification is limited to enabled security and emergency overrides.

## Emergency STOP

```bash
herdr-eng console status  --api-key-file ~/.config/herdr-engineering/operator.key
herdr-eng console stop    --api-key-file ~/.config/herdr-engineering/operator.key
herdr-eng console release --generation 3 --api-key-file ~/.config/herdr-engineering/owner.key
```

The commands use the control plane from `host.json`, or `--control-plane URL`.
The key file must have mode 0600. A host's agent or ingest key cannot read or
change the switch: `status` needs a viewer or operator key, `stop` an operator
key, and `release` the key of `watcher_stop_owner` plus the generation that
`status` showed. A host's `stop_reader` key can read the switch and nothing else.
A failed command means the state is unknown, not released.

While STOP is engaged, or while the server cannot read it, the server refuses:

- watcher actions;
- fabric scheduler execution claims (`/api/v1/scheduler/reservations/claim`
  answers 409 and the reservation stays unclaimed);
- automatic CI fix dispatch (`/api/v1/ci/fix/claim` returns no request, with the
  reason, and the request stays queued).

The check is part of the transaction that records the claim. A STOP call does
not return while a claim is still committing, and no claim succeeds after it
returns.

**Jobs already claimed are not recalled.** A scheduler execution that holds its
claim, and a CI fix runner with a claimed request, carry on. Cancel or stop them
in their own controls. Running sessions are not killed. Release restarts nothing;
a queued CI fix is handed out at the runner's next poll, and the queue timeout
still counts the time spent stopped.

### Launchers on hosts

Launchers that run on a host check STOP themselves, right before each launch,
when the host is set to require it (below). A check allows only a `200` reply
with `stopped: false` and a whole-number `generation`, within 2 seconds. Anything
else starts nothing: STOP engaged, server unreachable, missing or refused key,
unreadable setting, unexpected reply. "Allowed" is never cached. Work that began
under an older generation stops at its next step, even after a release.

| Launcher (name in `status`) | Checked before | When refused |
|---|---|---|
| `supervisor-run` | typing into a pane (`herdr-eng supervisor run --apply`) | Nothing is typed; the reason is printed. `--once` exits 2; the loop asks again next cycle. |
| `supervisor-dispatch` | each item of `supervisor dispatch run --apply` | The items already launched are listed; relaunch the others with `--only <step>`. |
| `supervisor-restart` | each item of `supervisor restart run --apply` | The actions already done are printed; run it again for the rest. |
| `handoff-controller` | each attempt to launch a successor | The source pane stays open, the chain waits (`handoff.waiting`) and goes on after release. |
| `handoff-autopilot` | telling a session to hand itself off | No instruction is given; the next turn boundary asks again. |
| `pi-rollout` | each `/quit` and each continue prompt | The pane in progress is finished; the others are `not_started` and the command exits non-zero. |
| `fleet-watch` | the loop's restart of itself | The restart is held and asked for again on every pass. |
| `collab-spawn` | claiming a fleet request, creating its agents, and each agent | An unclaimed request waits (it can still expire). In a claimed one the remaining agents are reported failed and must be requested again. |
| `collab-helper` | claiming a helper (summary fixes included) and starting it | An unclaimed helper waits; a claimed one is reported failed. |
| `assistant-runtime` | claiming a runtime and starting its worker | A queued runtime stays queued; a claimed one is reported failed. |

**A person or automation.** The supervisor's `--apply` commands and `pi-rollout`
restarts are checked whoever types them: they are automation entry points and
the code cannot tell reliably. Not checked: commands typed into Herdr or a
harness by hand, a handoff an agent or a person launches itself with
`herdr-handoff takeover`, a fleet-watch unit restarted by systemd after a crash
or its watchdog, and sessions that are already running.

**Not covered:** terminal gateway launches; autospec and AGAR Slurm launches; a
handoff launched with `herdr-handoff takeover` by an agent or a person; commands
typed by hand in a terminal.

`console status` lists a launcher as covered only when a host reported a check
by it in the last 7 days, with host, time and generation. A launcher or host that
is not listed is not covered: its gate may be off, or it may not have launched
anything. Only checks made with a `stop_reader` or operator key are recorded.

### Host stop gate

The gate is **off** by default; off means no request and no change in behaviour.
To turn it on for a host:

1. Create a random key and add it to `control_plane.api_keys` with the role
   `stop_reader`, then restart the control plane. That key can only call
   `GET /api/v1/watchers/stop`.
2. Put the key in `~/.config/herdr-engineering/stop-read.key`, mode 0600.
3. Write `~/.config/herdr-engineering/stop-gate.json`:

   ```json
   {"stop_gate": "required", "key_file": "~/.config/herdr-engineering/stop-read.key"}
   ```

| Setting | Meaning |
|---|---|
| `stop_gate` | `off` or `required`. No file is `off`. A file that cannot be read, or any other value, refuses. |
| `key_file` | The key file: a regular file, mode 0600. Also needed on a control plane without `api_keys`. |
| `control_plane_url` | Optional. Default: `control_plane_url` of `host.json`. |

The host is named by `host_id` of `host.json`, else its hostname. The setting is
in its own file because `herdr-eng fleet join` rewrites `host.json`. To
turn the gate off for new work, set `"stop_gate": "off"` or remove the file.

The collab runner loads `stop_gate.py` from beside `collab-spawn.py`; re-run
`collab-sync.sh install` so that both are installed.

Each engagement adds one `emergency_stop` escalation to the decision inbox, in
the same transaction as the switch. If the item cannot be made, STOP is engaged
anyway, the route answers `"announced": false` and `console stop` warns;
repeating `stop` then makes the missing item. An engagement never gets a second
one. Resolving it does not release STOP. It is stored as urgent; as with every urgent item,
`decision_schedule.urgency_override_enabled` decides whether it is delivered
ahead of the digest times.

## Policy class operations

On a server with migration 0071, authenticated operators can inspect
`GET /api/v1/policy-classes`. Each class has a lifecycle `version`.
Only the configured owner can approve or change authority. The optional
`sections.control_plane.values.policy_class_owner` setting must identify a
configured operator by principal ID. With no owner configured, approval
and lifecycle changes are disabled.

To propose a class, POST a JSON object to the list endpoint. Supply
`name`, `action_types`, `scope`, `spend_ceiling`, `currency` and
`window_seconds`. Specify the project and milestone if they constrain the
grant. A proposal starts no work. Review the resulting proposal including
every target and the expiry interval.

Use `POST /api/v1/policy-classes/{name}/{operation}` for the following
changes. Always send the version just reviewed. A 409 response means
the version changed, so read the class again before deciding.

| Operation | Additional fields | Effect |
| --- | --- | --- |
| `approve` | `confirmed` set to true | Starts the window for a proposed class |
| `suspend` | None | Removes authority until resumed |
| `resume` | `confirmed` set to true | Restores the remaining time within the original window |
| `widen` | `confirmed` set to true, `field`, `value` and `reason` | Expands one field of an active class |
| `revoke` | None | Ends authority permanently |

For narrower authority, revoke the old class first, then propose and review
a smaller replacement under a new name. Expired classes also require a new
proposal. A null spend balance means no verified ledger was supplied.
These endpoints record authority. Only an executor that checks the current
grant and reserves the charge at dispatch can use it.

## Failure playbook

| Condition | Signal | One recovery step |
| --- | --- | --- |
| Cap exhausted | Attempts reach the configured window limit | Open the linked escalation and resolve the cause before retrying. |
| Judge double failure | Two failed evaluations on the same work | Review both verdicts and return the item for a scoped repair. |
| Stop left engaged | New launches remain halted after an incident | Have the owner verify recovery and explicitly release the stop. |
| Digest anomaly | A new target, unexpected spend or repeated failure appears | Suspend the affected class while investigating the receipts. |

Any change to approval classes, watcher permissions, inbox item types or voice
confirmation must update this guide in the same pull request. Record the app
revision and the observed confirmation behavior before marking a voice action available.


Changing or removing `policy_class_owner` requires a control-plane restart.
The previous owner retains authority until the running server restarts.

## Remediation decisions

The watcher checks the registered class both at admission and before work.
An unregistered grant, a suspended or revoked class, and a changed envelope
all stop the next action. Class writes and admission checks coordinate in
PostgreSQL. A policy change cannot recall an external side effect already sent.

A target reaching its rolling cap or failing twice with the same code creates
one nonurgent remediation decision in the same transaction as the pause.
Review the interruption and its recorded reason. Routine admissions remain
in the audit ledger. Resolving the card alone never resumes a paused target.

### Releasing a single pause

1. On `GET /api/v1/watchers/status`, match the target and its current
   `decision_id`. Inspect the private log and verify that outstanding actions
   have settled. Check the [issue receipts](watcher-issues.md#recurring-incidents) for an existing
   report. An unconfirmed delivery or open issue blocks a duplicate draft.
2. Resolve the corresponding decision through the authenticated
   [decision API](decision-inbox.md). A denial is permanent: a resolved card
   cannot be resolved again, a release requires an approval, and the open pause
   prevents a new card. No HTTP route can release that target afterwards. To
   keep the target paused for now, leave the card unresolved instead.
3. After approval, the configured `watcher_stop_owner` can post
   `{"decision_id":"<current decision ID>","generation":<observed generation>,"confirmed":true}`
   to `/api/v1/watchers/resume`. Use the integer generation from a fresh status
   read. The global STOP must be off. An HTTP 409 means the release did not
   occur. Check for unfinished work, a changed generation or an obsolete card.
   An attempt abandoned by a dead supervisor also counts as unfinished, even
   after its window lapsed. It blocks the release until trusted code settles it
   with `WatcherGate.finish`. No HTTP route does this.
4. Refresh status. The release records the owner and generation, without
   launching work or clearing charges. If the window still has no capacity,
   a new attempt will pause the target again. Failures from before the release
   no longer count toward a repeated-failure pause.

### Reading status

Operators can read `GET /api/v1/watchers/status` for up to 100 targets.
The 24-hour total is separate from the last admitted limit and rolling
attempt count. Earlier receipts show an unknown limit. Check the
[board access rules](console-boards.md) for stop state and refresh behavior. A settled command does not
certify target health. A lapsed, unfinished attempt stays unknown.

`GET /api/v1/watchers/weekly` summarizes settled attempts admitted over
the last seven days. Compare successful, failed and interrupted settlements
separately from estimated spend. A cancelled operation or withdrawn grant uses
an attempt without generating a repeated-failure decision. The target shows
`stopped` until a newer attempt or escalation changes its state. Cost is the
amount reserved at admission, never an invoice. A report with incomplete or
inconsistent class history or more than 5,000 rows
reports unavailable instead of silently dropping observations.

## Approve as class

For a priced exception, compare the displayed action, target, project,
milestone, duration and ceiling with the one-off request. Choose
`approve_as_class` to create an inactive proposal. Check its version and
scope on the policy class list. The configured policy owner must separately
confirm activation. If the name already exists, review that class before
resolving the pending decision. A name-only handoff has no executable terms
and needs a separate proposal. See the [decision workflow](decision-inbox.md#producing-a-scoped-class-proposal).

## Reading a watcher budget

Compare both counts in [attempt budgets](console-boards.md#attempt-budgets)
with the recorded limit. The agent may already have spent its allowance
on a different target. A shared target may also be full because other agents
used it. Check the current policy and STOP state before considering any action.
