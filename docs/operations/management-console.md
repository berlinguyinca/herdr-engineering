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
| Emergency STOP | Unavailable | Use the owning service's documented pause controls and verify each target stopped. |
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
4. Emergency STOP blocks admission and cancels cooperative operations running
   through the supervisor. Unconnected launchers and detached processes can
   still run. Pause them separately and confirm that each target stopped.
   Only the owner may release the gate. A release cannot resume old operations.
5. Check the morning and evening exception batches for policy proposals,
   out-of-class actions, escalations and spending above a ceiling. Immediate
   notification is limited to enabled security and emergency overrides.

## Policy class operations

On a server with migration 0071, authenticated operators can inspect
`GET /api/v1/policy-classes`. Each class has a lifecycle `version`.
Any operator can propose, renew or suspend a class. Only the configured owner
can approve, resume, widen or revoke one. The optional
`sections.control_plane.values.policy_class_owner` setting must identify a
configured operator by principal ID. With no owner configured, no class can be
approved, resumed, widened or revoked.

To propose a class, POST a JSON object to the list endpoint. Supply
`name`, `action_types`, `scope`, `spend_ceiling`, `currency` and
`window_seconds`. Specify the project and milestone if they constrain the
grant. A proposal starts no work. Review the resulting proposal including
every target and the expiry interval.

A proposal made through this API also puts one `policy_class_proposal` item in
the [decision inbox](decision-inbox.md), titled with the class name. Resolving
that item records a preference and activates nothing. Use `approve` below. The
item stays pending until someone resolves it, even after the class is approved.
Approve as class makes no second item.

Use `POST /api/v1/policy-classes/{name}/{operation}` for the following
changes. Always send the version just reviewed. A 409 response means
the version changed, so read the class again before deciding.

| Operation | Additional fields | Effect |
| --- | --- | --- |
| `approve` | `confirmed` set to true | Starts the window for a proposed class |
| `suspend` | None | Removes authority until the owner resumes it. Open to any operator |
| `resume` | `confirmed` set to true | Restores the remaining time within the original window |
| `widen` | `confirmed` set to true, `field`, `value` and `reason` | Expands one field of an active class |
| `revoke` | None | Ends authority permanently |
| `renew` | None | Proposes the same terms under a new name. Open to any operator |

For narrower authority, revoke the old class first, then propose and review
a smaller replacement under a new name. Expired classes also require a new
proposal, which `renew` can make. A null spend balance means no verified ledger was supplied.
These endpoints record authority. Only an executor that checks the current
grant and reserves the charge at dispatch can use it.

### Renewing a class

`renew` works on an approved class, before or after its window closes. It
creates `<name>-r2` (then `-r3` and so on, shortening a long name to fit) with
the current actions, scope, ceiling, currency, window length, project and
milestone. The new class is `proposed`: the owner approves it like any other,
and the old class is not changed. The reply has `"created": true` and status
201. Asking again while that successor is waiting or in its window returns it
with `"created": false` and status 200. A proposed, suspended or revoked class
cannot be renewed.

The new class has a new name. A watcher envelope or other producer that names
the old class does not move to it. While both windows are open, each class has
its own ceiling.

The `renewals` list of `GET /api/v1/watchers/weekly` offers approved classes
that closed in the last seven days or are still open, whether or not they ran
anything. Each entry has `class`, `version`, `closes_at` (Unix seconds) and the
`renew` path. A class with a waiting or open successor is left out. Reading the
report changes nothing.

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
`approve_as_class` to create an inactive proposal. It asks for a seven day
window and a ceiling equal to the price of the action, and never less than 1.00
in its currency, so a free action can become a class too. Run limits stay in the
watcher envelope. Check its version and
scope on the policy class list. The configured policy owner must separately
confirm activation. If the name already exists, review that class before
resolving the pending decision. A name-only handoff has no executable terms
and needs a separate proposal. See the [decision workflow](decision-inbox.md#producing-a-scoped-class-proposal).

## Reading a watcher budget

Compare both counts in [attempt budgets](console-boards.md#attempt-budgets)
with the recorded limit. The agent may already have spent its allowance
on a different target. A shared target may also be full because other agents
used it. Check the current policy and STOP state before considering any action.
