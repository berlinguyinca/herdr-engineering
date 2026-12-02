# Access Registry and Enforcement Implementation Plan (plan 1 of 2)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One operator-controlled approval registry that the collab network, the member web and both lab-link implementations obey, with go-live grandfathering, Disable/Revoke, a "someone is waiting" notification and the core Access page.

**Architecture:** collab-public's user registry (its event log) stays the only writer. It publishes an atomic snapshot, `access.json`, into a host directory that every door mounts read-only. Each door decides with a shared reader, `access_registry.py`, which is duplicated byte-for-byte into `herdr_artifact_host` the way `share_lab.py` already is. Lab doors that meet an unapproved recipient drop a request file into a per-door spool. collab-public ingests the spool into its pending queue. herdr-cp-web serves the Access page from collab's operator API plus its own share data. Enforcement at the doors is behind a flag. The operator turns it on only after the go-live step.

**Tech Stack:** Python 3 (aiohttp and stdlib HTTP servers, asyncpg), plain ES-module JS dashboard (`node --test`, Playwright CLI), Woodpecker CI.

**Spec:** `docs/superpowers/specs/2026-11-18-access-approval-design.md`

**Plan 2** (separate document, written after this one ships) covers the assistant, the notebook, GitHub evidence, the warnings banner, "last seen" and the "Keys & machines" section. The Access page built here leaves visible slots for them that read "not available yet".

## Global Constraints

- The repo is public. No emails, names, account counts, hostnames of personal devices or security posture details in code, tests, fixtures or commit messages. Fixtures use `user-a`, `a@example.org` and similar.
- TDD with real dependencies. No mocks, stubs or fakes. Tests use real files in `tmp_path`, the real `FileEventLog`, real Postgres via the existing `wg_pg` / `share_postgres` / `host_postgres_server` fixtures, and real HTTP servers.
- Never print secrets or tokens.
- Trusted (auto-approved) groups are exactly the collab `cognito_group` plus `approver_groups` from the fleet config. On Bender these are `local.dev`, `Administrators` and `Managers`.
- Only `collab.operator_user` approves, denies, disables, enables or revokes. Trusted groups get no approve rights.
- Every door re-checks the registry on every request, with a cache of at most **60 seconds**.
- `members.json` stays the source of group membership. The registry wins over it.
- A revoke holds until the operator approves the person again. Being in a trusted group never clears it.
- Disable and Revoke act on this app's registry only, never on the Cognito account.
- An unapproved lab-link recipient is **blocked until approved**. Their attempt becomes a pending request that records the inviting link. The invitation is not approval.
- Go-live approves collab users who are `approved` or `pending`, every current `local.dev` member, and the operator. Users who are `kicked`, `denied` or `disabled` stay that way. A dry run comes first.
- The dashboard is desktop-only. Do not add phone or tablet work.
- Merge rules: the `Opus agent review` status on the exact head, green `structural-gates`, `artifact-handoff` and `unit-gates`, then `gh pr merge --squash --match-head-commit`. Never use `--admin`.

## Review Focus

1. **The snapshot is missing, stale or malformed** (collab-public is down, or the disk is full). Doors with enforcement on must refuse everyone except a session already admitted within the cache window, and log why. They must never fail open. Pinned in Task 3: `test_stale_snapshot_refuses`, `test_malformed_snapshot_refuses`.
2. **A trusted-group member who has never signed in to collab** reaches the member web or a lab link first. They are admitted, because they are trusted and absent from the registry, and are not queued. Pinned in Task 3: `test_trusted_unknown_user_admitted`.
3. **A revoked or disabled trusted-group member signs in again.** They stay blocked at collab and at every door. Pinned in Task 1 (`test_revoked_trusted_member_stays_revoked_on_sign_in`) and Task 3 (`test_blocked_beats_trusted_group`).
4. **The same lab recipient retries many times, or many recipients arrive at once.** There is one spool file per user per door, overwritten, with a cap of 500 per door. Collab ingests each file once. Pinned in Task 5: `test_spool_overwrites_per_user`, `test_spool_cap`. Pinned in Task 2: `test_ingest_is_idempotent`.
5. **Approving a lab-link requester who has no collab email yet.** The spooled request carries the email verified from the ID token, so Approve works without a collab sign-in. Pinned in Task 2: `test_ingested_request_carries_verified_email_and_can_be_approved`.

