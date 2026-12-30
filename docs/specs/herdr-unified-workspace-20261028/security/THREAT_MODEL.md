# Security and external-action boundaries

Threats: malicious room text and attachments, tool-result injection, forged agent membership, session escape, cross-project artifact exposure, stale approvals, replayed outgoing email, XSS/unsafe HTML/SVG/PDF previews, malicious remote URLs/SSRF, agent privilege laundering through delegation and broad inferred room intents. Mitigation requirements: explicit authorized task creation; untrusted data marking throughout; narrow expiring capability tokens; action-specific approvals; separate session attach ACL; egress allowlist / URL validation; sanitization/sandbox previews; tamper-evident audit; email send idempotency and retry reconciliation; revocation effective on read, subscribe and write; guest/public artifact opt-in with expiry. Never publish secrets in prompts, graph metadata, URL parameters or artifact previews. Security tests mandatory before P07 and P09 sign-off.

---

# Implementation threat model: what is merged on main (2026-10-30)

Scope and method. This section covers only code that is on `origin/main` today. It was written by reading the code
(paths cited per claim); **no test, scan, load run or exploit attempt was executed for it, so nothing here is "verified"**.
Statements about topology come from `deploy/control-plane/compose.collab.yaml` and `deploy/control-plane/collab-edge/nginx.conf`,
also read, not run. Severity is a judgement of likelihood times impact for this deployment (a small lab, a tailnet operator
plane, one public collaboration edge), not a CVSS score. The spec threats above that need unbuilt features (P07 external
actions, Pi launch admission, tool-result injection into agents, email idempotency) are out of scope here and stay open.

Paths below are relative to `herdr_engineering/control_plane/` unless they start with `deploy/`.

## 1. Assets
| Asset | Where it lives |
|---|---|
| Artifact bytes and versions (may hold unpublished research data) | RustFS objects; registry rows (`artifact_registry*.py`, migrations 0003/0008/0031) |
| Artifact ACL grants (who may read/edit/share/admin) | `artifact_acl.py` `ArtifactAcl` (in-memory index, loaded from registry rows) |
| Work Graph entities, edges, facts, layouts | Postgres `wg_*` (migration 0034), `work_graph_store.py` |
| Room membership and role, task log | collab event log (`collab.py`, replayed on start) |
| Share link tokens (bearer secrets) | only the sha256 is stored (`artifact_shares.py` `new_token`); the token exists once, in the approve response |
| Frozen share bundles | `<shares_root>/<share_id>/files/` and `by-token/<sha256>/state.json` on the share volume |
| Share session signing secret, Cognito pool/client config | `share_session.py` (HMAC), fleet config slice rendered by `deploy.sh` |
| Operator API keys, fleet config, deploy receipts | `deploy/control-plane/deploy.sh`, `deploy-state.py`, central fleet config |
| Audit trail | collab log; share `events` (`artifact_shares.py`); `deploy/control-plane/collab-audit-verify.py` |

## 2. Trust boundaries
1. Internet -> `collab-edge` nginx (TLS, rate limits, route allow-list) -> `collab-public` container started `--collab-only`,
   with no Postgres or object-store credentials (`deploy/control-plane/compose.collab.yaml`, `collab-edge/nginx.conf`).
2. Internet -> the share host's own server on the same edge (`/s/` only; the MCP host serves no `/s/`) -> `share-public`
   (`share_public.py`), a database-free process that reads a read-only volume (`deploy/control-plane/collab-edge/share-http.conf`).
3. Tailnet operator -> `control-plane-web` (keyed `/api/v1/*`, roles viewer/operator) and the operator listener (`:8082`),
   which refuses the share network's subnet (`nginx.conf`, `deny 172.31.251.0/28`).
4. Signed-in person (Cognito) vs agent (enrolled credential) vs guest (expiring membership) inside collab (`collab.py`
   `Principal`, `_effective`, `_member`).
5. Share-bundle author (artifact owner) vs share viewer: the bundle is untrusted active content from the viewer's side.
6. Operator vs deploy host: `deploy.sh` runs with the operator's rights and changes containers, units and slices.

## 3. Attack surfaces, existing mitigations, residual risk

### 3.1 Work graph routes (`unified_workspace.enabled`)
Surface: keyed `GET/POST /api/v1/graph/work/*` (`api.py` `_work_graph`) and the member door `graph/work/*` in collab
(`collab.py` `work_graph_request`, GET at ~4122, POST at ~5615).

Mitigations (read in code):
- Flag off means `work_graph is None` and every route is the same 404 (`work_graph_service.py` `handle`; `api.py` ~448).
- Visibility is enforced twice: SQL (`work_graph_store.py` `vis_sql`) and Python (`work_graph_core.py` `visible`);
  unauthenticated is `FALSE`; a miss, a hidden row and a forbidden row are all the same 404.
- Artifact nodes defer to the registry's own gate (`artifact_ok`, `api.py` ~452-462); without an ACL they deny.
- `org` rows are visible to fleet keys, never to signed-in members; room rows need an operator or a collab access snapshot
  that covers the room (`vis_sql`). Retired kinds and unsupported scopes are inaccessible even to former grantees.
- Guests, agents and people with no non-guest membership get 404 (`collab.py` `work_graph_request`, `graph_access is None`).
- Mutations need `application/json` and a same-origin `Origin` (`api.py` ~2345-2353); `reconcile` and `status` are operator-only
  (`work_graph_service.py`); layouts need `If-Match` (428/412), are size-capped, flat, and filtered to visible node ids
  (`work_graph_store.py` `put_layout`).
- Pagination cursors are tagged with the principal and rooms (`work_graph_store.py` `_tag`), so a cursor is not portable.

Residual risks:
- **R-WG1 (Medium, topology).** In the documented public topology the process that has a collab service is not the one with
  Postgres. `compose.collab.yaml` starts `control-plane-web` with `--collab-operator-url` and no collab flags, and
  `collab-public` with `--collab-only`; `api.py` ~603-614 wires `work_graph_handle` and `_wire_room_artifact_access` only when
  `not collab_only`. Read as written, the member door and the room-artifact listing answer 404 in that topology. This fails
  closed (a feature gap, not a leak), but the member door has had no production exposure and must be re-reviewed before anyone
  runs collab and the control plane in one process.
- **R-WG2 (Low).** Any signed-in member who can see a root can write the shared layout of that root (`put_layout` with
  `shared=true` checks only `kind in (operator, member)`, not room role). A low-role member can reshape a team's default map.
- **R-WG3 (Low).** Display names and attrs of entities will be rendered by future UIs and are untrusted text. No renderer exists
  yet (P06 is logic only), so escaping is a requirement on that work, not a present hole.
- **R-WG4 (Low).** The projection trusts the event sources it reads (`work_graph_sync.py` `PgSources`); poisoned events are
  quarantined (`work_graph_store.py` `_poison`), but a forged fabric event under a valid ingest key can create graph facts within
  that key's scope.

