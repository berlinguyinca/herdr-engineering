# Native project tools

This extension builds on the session-aware terminal gateway branch. Nothing changes on a deployed gateway until an operator installs the gateway and opts in. Existing login, device, host and origin checks remain in effect. All routes below require a control device, including read-only reports. Reports, launch profiles and checkout inspection are disabled over SSH. Native pane moves use the same quoted SSH transport as the existing workspace commands. Setup QR codes still contain only addresses.

## Routines and usage

Set `terminal_gateway.native_report` to an absolute private file owned by the gateway user, mode 0600. The file is bounded to 1 MB. Publish with an atomic rename. The owner field must match the caller's tailnet login. Use a different gateway for a different owner. Use only synthetic or appropriately redacted account aliases. Do not put tokens, session records or credentials here.

```json
{
  "owner": "operator@example.invalid",
  "projects": {"r1": "Garden"},
  "routines": [
    {"routine_id":"r1","name":"Review inventory","enabled":true,
     "trigger_type":"daily","trigger_spec":{"days":["mon"],"time":"09:15"},
     "timezone":"UTC","next_at":"2027-01-04T09:15:00+00:00"}
  ],
  "accounts": [
    {"provider":"demo","account":"Work","days":[
      {"date":"2026-12-20","input":63,"output":12,"estimated_usd":0.01}
    ],"session_remaining_percent":55}
  ]
}
```

Use the authenticated operator's own `assistant-routines` JSON response as the routines array, and map only approved routine IDs to native project names. The existing routine model has no project field. The gateway never infers a project from an agent, workspace, placement policy or mission. It forwards display names, cadence, time zone, enabled state and next run. It excludes results and raw trigger payloads. The client may also import the projected `GET /v1/schedules` JSON. No prompts are created or executed by this view.

The optional accounts array accepts already scoped daily summaries. Rollups must be filtered and priced upstream. The gateway does not have inspector administrator access and does not infer account ownership or pricing from raw events. The owner supplies updates. Missing prices remain unknown. `GET /v1/usage` returns the projected accounts. A missing or invalid section disables its feature. Removing the file revokes read access on the next request.

## Checkout reading

Set `review_roots` to a list of canonical absolute paths of trusted Git checkouts. `GET /v1/panes/{pane}/review` verifies the session and the checkout from the live pane, checks that the Git top-level is a configured root, and rechecks the source before returning. Review contains branch, session key, revision and up to 1 MB of unified tracked changes relative to HEAD. Untracked files and submodule contents are omitted. Repository configuration and filters must be trusted. No restore, commit or publication endpoint is enabled here.

## Per-launch choices

- `launch_profiles` is an optional mapping from installed agent kind to an operator-approved argument vector for each supported choice (`approval` or `full`). Validate the provider's behavior for the installed version before advertising a choice. No profile names or command arguments are accepted from the device beyond the enum selectors. Do not include credentials in arguments. Existing default launches are unchanged.
- `worktree_roots` lists canonical checkout directories. Only panes currently in those directories advertise `worktree_v1:<pane>`. The client must explicitly choose New workspace and Create a new worktree. Only the gateway chooses branch and location, using a random feature branch and a new sibling directory. Repository trust is never granted automatically. There is no removal route.
- `POST /v1/launch` checks the installed kind, source workspace, tab, pane, terminal, session, working directory, action, profile and checkout. A stale or invalid source fails closed. The existing audit records the operation and outcome without argument text. If completion is uncertain, inspect the workspace before trying again. Closing a terminal does not remove a checkout.
- Reviewed handover prepares a local draft in another session. The app requires a separate Send. No provider switch, unattended delegation, correlated result, or credential transfer is implied.

Test with `python -m pytest tests/test_native_reports.py`. The sibling app repository includes a real four-host smoke and reconnect test under scripts/mac.

## Arrange live project panes

The native apps can gather a project across hosts locally, without permission to change a remote layout. For a gateway serving a local or SSH-hosted native CLI, control devices also receive `project_layout_v1`. This requires the native CLI with support for `pane move --new-workspace`, `--new-tab` and `--tab`. The local gateway and app must both be updated. The operation does not change SSH, identity, QR setup, authorization or session permissions.

`POST /v1/project-layout` accepts a reviewed project name, `confirmed: true` and an ordered array of 1–128 panes. Each entry supplies the current workspace, tab, pane, terminal, optional agent and session key, and purpose label. A shell without an agent session is identified by its terminal and location. An agent without a verified session is excluded. The only action is a native move on the gateway’s own computer. No keystrokes, commands, credentials, source checkout paths or destination shell arguments are accepted.

The handler serializes changes with other layout operations, validates all source identities before the first move, and checks the live snapshot between moves. The first pane creates a new workspace. Each new purpose creates a tab. Repeated purposes split the existing tab. The old pane ID can change while the terminal and agent session remain. Empty source tabs and workspaces can disappear. Other viewers see the new layout.

These moves are sequential. A failed or ambiguous command stops the operation. A returned count represents verified moves only. The app must refresh before proposing another layout. Do not retry automatically or assume partial work was undone. No cross-computer transaction is implied.