---

### Task 1: Operator-only decisions, the `revoked` status and trusted groups

**Files:**
- Modify: `herdr_engineering/control_plane/collab.py`. Change `USER_STATUSES` (:128), `USER_ACTIONS` (:129), `_admit` (:1673), `list_users` (:2032), `decide_user` (:2069), `_REFUSED` (:1495), and the status `order` in `list_users`.
- Modify: `herdr_engineering/cli.py:4858-4861`, where `ApprovalPolicy` is built.
- Modify: `deploy/control-plane/fleet-config.example.yaml`, the comment on `approver_groups`.
- Test: `tests/control_plane/test_collab_approval.py`

**Interfaces:**
- Produces:
  - `USER_STATUSES` gains `"revoked"`.
  - `USER_ACTIONS["revoke"] == "revoked"`.
  - `ApprovalPolicy(auto_groups=..., approver_groups=())` is built with `auto_groups = {cognito_group, *approver_groups}` and an empty `approver_groups`.
  - `decide_user` refuses any non-admin principal with `CollabError(403, "only the operator can do this")`.

- [ ] **Step 1: Write the failing tests.** Add them to `test_collab_approval.py` and build them with the file's existing service helpers.
  - `test_trusted_member_cannot_approve_others`: a `Managers` member's `decide_user(..., "approve")` on a pending user raises a 403, and `list_users` raises a 404.
  - `test_cli_policy_trusts_approver_groups_without_approve_rights`: the policy built from args with `collab_cognito_group="local.dev"` and `collab_approver_group=["Managers"]` gives `auto_groups == {"local.dev","Managers"}` and `approver_groups == frozenset()`. Extract the build into `collab_approval_policy(args) -> ApprovalPolicy | None` in cli.py so it can be called directly.
  - `test_revoke_sets_revoked_and_kicks`: the operator revokes an approved user, so the status is `"revoked"`, their rooms and agents are removed exactly as for `kick`, and one `user_decided` event has `action == "user.revoke"`.
  - `test_revoked_trusted_member_stays_revoked_on_sign_in`: a revoked user whose token carries `Managers` gets a 403 from `authenticate`, and the status stays `"revoked"`.
  - `test_operator_approve_clears_revoke`: approving a revoked user sets the status to `"approved"`, and enabling a revoked user raises a 409.
- [ ] **Step 2: Run** `pytest tests/control_plane/test_collab_approval.py -q`. Expected: the five new tests FAIL.
- [ ] **Step 3: Implement.**
  - Add `"revoked"` to `USER_STATUSES`, and `"revoke": "revoked"` to `USER_ACTIONS`.
  - Set `_REFUSED["revoked"] = "your access was removed; ask the operator"`.
  - In `decide_user`, replace the approver branch so every non-admin gets the 403, and run the `kick` cleanup for `action in ("kick", "revoke")`.
  - In `list_users`, require `pr.admin`, and put `"revoked": 2` into `order`. Shift `kicked` and the later entries by one.
  - Add `collab_approval_policy(args)` to cli.py and use it at :4858.
  - `_admit` needs no change, because it already refuses existing refused statuses and only upgrades `pending`. Step 1's test proves this.
- [ ] **Step 4: Run** `pytest tests/control_plane/test_collab_approval.py tests/control_plane -q -k "collab"`. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(collab): operator-only decisions, revoke status, trusted groups auto-approve only"`.

### Task 2: The access snapshot writer and request ingestion in collab-public

