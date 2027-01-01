# Operator decisions

Migration 0069 adds private decision, resolution and voice confirmation tables.
This API needs an authenticated operator key and a PostgreSQL-backed control
plane. It works with direct journal access or a projection history pool. The server selects the development
fleet. An open listener grants no access. Never copy an operator key into a
mobile client. A trusted gateway must enforce the user's scope.

## Producers

Trusted server code calls `server.decisions.submit(draft, source_ref=ref)`
with a stable reference for each request. Preserve the same payload on retry,
even after resolution. Use the existing `DecisionDraft` taxonomy. A chat ping
or spending within the permitted ceiling is recorded only for audit.
Unknown kinds fail validation. Keep credentials, prompts and private host details
out of titles, consequences and context. The context is retained for audit but
omitted from list and speech responses.

## Clients

- `GET /api/v1/decisions` lists pending items, urgent first and then oldest first.
  It includes at most 100 items. Check `count` and `truncated`. Reload after
  resolution to see the next pending items. `GET /api/v1/decisions/count`
  returns just the pending count.
- `GET /api/v1/decisions/digest` shows the scheduled batch during its delivery
  minute. Otherwise only eligible urgent escalations appear.
  `GET /api/v1/decisions/voice` answers an explicit request for pending items.
  Read the short title, one-line consequence and available options.
- For an explicit tap send `{"resolution":"deny","via":"tap"}` to
  `POST /api/v1/decisions/{decision_id}/resolve`. Use the offered options.
  A successful response records a decision. It runs no command. An
  `approve_as_class` resolution records a policy-class handoff for later review.
- For speech first send the selected resolution alone to
  `POST /api/v1/decisions/{decision_id}/show`. Display the returned decision
  and consequence. Wait for a separate confirmation, then send the same
  resolution with `"via":"voice"` and the returned `confirmation` value to
  the resolution endpoint. The proof is bound to the operator, item and
  option for five minutes. On HTTP 409 refresh and show the choice again.
  Clients are responsible for distinguishing taps from spoken input.

An operator subscribed to `GET /api/v1/events/stream` receives
`DecisionInboxChanged` as a refresh hint. It carries no item content.
Read the list on connection and after reconnects. Hints are local to the
serving process. The default schedule is 08:00 and 18:00 UTC with urgency
overrides disabled. Use the following optional settings for local delivery.

```yaml
version: 1
hosts: {}
sections:
  control_plane:
    roles: [control-plane]
    values:
      decision_schedule:
        tz: America/Los_Angeles
        times: ["08:00", "18:00"]
        urgency_override_enabled: false
```

## Producing a scoped class proposal

A trusted server producer can call `decision_routes.submit_action` with the
server, an out-of-class draft, a priced `ActionRequest` and a stable
`source_ref`. Supply matching project and milestone IDs. Leave the draft's
`proposed_class` unset. The service derives the name, one action, one literal
target and the spending ceiling from the request. The ceiling is the price of
the action and at least 1.00 in its currency. The window is seven days and
starts only when the policy owner approves the class. The actor and timestamp
remain in private context. A retry must carry the same request.

The list and voice confirmation expose the exact `class_proposal` terms.
Resolving with `approve_as_class` stores the inactive proposal and resolution
atomically. A class name collision returns HTTP 409 and leaves the decision
pending. The derived name holds only the action and the target, so the same
action and target in another project or milestone collides too; review the
existing class or resolve the decision another way. A full policy catalog also
returns HTTP 409 and leaves the decision pending: revoke a class that is no
longer needed, then resolve again. An ordinary approval or denial creates no proposal. Older items with
only a class name retain the handoff for manual review. Nothing in this flow
executes a command.