### 3.2 Artifact registry and ACL
Mitigations: one SQL predicate for lists, counts, search and lookups (no count/pagination leak; missing equals forbidden, per
`evidence/P03-RESULT.md`); immutable versions (trigger `artifact_versions_freeze`, migration 0031); lifecycle routes need `admin`
(`artifact_registry_api.py`); resumable uploads cap part size and demand one unambiguous `Content-Length`; mutations are
same-origin only (`api.py` ~2354-2359); report evidence is delivered with a no-script CSP (`artifact_report_api.py` `_text`).

Residual risks:
- **R-ART1 (Medium).** Legacy permissiveness: with `artifact_acl is None` every artifact is allowed (`api.py`
  `_artifact_allowed`), and a pre-ACL upload with no `created_by` and no grants is readable by every viewer key
  (`_artifact_acl_allows`). Production must run with an ACL; legacy rows should be audited and given an owner.
- **R-ART2 (Medium).** The grant model is in memory and rebuilt from rows (`ArtifactAcl.load`); a missed `on_change`
  write-through would make a revoke or a room grant disappear or reappear only at restart. Not tested for this document.
- **R-ART3 (Low; unlink added 2026-10-30, partly open).** `link_context` still needs only `edit`. The missing unlink now
  exists (`herdr-eng artifacts unlink ARTIFACT --room ROOM`, `POST /api/v1/artifacts/<id>/links/remove`, needs `edit`, removes
  that room's read grants at once), and a link to a room that does not exist is refused with the generic 404. Still open: an
  API key has no room membership, so an editor can link to any room that exists (existence is all that can be checked).

### 3.3 Room-derived read access (`unified_workspace.room_artifact_access`)
Mechanism (`artifact_room_access.py`, wired in `api.py` `_wire_room_artifact_access`): ordinary `read` grants for
`collab:user:<id>`, `granted_by: room:<id>`, expiring with the member; re-synced on membership change, on link, and at start.

Mitigations: read only, never edit/share/review/admin; agents are not readers (`collab.py` `room_readers`); the listing route is
members-only and agents and non-members get 404 (`collab.py` `room_artifacts`); guest expiry is enforced at read time by
`ArtifactAcl.can` regardless of sync timing; needs BOTH flags, YAML only.

Residual risks:
- **R-RA1 (Medium).** Revocation of a removed (non-guest) member is asynchronous. Removal triggers `notify`, a worker wakes and
  `drain` revokes; a failing sync re-queues the room only for the next wake (the loop waits up to 30 s) or restart. Between
  removal and the sync the person keeps read. Guest expiry is not affected (checked at read).
- **R-RA2 (Resolved 2026-10-30 for direct grants; one narrower limit remains).** `_apply` no longer overwrites a live grant
  held by another source: a direct grant (any `granted_by` not starting with `room:`) is left as it is and is not revoked
  when the room lets go; between two rooms the first holder keeps the row unless the second room's grant lasts longer.
  `herdr-eng control-plane revoke-room-grants [--apply]` removes every `room:*` row after the flag is turned off
  (`docs/artifacts/room-access-maintenance.md`). Remaining limit: one grant row holds one source, so a direct grant that later
  expires or is revoked is not replaced by the room's until that room's next sync. No migration was needed.
- **R-RA3 (Low; mitigated).** Because linking needs only `edit` (R-ART3), an editor can expose an artifact to an existing
  room they are not in. The exposure can now be undone with `artifacts unlink`; it is not prevented.
- **R-RA4 (Medium, topology).** Same as R-WG1: `collab` and the artifact store are in different processes in the compose
  overlay, so this feature cannot run there as written. Enabling it needs a topology decision first.

### 3.4 Share links, lab vs public (`control_plane.share.enabled`, `/s/<token>`)
Mechanism: owner API with `share` permission (`artifact_share_api.py`): create (dry run) -> approve with `{"confirm": true}`
(copies hash-verified outputs into a frozen bundle, writes `state.json` last, returns the URL once) -> revoke (deletes state
first). Serving: `share_public.py`.

Mitigations (read in code):
- 256-bit token (`secrets.token_urlsafe(32)`), only its sha256 stored; the approve response is the single disclosure.
- Public shares must expire in 1-90 days and cannot carry an allow-list (`artifact_shares.py` `create`, `PUBLIC_MAX_DAYS`);
  lab shares require at least one email or group. The API's 3650-day ceiling is narrowed by that store rule for public.
- Every failure (bad token, revoked, expired, traversal, symlink, size mismatch, odd method) returns one identical 404; state is
  re-read on every request so revoke and expiry take effect on the next request; files are opened by index with `O_NOFOLLOW`
  (`share_public.py` module docstring).
- Lab access needs verified Cognito access and id tokens naming the same user with a verified email on the allow-list or a
  listed group (`share_lab.py`); sessions are stateless HMAC, capped by share expiry and token `exp`, and die with the share
  (`share_session.py`); per-share and global rate limits on session attempts (`share_public.py`).
- Bundle files carry `nosniff`, `Referrer-Policy: no-referrer`, private/no-store caching and a sandbox CSP
  (`sandbox allow-scripts allow-downloads`, fetch directives limited to `'self'`, `form-action 'none'`); the lab viewer page has a
  strict CSP with no inline script (`share_public.py` `_CSP_TEMPLATE`, `VIEWER_CSP`). Tokens live only in `sessionStorage`
  (`share_static/share.js`) and are not logged; nginx has `access_log off` on `/s/` and enforces method, body and rate limits
  (`share-http.conf`).
- Per-share bytes, file counts and total live bytes are capped (`DEFAULTS` in `artifact_share_api.py`).
- `share-public` has no database and no registry access; the operator listener refuses the share network.

Residual risks:
- **R-SH1 (Medium).** Bundle authors are untrusted to the viewer. The sandbox CSP allows `script-src 'unsafe-inline'`; the sandbox
  gives an opaque origin (so no access to the viewer page's `sessionStorage`), but a malicious bundle can still render a phishing
  page or navigate itself elsewhere (CSP has no navigation control). Exposure is limited by who holds `share`, not by the server.
- **R-SH2 (Medium).** The only gate for a public share is the `share` permission plus `{"confirm": true}` from the same principal;
  no second approver, no owner notification. A holder of `share` can publish to the internet for up to 90 days.
- **R-SH3 (Medium).** The token is a bearer secret in the URL and can leak by copy/paste, chat previews or browser history (the
  edge does not log paths). A public link is unauthenticated by design; lab links additionally need Cognito, which bounds the loss.
- **R-SH4 (Low-Medium).** Lab shares may have no expiry (`expires_at` is optional for `lab`). "Share with room" snapshots emails
  (`artifact_share_api.py` `_room_emails`, includes unexpired guests) and never updates: a person who leaves the room keeps the
  link until it is revoked. Documented behaviour, but access that outlives membership.
- **R-SH5 (Low).** `_room_emails` does not require the creator to be in the room, and its error for a missing room differs from
  success for an existing one, so a `share` holder can probe room-id existence.
- **R-SH6 (Low).** `Access-Control-Allow-Origin: *` on bundle responses (`share_public.py` `CORS_HEADERS`); any page that knows a
  token can read the bytes cross-origin, which the token already allows.
- **R-SH7 (Low).** `_APPROVE_LOCK` is per process; two processes approving at once could both read the same `live_total_bytes` and
  slightly exceed the total cap. One process approves in the documented topology.

### 3.5 Crash-takeover task leases (`control_plane.collab.task_lease_seconds`)
Mechanism (`collab.py` `_requeue_stale`, `update_task`; `cli.py` `_task_lease`): an accepted task older than the lease goes back
to `pending`, `attempt` rises, an update carrying a stale `attempt` is a 409. Evaluated only when the target agent polls its
inbox. Replay uses event timestamps, so a restart does not extend a lease (`collab.py` ~880-886). YAML only, 60..604800 s,
absent = off.

Residual risks:
- **R-TL1 (Resolved 2026-10-30).** `update_task` now returns 409 `stale attempt` for a run that omits `attempt` once the task
  has been requeued (`attempt` > 1), the same as a wrong `attempt`. A task never requeued (lease off, or not yet expired) still
  accepts updates without `attempt`. The MCP `task_update` tool takes `attempt` and `worker.sh` sends the attempt `tasks_inbox`
  gave it; a custom runner that ignores `attempt` is refused after a requeue (it must echo `attempt` from `tasks_inbox`).
- **R-TL2 (Medium).** The lease is a hard deadline from accept with no heartbeat (`evidence/P05-RESULT.md` says so): a long
  legitimate task is requeued and run twice once the lease is shorter than the task.
- **R-TL3 (Low).** Requeue happens only on inbox poll; a task whose agent never polls again stays `accepted`.
- **R-TL4 (Info).** `team_task_leases_pg.py` (migration 0040) is a separate durable store that nothing calls yet; it is not
  active protection.

### 3.6 Collab public listener
Mitigations: `collab-public` runs `--collab-only --collab-require-https`, has no DB or object-store credentials, no docker socket,
a read-only root and its own network (`compose.collab.yaml`); the edge allow-lists routes, returns 444 for any source that is
not the SNI edge, rate limits per real client address, and caps bodies at 64 KiB (`nginx.conf`); the app refuses ambiguous
framing, cross-origin and non-JSON POSTs, and returns a plain 404 for everything not on its allow-list (`api.py` `_public`,
`_collab`).

Residual risks:
- **R-CL1 (Low-Medium).** Rate limiting trusts the PROXY-protocol address from one hard-coded edge IP (`set_real_ip_from
  192.168.137.250`). If the edge moves, that address must change or clients share a bucket (availability, not confidentiality).
- **R-CL2 (Low).** Join scripts are served with the site address templated in; the base is matched against a strict regex before
  use (`api.py` `_script`). Piping a script to bash is a user-trust decision.

### 3.7 Control-plane deploy
Mitigations (from `deploy/control-plane/deploy.sh` structure and header): builds from a git ref, health gate on the new commit
and on every recreated service, backup of host files before change, automatic rollback to the previous pinned image when a
receipt exists, a deploy lock, and a stated "no automatic rollback" path with a manual recipe when no receipt exists. Migrations
apply idempotently in filename order at start (`db.py` `apply`); recent migrations carry a `-- DOWN:` that is run by hand.

Residual risks:
- **R-DP1 (Medium).** Migrations are forward-only in practice: an image rollback does not run `DOWN`, and an older image against
  a newer schema was not tested here. Keeping new tables additive is the mitigation.
- **R-DP2 (Low-Medium).** The deploy context holds the fleet config (secrets). The slice rendered for the public container is a
  reduced mapping (`compose.collab.yaml`), which is the right design; its safety depends on `render-collab` never being given
  extra keys.
- **R-DP3 (Info).** Flags are read at start, so each change is a restart, not a hot toggle.

### 3.8 Team rooms, guest levels, Suggest queue (`control_plane.collab.team_rooms.enabled`, slice 1)
Mechanism (`collab_team_rooms.py`, wired in `collab.py`): the owner attaches a team to a room as separate `team_attached` /
`team_detached` events; the team's agents become ordinary room grants marked with the team id (fixed role actions, no expiry);
a per-room guest level (`read_only` | `suggest` | `direct`, default `suggest`); a guest files a request that waits as `pending`;
only the owner approves, which creates a NEW task (`origin: suggestion`) whose command is the owner's and whose request rides as
quoted data tainted `external-source:guest`. Hot YAML flag, off by default, fails closed on an unreadable config. Tested with a
real Postgres, real collab service and real HTTP (`tests/control_plane/test_team_rooms.py`); not deployed, not run live.

Residual risks:
- **R-TR1 (Medium).** `direct` is stored and validated but behaves as `suggest` unless `team_rooms.direct_enabled` is also on (it is
  off by default; see "Direct guest level" below). It fails closed; the risk is a reader assuming the stored level is what runs:
  read `behaves_as` in the guest-level view.
- **R-TR2 (Medium).** The quoted request still reaches a language model in the target agent's `tasks_inbox`. Taint labels and the
  fixed "untrusted data" note reduce, but do not remove, prompt injection by an approved guest request; approval authorises work,
  it does not sanitise text. The owner can trim it (`edited_text`) before approving.
- **R-TR3 (Low-Medium).** Before this flag, a guest could read the task list and task events (design contradiction 8 said
  otherwise and was wrong). They are hidden only while `team_rooms` is on; with it off the earlier visibility returns.
- **R-TR4 (Low-Medium).** In collab-only mode (no Work Graph) a team id is checked for shape only (`verified: false`); the owner
  can attach a well-formed id of a team that does not exist. The attached agents are still the owner's own.
- **R-TR5 (Low).** Team grants have no expiry; they end only with `detach`. An older image ignores `team_detached` and keeps the
  grants, so detach before rolling the image back.
- **R-TR6 (Low).** Per-guest and per-room caps and rate limits are counted from the log in one process; a restart replays them,
  but multiple collab processes would each count alone.
- **R-TR7 (Info).** No web UI, no fleet-wide operator inbox: pending requests show only through the API, CLI and the room attention
  category `suggestion_decide`.

#### Slice 2: roles, people as role holders, leases (`control_plane.collab.team_roles.enabled`, also needs `team_rooms`)
Mechanism (`collab_team_roles.py`): owner-only `team_role_assigned` / `team_role_cleared` bind people to roles per (room, team);
`create_task` routes by role (fewest open tasks, then principal key; the holder is written into the event; no eligible holder is 409
and writes nothing); a task for a person has no agent target and is read only by the assignee, the owner and its creator; a
server-side sweep applies reminders and the reassign / escalate / wait policy from state replayed out of the log; review independence
is checked over `agent:` / `user:` keys. Hot YAML flag, off by default, fails closed. Tested with a real Postgres, real collab
service and real HTTP (`test_team_roles.py`, `test_team_roles_cli.py`), with mutation checks; not deployed, not run live.

Residual risks:
- **R-TR8 (Medium).** The assignee, possibly an external person, reads the command text of their task. Its words come from the owner
  or a contributor, never from a guest request (approval still targets agents only), but a contributor can put sensitive text in a
  task for an external person. Same trust as telling that person in chat; the owner sees every task.
- **R-TR9 (Low-Medium).** The sweep runs in the one process that holds the collab log. While that process is down nothing is
  reminded or escalated; the first sweep after a restart escalates what expired (it does not send reminders for a lapsed lease).
  Latency is up to `sweep_interval_seconds`. There is no second process to fail over to.
- **R-TR10 (Low-Medium).** Reviewer independence compares principal keys. A person and the agents they own are different principals
  (the same as two agents of one owner already were), so one operator can review their own agents' work as a person. Close it with
  `reviewer_groups` if you want it closed; a sole developer has no one else.
- **R-TR11 (Low).** The Work Graph shows that a task for a person exists in the room (a `task` node with no words, no assignee, no
  `assigned_to` edge); room readers of the graph learn the count and status, not the content.
- **R-TR12 (Low).** `reviewer` and `issue_writer` agents cannot be routed tasks (no `execute`); the request fails closed instead of
  widening them. A person can hold those roles.
- **R-TR13 (Low).** A declined person task is terminal and not re-routed; an escalated one waits for the owner. Nothing is dropped
  silently, but nothing re-issues it either.
- **R-TR14 (Medium).** An image without this code cannot be rolled back to while the log holds a task for a person newer than about
  8 days (any status): the old code replays it with no agent target, shows its text to every reader of the task list, and
  `room_state` / `room_flow` raise `TypeError` for owners and contributors of the room (reproduced by replaying such a log into
  `origin/main`). Roll back the flag, not the image. With the flag off, tasks for people already in the log stay, are not chased (no
  reminder or escalation) and stay hidden from everyone except assignee, owner and creator.
- **R-TR15 (Info).** No web UI; an external person reads `my-tasks` (API / CLI). `task_assigned` / `task_overdue` reach only members the
  attention inbox serves, and only with `insights.enabled`.

#### Slice 3: coordinators with limits (`control_plane.collab.coordinators.enabled`, `.external.enabled`; also needs `team_rooms` and `team_roles`)
Mechanism (`collab_coordinators.py`): owner-only `team_coordinator_set` / `team_coordinator_cleared` / `team_external_coordination_set`
events; an agent coordinator gets a team-marked grant that cannot be hand-edited; every coordinator-made task goes through
`_tr2_create` with a per-hour and open cap counted from the replayed log, role-only targeting inside the team, a required
operator-made accepted root, and a chain-based loop check; revocation is derived from state (`task_requeued` raises `attempt`, so
the stale run gets 409); independent review also excludes the coordinator chain. Hot YAML flags, off by default, fail closed. Tested
with real HTTP, a real collab service, real Postgres for the projection, a real assistant service for the approvals refusal and the
Cognito authenticator for group removal (`test_team_coordinators.py`, `test_team_coordinators_cli.py`); mutation-checked; not deployed.

How the design's rows are met:
- **T-TC2** (privilege escalation through the coordinator): 10 owner-only routes answer 403 plus an audit event to a coordinator,
  agent or external, tested for each; the grant has no `grant_agent`, `invite` or `approve`; its roles and team are fixed by the designation.
- **T-TC3** (unbounded task source): the hourly cap, the open cap, the depth cap and the per-request cap, plus `TASK_RATE` and
  `MAX_OPEN_TASKS_PER_AGENT` as before; the assistant-loop rule including the third-agent case.
- **T-TC10, T-TC14, T-TC15, T-TC16** (external coordinator): off by default per team and per service; their own identity; role list and
  limits set by the owner; assistants and brief references unreachable; status-only tracking; no Suggest decisions; cannot be the
  independent reviewer of what they assigned.
- **T-TC12** (revocation lag): instant on the owner's action, the member removal, the detach and the agent revoke; the identity
  provider's group removal is caught by the sweep within the recheck window.

Residual risks:
- **R-TC1 (Medium).** An external coordinator can still put arbitrary words in the command text of tasks for the team's agents
  (within the roles and caps the owner set). That text reaches a model. It is not marked as untrusted data, because it is the
  coordinator's job to instruct. The mitigations are the opt-in, the roles list, the low cap, the audit trail and instant revocation;
  not text sanitising. Treat opting a person in as trusting them with the team's agents at that cap.
- **R-TC2 (Low-Medium).** Caps are counted from the log in one process (like R-TR6). A restart replays them; a second collab
  process would count alone.
- **R-TC3 (Low-Medium).** Revocation by the identity provider is as fast as the 60 second group recheck plus `sweep_interval_seconds`;
  until then the person's token still works. Removing them from the room or turning off the opt-in is immediate.
- **R-TC4 (Low).** The loop guard is conservative: it refuses an agent-created task aimed at an assistant once an assistant is in
  the chain, even when no loop would form. It never allows a loop; it may refuse legitimate fan-out through an assistant.
- **R-TC5 (Medium).** Image rollback: an older image ignores the coordinator events and `task_requeued` (no `attempt` fence, requeued
  work shows its old requester) and the slice 2 caveat for person tasks still holds (R-TR14). Fail-closed on serving (the old code serves
  none of a coordinator's tasks), but roll back the flags, not the image.
- **R-TC6 (Low).** Suggest requests cannot target a coordinator yet (approval names an agent that may execute; a coordinator's grant
  is checked at the Direct level, which refuses coordinator and assistant agents as targets: R-DG3), and the brief-reference refusal in
  the design is untestable until slice 4 builds the route (the assistant API already rejects collaboration credentials).
- **R-TC7 (Info).** No web UI; the API and `herdr-eng rooms coordinator|coordination` only. The Work Graph shows the coordinator as a
  `team_role` fact for display; it never grants.

#### Direct guest level (`control_plane.collab.team_rooms.direct_enabled`, also needs `team_rooms`; T-TC5, T-TC12, T-TC15)
Mechanism (`collab_direct.py`, wired in `collab.py`, `collab_coordinators.py` and `collab_team_roles.py`): at level `direct` a guest
hands work to an agent through the ordinary `POST /rooms/{room}/tasks`, judged against the owner's `direct_limits` (an agent or role
allow-list, `per_hour`, `max_open`, `max_text`, and the off-by-default `may_request_review` / `may_cancel_own`). The right is computed
from the room level and flag on each request; `ROLE_ACTIONS["guest"]` stays `{"read"}`. The task is created by the guest (events carry
their user id), has `origin: guest-direct` and the sticky taint `external-source:guest`, a fixed-sentence command, and the guest's
words as quoted, untrusted data (exactly as an approved Suggest request). Refusals are 403 plus an `audit_denied` event with a distinct
reason (an allow-list or field violation, a withdrawn right, an assistant or external target, a reviewer choice, a review request without
the flag) or 429 for the caps; nothing falls back to the Suggest queue automatically (the guest can still file a Suggest request, which
is a different, owner-decided act). `_creator_valid` makes the task valid only while the flag is on, the level is `direct`, the guest is
an unexpired guest whose own right is not withdrawn, and the target is still inside the limits, so the agent's inbox and `update_task`
refuse it at once; `sweep_direct`, a level change, a member removal and a per-guest withdrawal then CANCEL what is still open (never
requeue: a guest task has no operator decision in its chain). Lowering the level and withdrawing one guest's right are safety writes
(they use a full log; setting `direct` is pre-paid). Tested with real HTTP, a real collab service and a real Postgres
(`test_team_rooms_direct.py`, `test_team_rooms_direct_cli.py`), mutation-checked; not deployed, not run live.

How the design's rows are met:
- **T-TC5** (guest abuse of Direct): explicit allow-list, never "any"; per-hour and open caps counted from the replayed log (a restart
  cannot reset them) on top of `TASK_RATE` and `MAX_OPEN_TASKS_PER_AGENT`; no `instruct`, no person target, no parent, no lease or policy,
  no named reviewer; and **no children**: an agent cannot create a task under a guest's task (`direct_no_children`), so a guest's words do
  not fan out through a chain. The design's "max task depth" is therefore fixed at zero for a guest chain, not a number.
- **T-TC12** (revocation lag): lowering the level, narrowing the allow-list, removing the guest, withdrawing the guest's right, the guest
  expiring and the flag turning off all make the tasks unservable on the next request; the sweep (up to `sweep_interval_seconds`) writes
  the cancellations.
- **T-TC15** (collusion): a guest cannot decide Suggest requests, change the level or the limits, or reach a coordinator or an assistant;
  a guest is excluded from reviewing what they assigned by the same disqualification rule as every other principal.

Residual risks:
- **R-DG1 (Medium).** An allowed agent still reads the guest's words (quoted, tainted, with the fixed note) and can be steered by them
  within its own authority; the allow-list and caps bound who and how often, not what the words say (R-TR2 applies, with no operator
  approval in between). Allow only agents whose own grants you are content to have a guest steer. This is why the flag is off by default.
- **R-DG2 (Low-Medium).** Caps and the cancel sweep are one-process and replay-derived (like R-TR6 / R-TC2). Between an expiry or an
  identity-provider group drop and the next sweep, the task is already unservable but is not yet marked cancelled. Withdrawing a guest's
  right (`guest_direct_set` with `allowed: false`) is a safety write that is not pre-paid; it is bounded only because each guest can be
  withdrawn once until the right is restored, and restoring it is an ordinary write that a full log refuses. Leaving Direct is the
  one pre-paid safety write (`revokes_direct`); toggling among the other levels is ordinary, so it cannot fill the log.
- **R-DG3 (Low).** Assistants and coordinators are excluded by derivation from the log (designated coordinators, claimed assistant
  runtimes), not by any label the client sends. An assistant that is not yet claimed or designated is not recognised; operators must not
  list one in `direct_limits`. The Direct tests exercise the designated-coordinator branch through the real routes; the
  runtime-claimed branch is the same `_tc_assistants()` call slice 3 tests, and has no Direct-specific test (the assistant-runtime path
  needs a package and a host attestation).
- **R-DG4 (Low).** A review request goes by role only and the server picks the holder. Read/post-only reviewer agents cannot take tasks
  (R-TR12), so it routes to a person holder of the reviewer role or fails closed with 409; a person reviewer sees the fixed command text,
  not the guest's words, and must open the work task to review it.
- **R-DG5 (Medium).** Image rollback: see the flag row in section 5. An older image rejects the new `direct_enabled` key (the hot
  path turns all team rooms off; the startup path may refuse to start) and does not know `guest_direct_set`, so remove the key first.
- **R-DG6 (Info).** No web UI: `packages/collab-team-rooms.js` (PR #598, not merged) shows `direct` as "acts as Suggest for now"; that
  label must change when both land. The guest's own view is `GET /rooms/{room}/direct-tasks` and `herdr-eng rooms direct-tasks`, and it
  never includes an agent's result.

- **R-TC6 (Low, updated by slice 4).** `direct` guests cannot target a coordinator yet. Slice 4 built the brief route, so the
  brief-reference refusal is now tested (see R-TB8), and an owner's approval of a Suggest request (a guest's or a brief) CAN
  hand the root task to the team's own coordinator (tested: the coordinator accepts it and decomposes by role).
- **R-TC7 (Info).** No web UI; the API and `herdr-eng rooms coordinator|coordination` only. The Work Graph shows the coordinator as a
  `team_role` fact for display; it never grants.

#### Slice 4: the assistant hands a team a derived brief (`control_plane.personal_assistant.team_briefs.enabled`; also needs `personal_assistant.enabled` and `team_rooms`)
Mechanism (`assistant_briefs.py`, `collab_team_briefs.py`, `assistant_adapters.brief_hook`): the operator's assistant derives a brief
from NAMED fields of a Gmail message (topic from the operator's list, a capped and redacted summary, a sender class, an attachment
count, a flag from the `intel_gmail` injection scan) and makes a private record (message id, thread id, sender, subject) behind an
opaque `bref-` reference in the assistant store (`pa_store_snapshot`, `(tenant, user)` scoped, acknowledged write). The brief is filed
in process as an ordinary `suggestion_submitted` event (same queue, same digest-bound decision, same new operator-origin task with the
brief as quoted data) with the taint `external-source:email` set by the collab service itself, never by the caller. There is no
collab HTTP route and no MCP tool that files a brief or resolves a reference. `brief_key = sha256(user | provider | message id)` is
indexed globally from the replayed log, so the same email is one request across ticks, restarts and crashes. Configuration has no key
that approves, trusts or skips: an unknown key stops startup. Hot-read on the collab side, off by default, fails closed. Tested with a
real collab service and event log, a real assistant service on a real Postgres snapshot, real HTTP, recorded Gmail dicts through the
real normaliser (`test_assistant_briefs_derive.py`, `test_assistant_team_briefs.py`, `test_assistant_team_briefs_cli.py`); mutation
checked; not deployed, not run live.

How the design's rows are met:
- **T-TC1** (prompt injection via email): derived fields only; taint sticky and set server-side; admission still refuses a tainted
  task (tested against `team_tasks.admit`); approval makes a NEW operator-origin task whose command is a fixed sentence; instruction-
  like text (body OR subject OR the summary) is flagged on the card and in the brief; the operator always decides first.
- **T-TC6** (data leakage through briefs): a canary sweep for the message id, thread id, sender address, Message-ID header, an
  attachment name, a secret and a recipient address finds none of them in the collab log bytes, any response a team agent, guest or
  contributor can fetch, the assistant audit log, the Work Graph dump or `fabric_events`; the reference answers one 404 to everyone but
  its owner.
- **T-TC9** (duplicates): see above, plus a crash test in both orders (record durable but nothing filed; filed but the record not
  updated).
- **T-TC13** (cost): `briefs_per_hour` and `briefs_per_topic_per_hour`, counted from the replayed log.
- **T-TC4/T-TC5, T-TC14 to T-TC16**: a brief is filed only by the room owner's mapped user; an external coordinator reads only the
  approved text, cannot decide, cannot follow the reference.

Residual risks:
- **R-TB1 (Medium).** Prompt injection via email is reduced, not removed. The brief text reaches a model (team agents read it as quoted
  data; an opted-in external coordinator reads it too) and "this is data" is advice to that model, not a mechanism. The coordinator can
  paraphrase hostile content into a child task of its own: coordinator-made tasks are not tainted (R-TC1 says why). The operator sees
  the exact card first and can trim it; nothing leaves the system without a person (slice 5 is not built, so today nothing can).
- **R-TB2 (Medium).** The summary is a bounded excerpt of the body (default 400 characters), not a semantic summary: secrets
  matching `redact.py` patterns are masked, addresses and links become `[address]` / `[link]`, quoted reply lines are dropped, but names,
  amounts, project words and anything an attacker phrases around the patterns pass through. Lowering `summary_max_chars` is the dial;
  the operator's trim on the card is the control.
- **R-TB3 (Low-Medium).** The assistant record keeps sender address, subject, message id, thread id and Message-ID header (not the
  body) in the assistant snapshot. Anyone with read access to that Postgres row or an assistant backup has them. The same snapshot
  already holds the assistant's messages and memory.
- **R-TB4 (Low).** `brief_key` is a plain SHA-256 of three guessable parts; someone holding the log and the user id could confirm a
  guessed message id (not recover an unknown one). The design chose this key; an HMAC with a stored secret would close it.
- **R-TB5 (Medium).** Image rollback: the collab log replays cleanly into the previous image (checked: not degraded, `room_state`,
  `room_flow`, `list_tasks` answer, a brief shows as an ordinary pending or materialized request with its email taint). The previous
  assistant code does not know `team_briefs`, so its next snapshot write DROPS every brief record: references stop resolving even after
  rolling forward, while the room keeps the briefs. Roll back the flag, not the image.
- **R-TB6 (Low).** Caps and the brief index live in the one process that holds the collab log (like R-TR6 and R-TC2).
- **R-TB7 (Info).** Not built: automatic scanning. `TeamBriefService.process_message` is the single entry point for the operator's HTTP
  route and CLI; the inbox watch does not call it. The live Gmail fetch (`GoogleWorkspace.get_raw_message`) is wired but was not
  exercised against Gmail; tests feed recorded dicts at that one seam. No web UI. `sender_class` is `known` or `unknown`; the design's
  `topic-trusted` is deliberately never produced.
- **R-TB8 (Low).** Collaboration credentials (agent, guest, external coordinator, the operator's own collab token) cannot
  authenticate on the assistant API at all, so they get 401 or 403 on the reference route rather than the 404 a second API-key user
  gets. The existence of a reference is not revealed; the existence of the route is.
- **R-TB9 (Low).** A brief is filed even into a `read_only` room (it is the operator's own assistant, not a guest) and counts against
  the room's pending cap, so a flood of briefs can crowd out guest requests until the operator decides some.

### 3.9 Approval-gated external actions (`control_plane.personal_assistant.external_actions.enabled`, slice 5)
Code: `external_actions.py` (the approval ledger, the executor, the two provider clients), `collab_team_external.py` (who may file,
decide and retry, and the audit trail), `assistant_adapters.ExternalActionsBridge`, `deployment_escalation.GitHubIssueSink`
(credential lookup only), `google_workspace.create_draft` / `find_draft_by_key`. Design: `TEAM_COLLABORATION.md` section 14 slice 5 and
contradiction 10 (the ledger is `AssistantProposal` with `dedupe_key`, not the unwired `workspace_contracts` ledger).

Two actions exist: `github_issue_create` (one issue in the repository the room owner set for a team) and `email_reply_draft` (one Gmail
DRAFT; the code has no method that sends). Both are built only from an email brief the operator already approved, never from text the
filer supplies alone.

Threats and mitigations (all exercised in `test_external_actions_*` and `test_team_external_actions*.py` unless marked):
- **T-EA1, confused deputy.** The operator's credentials act for a request a team agent or a guest wrote. Only the account owner
  (the room owner as a person, or the API key mapped to that user) can approve, reject or retry; a coordinator, an opted-in external
  coordinator, a guest, a contributor, a viewer, the issue writer, an implementer, a reviewer and every agent get 403 plus an audit
  record under their own identity (deduped for 60 s per principal, action and room); a stranger gets 404. `actions.approvers` is
  deliberately NOT honoured for these kinds. The filer chooses neither the repository, the recipient, the thread nor the brief text.
- **T-EA2, injection into the issue body.** The body is the approved brief (already redacted, capped, email-tainted) inside a fixed
  frame, in a fenced block, with a trailing machine marker; the title is single-line, control characters stripped, 200 characters; labels
  come only from `external_actions.github.labels`. The card shows the exact title, labels and body, and approval needs the SHA-256 of
  that content, so what is approved is what is sent. Residual R-EA2: a person or model reading the issue later still reads email text.
- **T-EA3, SSRF and redirect abuse.** The GitHub host comes from YAML only (`github.api_base`; https, or plain http only to a loopback
  host), never from a request or from the repository field; the repository must match `owner/name`; redirects are refused; responses are
  read up to 256 KiB; the path is built from validated parts. Gmail goes through the existing `GoogleWorkspace`, which has its own host
  allowlist.
- **T-EA4, double execution.** The key is `sha256(kind | brief_key)`: the same email is one action for ever (unless it was rejected, or
  expired without starting). The intent (`executing`, attempt count, time) is made durable with an acknowledged write BEFORE the provider
  is called, and a failed write means no call. Every run after the first looks for the key at the provider before creating (GitHub: the
  last line of the issue body, in a listing of issues updated since the first intent; Gmail: an `X-Herdr-Action-Key` header in the newest
  50 drafts). A crash, restart, lost answer or timeout leaves the action `unknown`; nothing but the owner's retry (which re-confirms the
  hash) runs it again, and `recover()` after a restart only READS the provider. Tested through restarts, a lost answer after a successful
  create, a revoked token and a down provider.
- **T-EA5, token exposure.** No credential is in a request, a response, the log, an audit record, the proposal or an error: the token is
  fetched per call from the existing storage (the GitHub App's own `team_issues` write capability, else the server-held `github.token`),
  held in one request header, and a credential sweep over every response, the collab log and the stored snapshot finds none. There is no
  environment variable and no key that names a secret. The static `github.token` fallback is allowed and is the same PAT the escalation
  issues use; remove it as well as the App capability to stop writes (R-EA5).
- **T-EA6, cost and flooding.** `actions_per_hour` (filing) and `executions_per_hour` (provider calls), counted from the ledger; a filer
  is also throttled by the collab service. 429 on the cap.
- **T-EA7, silent failure.** A failure is a visible state (`failed`: a definite refusal; `unknown`: no usable answer) with a fixed
  reason, an owner notification and an audit record; only the owner can retry.
- **T-EA8, send by mistake.** `GmailDrafts` has `create` and `find` only; the connection's existing `gmail.compose` scope can send at the Google API level, so the guarantee is the code (only
  `drafts.create` and a drafts listing are called; a test asserts the send endpoint is never requested); the card says "nothing is sent". The operator sends from Gmail, later, by hand.

Residual risks:
- **R-EA1 (Low-Medium). Exactly once has limits.** A request that reached GitHub only AFTER the next run read the listing (a provider
  still processing a cut connection) can yield a second issue. A Gmail draft older than the newest 50 is not found, so a retry can add a
  second DRAFT (never a second send). Both are rare and visible in the operator's list. A provider that ignores the marker (an edited
  issue body) defeats reconcile.
- **R-EA2 (Medium).** The text of an approved brief ends up in a GitHub issue that other people and models read; "this is data" is
  advice, not a mechanism. The operator sees and approves the exact text first.
- **R-EA3 (Low).** GitHub is not Gmail: the Gmail DRAFT carries the recipient from the original message's sender, taken from the
  assistant's private record, never from the filer; a spoofed From header is the operator's to notice on the card.
- **R-EA4 (Medium). Image rollback.** All state lives in fields the older `AssistantProposal` already had, so an older image replays and
  rewrites the snapshot without losing an action. The older image has no executor and does not know the kind: it lists the action in its
  proposal queue and an approver (not only the owner) can mark it `approved` there, which records permission and runs nothing. After
  rolling forward that action shows as approved-but-not-run and only the owner's retry with the SHA-256 runs it. Roll back the flag first.
  This path is reasoned from the older code, not run against an older image.
- **R-EA5 (Medium).** The `github.token` fallback is a broad personal credential; the App capability `team_issues` is narrower. Prefer
  the App and remove the PAT.
- **R-EA6 (Info).** Everything above runs against CONTRACT-LEVEL FAKE servers (`tests/control_plane/external_fakes.py`) speaking the
  GitHub and Gmail REST shapes; GitHub and Gmail were never called. The real services' behaviour (rate limits, search lag, a draft
  header surviving) is as documented, not observed. No web UI, no attention inbox, no conversation view. The caps live in one process.

## 4. Severity summary (judged from reading; unverified)
| Id | Severity | One line |
|---|---|---|
| R-SH1 | Medium | Sandboxed bundle can phish or self-navigate |
| R-SH2 | Medium | One principal can approve and publish a public share |
| R-SH3 | Medium | Bearer token in URL |
| R-RA1 | Medium | Room-derived revoke is asynchronous |
| R-RA4 / R-WG1 | Medium | Member graph door and room artifact access cannot run in the compose.collab topology |
| R-ART1 | Medium | Legacy artifacts without owner, or without an ACL, are broadly readable |
| R-ART2 | Medium | ACL is an in-memory index; write-through drift shows at restart |
| R-TL2 | Medium | No lease heartbeat: a long task is requeued and can run twice (R-TL1, the opt-in fence, is resolved) |
| R-DP1 | Medium | Image rollback does not roll back the schema |
| R-TR1, R-TR2 | Medium | Team rooms: `direct` acts as suggest; approved guest text still reaches a model as quoted data |
| R-TR3, R-TR4 | Low-Medium | Guest task visibility only hidden with the flag on; collab-only cannot verify a team exists |
| R-TR5-7 | Low | See section 3.8 |
| R-TR8 | Medium | Team roles: an external assignee reads their task's command text |
| R-TR9, R-TR10, R-TR11 | Low-Medium / Low | Team roles: one-process sweep; principal-key review independence; task existence in the graph |
| R-TR14 | Medium | Team roles: image rollback with a person task in the log breaks `room_state` / `room_flow` on the old image |
| R-TR12, R-TR13, R-TR15 | Low | See section 3.8 |
| R-TC1, R-TC5 | Medium | Coordinators: an opted-in external person instructs the team's agents; image rollback loses the requeue fence |
| R-TC2, R-TC3 | Low-Medium | Coordinators: one-process caps; identity-provider revocation lag |
| R-TC4, R-TC6, R-TC7 | Low / Info | See section 3.8 (slice 3) |
| R-DG1, R-DG5 | Medium | Direct: an allowed agent is steered by a guest's quoted words with no approval between; image rollback needs the key removed first |
| R-DG2, R-DG3, R-DG4, R-DG6 | Low-Medium / Low / Info | See section 3.8 (Direct guest level) |

| R-TB1, R-TB2, R-TB5 | Medium | Assistant briefs: injection via the brief text, free text through the excerpt, image rollback drops references |
| R-TB3, R-TB4, R-TB6, R-TB8, R-TB9 | Low-Medium / Low | See section 3.8 (slice 4) |
| R-TB7 | Info | No automatic scan, no web UI, live Gmail fetch not exercised |
| R-EA2, R-EA4, R-EA5 | Medium | External actions: approved brief text lands in an issue; image rollback exposes the kind to the old queue; broad PAT fallback |
| R-EA1, R-EA3 | Low-Medium / Low | External actions: exactly-once limits at the provider; reply recipient comes from the original sender |
| R-EA6 | Info | External actions were tested against contract-level fakes only; no web UI |
| R-SH4, R-CL1, R-DP2 | Low-Medium | See sections |
| R-WG2-4, R-SH5-7, R-ART3, R-RA3, R-TL3, R-CL2 | Low | See sections |

## 5. Rollout and rollback by flag
All flags are YAML only and read at start; a change needs a restart of the process that owns it. "Dark launch" means deploying
with the flag off (migrations are additive, so the image can be ahead of the flag). None of this was exercised for this document.

| Flag | Default | Turn on | Watch | Turn off / rollback |
|---|---|---|---|---|
| `control_plane.unified_workspace.enabled` | off | Migration 0034 applies at start; set `true`; restart control-plane-web. Operator calls `POST /api/v1/graph/work/reconcile`, then reads `/api/v1/graph/work/status` | `status` worker `last_error`, gaps, 5xx on `/graph/work/*`; read as a non-operator key to confirm room rows stay hidden | `false` and restart: routes return 404 again; data stays. Drop tables per 0034 `-- DOWN:` only if they must go |
| `control_plane.unified_workspace.room_artifact_access` (also needs `enabled`) | off | First settle R-RA4 (collab and artifact store in one process); set `true`; restart. Startup syncs every room | grants with `granted_by` `room:*` vs membership; a removed test member's read must fail within one sync interval | `false` and restart stops new grants but does NOT remove written ones. Revoke grants whose `granted_by` starts with `room:` (`herdr-eng control-plane revoke-room-grants --apply`, then restart; see `docs/artifacts/room-access-maintenance.md`) |
| `control_plane.collab.task_lease_seconds` | absent (off) | Set 60..604800, longer than the longest honest task (R-TL2); restart the process that runs collab | `task.requeue` events, 409 `stale attempt`, duplicate results | Remove the key and restart. Tasks already requeued stay requeued; `attempt` survives replay |
| `control_plane.collab.team_rooms.enabled` | off | Set `true` (hot, read each request); existing rooms' guests become Suggest unless a room is set `read_only` first | `suggestion_submitted`/`decided` events, 403/404 rates on `/rooms/*/suggestions`, `team_attached` grants | `false` or `kill_switch: true`: routes 404, guests see tasks again. `herdr-eng rooms detach` first if attached teams must go (works with the flag off). See `docs/operations/team-rooms.md` |
| `control_plane.collab.team_roles.enabled` (also needs `team_rooms`) | off | Set `true` (hot); assign people to roles per room and team; set the policy per team (default escalate) | `task_reminded` / `task_escalated` events, `blocked` tasks in the owner's attention, 409 `no_role_holder` rate | `false` or `kill_switch: true`: new fields unknown, routes 404, sweep stops. Do NOT roll the image back while a person task newer than ~8 days exists (R-TR14); roll back the flag. See `docs/operations/team-rooms.md` |
| `control_plane.collab.coordinators.enabled` (also needs `team_rooms`, `team_roles`) | off | Set `true` (hot); designate an agent per team; `external.enabled` is a second flag and the per-team opt-in a third | `team_coordinator_set`, `task_requeued` events, 429 `coordinator_rate` / `coordinator_open`, 400 `coordination_loop`, 403 audit events from coordinators | `external-coordination off` per team, then `external.enabled: false`, then `enabled: false`; cancel what you do not want. Do not roll the image back (R-TC5) |
| `control_plane.collab.team_rooms.direct_enabled` (also needs `team_rooms`) | off | Set `true` (hot) only after choosing, per room, the agents and roles a guest may address and the caps (`herdr-eng rooms guest-level ROOM direct ...`); defaults are 3 per hour, 2 open | `task_created` events with `origin: guest-direct`, `audit_denied` reasons `direct_*`, 429 `direct_rate` / `direct_open`, `task_updated` cancellations with reason `direct_revoked` | `direct_enabled: false` (the level acts as Suggest at once; open guest tasks stop being served and the next sweep cancels them). Image rollback is safe for serving (an older image replays the log and serves no guest task, checked) but it rejects the unknown key: remove `direct_enabled` first (R-DG5). See `docs/operations/team-rooms.md` |

| `control_plane.personal_assistant.team_briefs.enabled` (also needs `personal_assistant.enabled`, a persistence DSN, `team_rooms`) | off | Set `true` with a topic list; restart the control plane (read at start); attach a team to a room first | `suggestion_submitted` events with `source: assistant_brief`, 429 `brief_rate`, pending queue age, assistant audit `assistant.team_brief.*` | `false` and restart: both routes 404, the in-process door closes, briefs already filed stay in the queue (decide or reject them). Do NOT roll the image back (R-TB5). See `docs/operations/team-rooms.md` |
| `control_plane.personal_assistant.external_actions.enabled` (also needs `personal_assistant.enabled` with a persistence DSN, `team_rooms`, an approved brief, a team issue repository set by the owner) | off | Set `true` with `github.labels`; give the App the `team_issues` write capability (or keep `github.token`); restart the control plane | `external_action_filed` / `_decided` events, assistant audit `assistant.external.*`, 429 caps, actions in `unknown` or `failed`, 403 audit records | `false` or `kill_switch: true` and restart: every route 404; actions in the ledger stay. Do NOT roll the image back first (R-EA4). Remove the PAT and the App capability to stop writes. See `docs/operations/team-rooms.md` |
| Share links `control_plane.share.enabled` (+ `signing_secret`, `share.public_url`) | off | Complete the share block; `deploy.sh` refuses incomplete config, renders the edge with `/s/`, starts `share-public` | share `events` (`opened`, `denied`), 404 rate on `/s/`, live bytes | Revoke individual shares first (`POST .../shares/{sid}/revoke` removes state, then bundle); then `enabled: false` and deploy: the edge stops routing `/s/` and `share-public` is stopped |
| Per-user rollout | not built | The spec asks for it; every flag today is global | | |

Revert order: `room_artifact_access`, then `enabled`, then restart; revoke public shares before disabling the share edge so the
bundle volume is cleaned; leave migrations in place.

## 6. Accessibility checklist for screens that do not exist yet
This is a checklist to apply when P06-P08 screens are built. It is **not an audit**: no screen was tested with a screen reader,
keyboard, contrast tool or zoom, and nothing below has been observed.
- [ ] Team Map has a text equivalent reachable by keyboard and offered by default to screen readers (`packages/team-map-model.js` already produces the sentences; the view must expose them).
- [ ] Every graph node and edge is reachable by Tab/arrow keys, has an accessible name (kind, name, status, meaning of the edge) and a visible focus ring.
- [ ] Opening the inspector moves focus into it and Escape returns focus to the node; no keyboard trap.
- [ ] Status is never only colour; contrast meets WCAG 2.2 AA (4.5:1 text, 3:1 UI); the dashboard contrast ratchet in `ui-gates` is the baseline.
- [ ] Live updates (new message, task state, requeue) use polite live regions; reconnect and "task requeued" notices are announced, not only shown.
- [ ] Approval and share confirmation dialogs state the exact exposure (audience, file count, expiry) in text, are keyboard operable, and the public/destructive action is not the default focus.
- [ ] Reduced motion respected for layout animation; nothing conveyed only by animation.
- [ ] Usable at 200 percent zoom and 320 px width without two-direction scrolling; touch targets at least 24 px.
- [ ] Progress uses readable milestone strings ("2 of 5 tasks done"), never an invented percentage.
- [ ] Share viewer and sign-in redirect keep a meaningful title, language attribute and heading order; the 404 text is readable by assistive tech.
- [ ] Terminal clients (Pi) offer a plain-text mode; reconnect notices are text, not cursor tricks.