**Files:**
- Create: `herdr_engineering/control_plane/collab_access.py`
- Modify: `herdr_engineering/control_plane/collab.py`. Add a hook after `_commit` of `user_registered`, `user_decided` and `identity_linked`, plus a 30-second tick in the existing background loop that `_expire_helpers` runs in.
- Modify: `herdr_engineering/cli.py`, adding the `--collab-access-dir` arg, `COLLAB_CONFIG_KEYS` (:5149) and `_apply_collab_config` (:5180).
- Modify: `herdr_engineering/fleet_config_cli.py`, covering `COLLAB_KEYS` (:193), validation in `collab_values` (:206) and `render_collab` (:365).
- Modify: `deploy/control-plane/compose.collab.yaml`, mounting `${HERDR_ACCESS_DIR:?run deploy.sh}:/access` read-write for collab-public. Also modify `deploy/control-plane/deploy.sh`, which creates `HERDR_ACCESS_DIR` with `requests/lab-cp` and `requests/lab-host`, owned like `HERDR_COLLAB_SYNC_DIR` but writable by the collab-public uid.
- Test: `tests/control_plane/test_collab_access.py`, and extend `tests/control_plane/test_central_config_servers.py` for the new key.

**Interfaces:**
- Produces:
  - The snapshot file is `<access_dir>/access.json`. It is written with temp-file, fsync and `os.replace`, mode 0644, and looks like this:
    ```json
    {"version": 1, "written": 1795036002.0, "operator": "<uid>",
     "trusted_groups": ["Managers", "local.dev"], "people": {"<uid>": "approved"}}
    ```
    The `people` values come from `USER_STATUSES`, and the operator always appears as `"approved"`. The file holds no emails.
  - `build_snapshot(users: Mapping[str, Mapping], operator: str, trusted: Iterable[str], now: float) -> dict`
  - `write_snapshot(access_dir: Path, snapshot: dict) -> None`
  - A request spool file is `<access_dir>/requests/<door>/<sha256(user)[:32]>.json` with the shape `{"user", "email", "door", "share_id", "invited_by", "at"}`, written by Task 5.
  - `read_requests(access_dir: Path) -> list[AccessRequest]`. `AccessRequest` is a frozen dataclass with those fields plus `key: tuple[str, int]`, which is the (path, mtime_ns) pair.
  - `CollabService.ingest_access_requests() -> int`. It registers unknown users as `pending` with `decided_by=None` and adds `requested_via={"door","share_id","invited_by"}` to the `user_registered` payload, which `_user_row` exposes as `requested_via`. It links the verified email through the same `identity_linked` event `link_identity` writes. Already-known users are left alone, and keys already ingested are skipped in memory.

- [ ] **Step 1: Write the failing tests.**
  - `test_snapshot_lists_every_user_and_operator`
  - `test_snapshot_written_atomically_after_decision`: after `decide_user(approve)`, `access.json` shows `approved`, and no `*.tmp` file is left behind.
  - `test_snapshot_has_no_emails`: no `@` appears anywhere in the file.
  - `test_ingested_request_carries_verified_email_and_can_be_approved`
  - `test_ingest_is_idempotent`: ingesting twice gives one `user_registered`.
  - `test_ingest_ignores_malformed_and_oversized_files`: anything over 4 KiB, or JSON that is not an object, is skipped and logged.
  - `test_collab_access_dir_config_key`: the fleet config is rendered into collab args.
- [ ] **Step 2: Run** `pytest tests/control_plane/test_collab_access.py -q`. Expected: FAIL with an import error.
- [ ] **Step 3: Implement** `collab_access.py` with the functions above. Wire `CollabService(access_dir: Path | None = None)` so it rewrites the snapshot after each relevant commit, outside `_lock`, from a copy taken under it. The tick rewrites it every 30 seconds so that `written` stays fresh, and then calls `ingest_access_requests()`. When `access_dir` is `None`, nothing changes.
- [ ] **Step 4: Run** `pytest tests/control_plane/test_collab_access.py tests/control_plane/test_central_config_servers.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(collab): publish access snapshot and ingest lab access requests"`.

### Task 3: The shared door reader `access_registry.py`

**Files:**
- Create: `herdr_engineering/access_registry.py`
- Create: `herdr_artifact_host/access_registry.py`, a byte-identical copy.
- Test: `tests/control_plane/test_access_registry.py`, plus `tests/artifact_host/test_access_registry_copy.py`, which asserts the two files are byte-equal.

**Interfaces:**
- Produces:
  ```python
  class Verdict(enum.Enum): ADMIT = "admit"; PENDING = "pending"; BLOCKED = "blocked"; UNAVAILABLE = "unavailable"
  @dataclass(frozen=True)
  class AccessSnapshot: written: float; operator: str; trusted_groups: frozenset[str]; people: Mapping[str, str]
  def parse_snapshot(raw: bytes) -> AccessSnapshot          # ValueError on anything malformed; caps raw at 4 MiB
  class AccessRegistry:
      def __init__(self, path: Path, *, max_age: float = 300.0, cache_seconds: float = 15.0,
                   now: Callable[[], float] = time.time) -> None   # cache_seconds is clamped to <= 60
      def snapshot(self) -> AccessSnapshot | None              # None when missing, malformed or older than max_age
      def verdict(self, user: str, groups: Iterable[str]) -> Verdict
  ```
- The decision rule, in this order:
  1. No snapshot: `UNAVAILABLE`.
  2. `user == operator`: `ADMIT`.
  3. The state is `approved`: `ADMIT`.
  4. The state is `pending`: `PENDING`.
  5. Any other state that is present: `BLOCKED`.
  6. The user is absent and their groups intersect `trusted_groups`: `ADMIT`.
  7. Otherwise: `PENDING`.

- [ ] **Step 1: Write the failing tests.** Each test writes a real `access.json` into `tmp_path` and takes a controllable `now`.
  - `test_operator_admitted`
  - `test_approved_admitted`
  - `test_pending_is_pending`
  - `test_blocked_beats_trusted_group`, one case per status: `revoked`, `disabled`, `kicked` and `denied`.
  - `test_trusted_unknown_user_admitted`
  - `test_unknown_untrusted_is_pending`
  - `test_stale_snapshot_refuses`: with `written` older than `max_age`, the verdict is `UNAVAILABLE`.
  - `test_malformed_snapshot_refuses`
  - `test_missing_snapshot_refuses`
  - `test_cache_seen_change_within_60s`: rewrite the file, advance `now` by 61 seconds, and the new state is visible.
  - `test_cache_seconds_clamped`
  - `test_copies_identical`
- [ ] **Step 2: Run** `pytest tests/control_plane/test_access_registry.py tests/artifact_host/test_access_registry_copy.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Use stdlib only, because the artifact host image must not import `herdr_engineering`. Re-read the file when `cache_seconds` has passed or the mtime changed, whichever comes first.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(access): shared registry reader for every door"`.

### Task 4: The member web obeys the registry (artifact host)

**Files:**
- Modify: `herdr_artifact_host/host_config.py`. Add an `access` block, `{dir: str = "/access", enforce: bool = False}`, to the public role's config. Parse it the way `cognito` is parsed at :62/:197.
- Modify: `herdr_artifact_host/member_api.py`. In `MemberSurface._authenticate` (:1900) and `_exchange` (:1849), after `authenticator.exists`, refuse unless `verdict == ADMIT` when `enforce` is set. Groups come from the existing `SyncedDirectory.groups(user)`. Build the `AccessRegistry` in `build_member_settings` (:2338) and keep it on `MemberSettings` (:222).
- Modify: `herdr_artifact_host/housekeeping.py`. Add a new `_registry_revoked() -> set[str]` that reads the snapshot and feeds `_revoke_shares` (:262) **only**. Revoked users are never added to the "out" set, which drives artifact cleanup, because artifacts stay for the operator.
- Modify: `herdr_engineering/fleet_config_cli.py`, so `render_artifact_host` (:838) emits `access.enforce` from `control_plane.collab.access_enforce`. Add `access_enforce` as a bool key to `COLLAB_KEYS`, `collab_values` and cli.py `COLLAB_CONFIG_KEYS`, default false.
- Modify: `deploy/artifact-host/compose.yaml`. Mount `${HERDR_ACCESS_DIR:?run deploy.sh}:/access:ro` on artifact-host-public.
- Test: extend `tests/artifact_host/test_member_api.py` and `tests/artifact_host/test_housekeeping.py`, and add `tests/test_artifact_host_compose.py` coverage for the mount.

**Interfaces:**
- Consumes: `AccessRegistry` and `Verdict` from Task 3 (the `herdr_artifact_host.access_registry` copy).
- Produces: `MemberSettings.access: AccessRegistry | None`. It is `None` when `enforce` is false.

- [ ] **Step 1: Write the failing tests** against a real member API server and the existing `host` fixtures.
  - `test_member_web_refuses_disabled_member_within_a_minute`: a `local.dev` member with a live session is marked `disabled` in `access.json`. After the cache passes, the next request gets a 401.
  - `test_member_web_unchanged_when_enforce_off`
  - `test_member_web_refuses_when_snapshot_unavailable_and_enforce_on`
  - `test_housekeeping_revokes_shares_of_revoked_member_and_keeps_artifacts`: their `shares` rows become `revoked` with a `share_events` reason of `access_revoked`, and their `artifacts` rows remain.
  - `test_housekeeping_disabled_registry_member_keeps_shares`
- [ ] **Step 2: Run** `pytest tests/artifact_host/test_member_api.py tests/artifact_host/test_housekeeping.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** as listed under Files. In `_revoke_shares`, give the revoked set its own `UPDATE` so its event detail reads `{"reason": "access_revoked"}`.
- [ ] **Step 4: Run** the same command plus `pytest tests/test_artifact_host_compose.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(artifact-host): member web and housekeeping obey the access registry"`.

### Task 5: Lab links are blocked until approved (both implementations)

**Files:**
- Create: `herdr_engineering/access_spool.py` and its byte-identical copy `herdr_artifact_host/access_spool.py`.
- Modify: `herdr_artifact_host/public_server.py`, in `lab_session` (:1007) after `authorise` (:1026), and on the lab session re-check path that calls `still_admitted`.
- Modify: `herdr_engineering/control_plane/share_public.py`, in `_session` (:1866) after `authorise` (:1881), and on its `still_admitted` re-check.
- Modify: `herdr_engineering/control_plane/share_static/share.js` and `herdr_artifact_host`'s `share_static/share.js` (both copies). In `openShare` (:65), a 403 JSON response `{"status": "awaiting_approval"}` shows "Your request to open this is with the operator. You will be able to open the link once they approve you." Everything else still goes to `fail()`.
- Modify: `deploy/control-plane/compose.collab.yaml` for share-public: `/access:ro`, plus `${HERDR_ACCESS_DIR}/requests/lab-cp:/access-requests`. Modify `deploy/artifact-host/compose.yaml` for artifact-host-public: `${HERDR_ACCESS_DIR}/requests/lab-host:/access-requests`. Add the `access` config to both lab settings: `lab_settings()` at share_public.py:313 and public_server.py:243.
- Test: `tests/control_plane/test_access_spool.py`, `tests/control_plane/test_share_public.py` (extend), `tests/artifact_host/test_lab_access.py`, and the `packages`-level node test for share.js if one exists, otherwise `tests/playwright/share-lab-pending.test.mjs`.

**Interfaces:**
- Consumes: `AccessRegistry` and `Verdict` (Task 3), and the spool file format (Task 2).
- Produces:
  ```python
  def spool_request(spool_dir: Path, *, user: str, email: str, door: str, share_id: str,
                    invited_by: str | None, now: float, cap: int = 500) -> bool   # False when capped
  def prune_spool(spool_dir: Path, *, now: float, max_age: float = 14 * 86400) -> int
  ```
- Door behaviour once `authorise` has granted, when enforcement is on:
  - `ADMIT`: as today.
  - `PENDING`: spool the request with `door="lab-cp"` or `door="lab-host"`, `invited_by` set to the share's `created_by`, and the grant's verified `email`. Record a `denied` share event with detail `{"reason": "awaiting_approval"}`, then answer 403 `{"status": "awaiting_approval"}`.
  - `BLOCKED` or `UNAVAILABLE`: the existing uniform deny (a 404) with reason `access_blocked` or `access_unavailable`.

- [ ] **Step 1: Write the failing tests.**
  - `test_spool_overwrites_per_user`
  - `test_spool_cap`
  - `test_prune_spool_removes_old_files_only`
  - `test_spool_copies_identical`
  - For each implementation:
    - `test_lab_unapproved_recipient_gets_awaiting_approval_and_is_spooled`
    - `test_lab_approved_recipient_admitted`
    - `test_lab_revoked_recipient_gets_uniform_404`
    - `test_lab_session_ends_after_disable` (the `still_admitted` path)
    - `test_lab_unchanged_when_enforce_off`

  Use the real Cognito test tokens the existing `test_share_public.py` builds.
- [ ] **Step 2: Run** `pytest tests/control_plane/test_access_spool.py tests/control_plane/test_share_public.py tests/artifact_host/test_lab_access.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** as specified. Prune the spool at most once an hour, from the door's existing periodic task or lazily on spool.
- [ ] **Step 4: Run** the same command, then `npx playwright test tests/playwright/share-lab-pending.test.mjs` if you added it. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(share): lab links blocked until the operator approves the recipient"`.

### Task 6: Go-live grandfathering

**Files:**
- Modify: `herdr_engineering/control_plane/collab.py`. Add `go_live(pr, apply: bool) -> dict` and a route `POST admin/users/go-live` in `dispatch` (:7031 block). The route is operator listener only: it requires `pr.admin`.
- Modify: `herdr_engineering/control_plane/collab_http.py`. Add `HttpCollab.go_live(pr, apply: bool) -> dict`.
- Modify: `herdr_engineering/cli.py`. Add the subcommand `herdr-eng access go-live [--apply]`. It prints the report as a table of user id and the action it will take, and prints no emails.
- Test: `tests/control_plane/test_collab_go_live.py`

**Interfaces:**
- Produces: `go_live` returns `{"approve": [uid...], "register": [uid...], "unchanged": {"kicked": [...], "denied": [...], "disabled": [...], "revoked": [...]}, "applied": bool}`.
  - `approve` lists existing `pending` users.
  - `register` lists `local.dev` members from `/sync/members.json` (the collab `member_groups_path`) who are not in the registry.
  - With `apply=True`, both lists are committed as `approved` with `decided_by="go-live"` and reason `"grandfathered at go-live"`, skipping the email requirement.
  - It is idempotent: a second apply is empty.

- [ ] **Step 1: Write the failing tests.**
  - `test_go_live_dry_run_changes_nothing`
  - `test_go_live_approves_pending_and_registers_local_dev_members`
  - `test_go_live_leaves_kicked_denied_disabled`
  - `test_go_live_idempotent`
  - `test_go_live_requires_operator_listener`: from the public listener it is a 404.
  - `test_go_live_without_members_file_refuses`: a 409 saying the "member list is unavailable". This means it never grandfathers half the people silently.
- [ ] **Step 2: Run** `pytest tests/control_plane/test_collab_go_live.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(collab): go-live grandfathering with a dry-run report"`.

### Task 7: The Access API in herdr-cp-web, plus revoking lab links in the control-plane store

**Files:**
- Create: `herdr_engineering/control_plane/access_api.py`
- Modify: `herdr_engineering/control_plane/api.py`. Dispatch `/api/v1/access...` next to `route_members` (:3355), and advertise the capability `access` in `/api/v1/health` the way the members panel's capability is advertised.
- Modify: `herdr_engineering/control_plane/collab_http.py`. Add `list_users(pr, status=None)`, `user_log(pr)` and `decide_user(pr, uid, action, body)` wrappers if they are missing; the existing client methods cover only the room calls. Also add `access_overview(pr)`, which maps to a new collab route `GET admin/access`.
- Modify: `herdr_engineering/control_plane/collab.py`. `GET admin/access` (admin only) returns `list_users` rows plus, for each user, `groups`: the trusted groups they belong to, taken from members.json via the collab `SyncedDirectory`. It also returns `why`, which is one of `"operator"`, `"trusted:<group>"`, `"approved by <decided_by> at <decided_at>"` or `"waiting"`.
- Modify: `herdr_engineering/control_plane/artifact_shares.py`. Add `revoke_shares_created_by(conn, principals: Sequence[str], actor: str, reason: str) -> int`, which sets `state='revoked'` and inserts `artifact_share_events` rows with kind `revoked`.
- Test: `tests/control_plane/test_access_api.py`

**Interfaces:**
- Consumes: the `HttpCollab` operator API and `artifact_shares`.
- Produces (every route requires `handler._require("operator")`):
  - `GET /api/v1/access` returns `{"waiting": [Row], "everyone": [Row], "counts": {...}, "plan2": {"assistant": "not available yet"}}`.
    - `Row` = `{"user_id", "email", "status", "why", "requested_via", "doors": {"collab": status, "member_web": "admitted" | "no" | "blocked", "lab_links": {"invited_to": int}}}`.
    - `member_web` is `"admitted"` when `local.dev ∈ groups` and the registry verdict would admit them.
    - `invited_to` counts live control-plane shares whose `allow_emails` contains the user's email.
  - `GET /api/v1/access/people/<uid>` returns `{"row": Row, "history": [...]}`, where the history is `user_log` filtered to that uid.
  - `POST /api/v1/access/people/<uid>/<action>` takes an `action` of `approve`, `deny`, `disable`, `enable` or `revoke`, and a body of `{"reason"?: str}`.
    - For `revoke`, it calls collab, then `revoke_shares_created_by(conn, [f"member:{uid}", f"collab:{uid}"], actor="operator", reason="access_revoked")`.
    - The response is `{"row": Row, "links_revoked": int}`.

- [ ] **Step 1: Write the failing tests** against a real collab service on its operator listener, the real cp-web handler and `wg_pg`.
  - `test_access_requires_operator_key`: a viewer key gets a 403.
  - `test_access_lists_waiting_and_everyone`
  - `test_access_row_why_trusted_and_approved_by`
  - `test_revoke_revokes_control_plane_shares_created_by_person`
  - `test_disable_keeps_shares`
  - `test_access_capability_advertised`
- [ ] **Step 2: Run** `pytest tests/control_plane/test_access_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command plus `pytest tests/control_plane -q -k "collab_http or artifact_shares"`. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(control-plane): operator Access API with revoke of created links"`.

### Task 8: The Access page in the dashboard (layout A, core)

**Files:**
- Create: `packages/access-view.js`, exporting `mountAccessView(container, client, {signal})`.
- Modify: `packages/herdr-web-client/client.js`. Add `access()`, `accessPerson(uid)` and `accessDecide(uid, action, reason)`.
- Modify: `packages/app.js`. Add a `NAV` entry "Access", gated on capability `access`, and the `ROUTES` entry `#/access`.
- Test: `packages/access-view.test.js` (node --test against a real local HTTP server serving fixture JSON, following `artifact-members-panel.test.js`), and `tests/playwright/access.test.mjs` with `tests/playwright/access-server.py` (following `artifact-members.test.mjs` and `artifact-members-server.py`).

**Interfaces:**
- Consumes: the Task 7 routes.
- Page sections, in order:
  1. A warnings banner slot. Plan 1 fills it only with "N waiting".
  2. **Waiting for you**: person, asked for (door, plus "invited by … via link" when `requested_via` is set), an Assistant column that reads "not available yet", and Approve / Deny.
  3. **Everyone with access**: person, why trusted, and the Collab / Member web / Lab links columns, plus Disable (Enable when disabled) and Revoke, with a text filter over email, user id and groups. A row opens a detail pane with every door and the decision history.
  4. **Keys & machines**: a placeholder that reads "coming in the next update".
- Revoke asks for confirmation inline with the copy "Revoke removes their access everywhere and revokes the N links they created. Their artifacts stay. They would have to ask again." Use an inline confirm row, not `window.confirm`.

- [ ] **Step 1: Write the failing tests.**
  - `renders waiting before everyone`
  - `approve posts and moves the row`
  - `revoke requires inline confirm then posts`
  - `filter narrows everyone`
  - `hides itself on 403`
  - Playwright: `operator approves a waiting person and revokes another`
- [ ] **Step 2: Run** `node --test packages/access-view.test.js`. Expected: FAIL.
- [ ] **Step 3: Implement**, reusing the members panel's table and button styles.
- [ ] **Step 4: Run** `node --test packages/access-view.test.js && npx playwright test tests/playwright/access.test.mjs`. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(dashboard): Access page with queue, everyone, disable and revoke"`.

### Task 9: Tell the operator when someone is waiting

**Files:**
- Create: `herdr_engineering/control_plane/access_watch.py`
- Modify: the cp-worker periodic loop. Wire it next to an existing periodic job; `grep -n "attention_inbox\|interval" herdr_engineering/control_plane/worker*.py` finds the scheduler.
- Test: `tests/control_plane/test_access_watch.py`

**Interfaces:**
- Consumes: `HttpCollab.list_users(pr, status="pending")`, `AssistantService.notify(tenant_id, user_id, key, priority, text, link)` (assistant.py:5772) and `PushNotifier.notify(account_id, key, title, body, kind=...)` (rakazo_push.py:189).
- Produces: `async def notify_waiting(pending: Sequence[Mapping], notify: Callable[[str, str, str], Awaitable[None]], *, now: float) -> int`.
  - It notifies once per pending user (key `access-waiting:<uid>`), with the text "Someone is waiting for access" and the link `#/access`.
  - The text holds no email, because notifications can surface on a lock screen.
  - It sends a daily reminder keyed `access-waiting:<uid>:<yyyy-mm-dd>` while the user is still pending.

- [ ] **Step 1: Write the failing tests.**
  - `test_notifies_once_per_new_pending`
  - `test_daily_reminder_while_pending`
  - `test_no_email_in_text`
  - `test_wired_into_worker_with_real_collab`: a real collab plus a real assistant notification table via `wg_pg`, then assert that the row exists.
- [ ] **Step 2: Run** `pytest tests/control_plane/test_access_watch.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** with `git commit -m "feat(control-plane): notify the operator when someone waits for access"`.

### Task 10: Rollout runbook and enforcement switch-on (operator-gated)

**Files:**
- Create: `docs/runbooks/access-go-live.md`, with no PII.
- Modify: `deploy/control-plane/fleet-config.example.yaml`. Document `collab.access_dir` and `collab.access_enforce: false`.

Steps. Each Bender step first checks `rollout-owner.json` and `herdr-deploy`, and never restores config backups wholesale.
- [ ] **Step 1:** Write the runbook. It covers:
  - deploying with `access_enforce: false`;
  - confirming `access.json` is fresh (`written` within 60 seconds) and has one entry per collab user;
  - running `herdr-eng access go-live` (the dry run) and showing the report to the operator;
  - **on the operator's yes**, running `--apply`;
  - checking the Access page;
  - **on the operator's yes**, setting `access_enforce: true` and redeploying;
  - running a smoke test: a non-trusted test account opening a lab link gets "with the operator", and the operator's own sign-in still works at all three doors;
  - rolling back by setting `access_enforce: false` and redeploying.
- [ ] **Step 2: Commit** with `git commit -m "docs: access go-live runbook"`.
- [ ] **Step 3:** After Tasks 1–9 are merged and deployed, carry out the runbook. The `--apply` and the enforcement switch each need the operator's explicit yes in chat.

## PR grouping

- PR 1: Task 1.
- PR 2: Tasks 2 and 3.
- PR 3: Tasks 4 and 5.
- PR 4: Task 6.
- PR 5: Tasks 7, 8 and 9.
- PR 6: Task 10.

Enforcement stays off until Task 10, so the anti-goal "never silently lock out someone who has access today" holds at every merge.

## Designer calls made in this plan (beyond the spec)

- The registry is the existing collab user registry. Other doors read a published snapshot, because collab-public and share-public have no database and the artifact host has its own.
- The member web keeps its `local.dev` group rule as its own door rule. The registry adds approval and the veto on top.
- If the snapshot is missing or older than 5 minutes, doors with enforcement on fail closed. The page will warn about this in plan 2.
- `approver_groups` keeps its config name and now means "trusted, auto-approved". Renaming it would break the live fleet config for no gain.
