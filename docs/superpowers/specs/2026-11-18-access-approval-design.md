# Access approval and the Access page

Status: approved by the operator 2026-12-02. Date: 2026-11-18.

## Why

An audit of the deployment on 2026-11-18 found that who can reach the app is spread over several mechanisms nobody sees in
one place, and that some of them admit people the operator never looked at:

- The collab network (`mcp.local.metabolomics.us`) runs in approval mode, but any account in the shared Cognito
  pool can sign in and ask, and members of the trusted groups `local.dev`, `Administrators` and `Managers` are approved
  the moment they sign in.
- The member web (`my.artifacts.local.metabolomics.us`) admits exactly the `local.dev` Cognito group, with no
  approval step at all.
- Lab share links admit whatever emails the link's creator typed into its allow-list.
- One account removed from collab can still use the member web, and one request waited for weeks because nothing
  told the operator.

The operator's rule: **anyone who uses this app is approved by the operator**. Members of the trusted groups are the
one exception. An assistant helps decide but never decides.

## Goals

1. One approval registry for everyone who uses the app, covering three doors: the collab network / MCP, the member
   web, and lab share links. One approval admits a person through all three. Each door still applies its own extra
   rules on top, for example a lab link's allow-list.
2. Trusted without asking: members of `local.dev`, `Administrators` and `Managers` (the operator's decision; "they are
   trusted"). The operator is always approved. Everyone else waits in a queue for the operator.
3. An assistant that, for every pending request, answers the operator's actual question: *is this person part of my
   team or a close associate?* It recommends approve / deny / unsure, shows its evidence, and **never approves or
   denies on its own**.
4. The assistant's evidence comes from two sources:
   - **The operator's notebook.** The operator tells the assistant over time who counts, for example "Lin is my
     postdoc", "anyone in Tom Metz's group at PNNL", or "X left the lab". The notes are stored, readable and editable.
     When the operator decides a request, the assistant offers to record why.
   - **GitHub activity.** People who often work with the operator's repositories (`berlinguyinca/*`,
     `metabolomics-us/*`) tend to be collaborators: their commits, pull requests, reviews and issues, how many and how
     recently, and org membership.
5. An **Access page** in the operator dashboard, laid out as one page (layout A from the mockup):
   - **Warnings banner** at the top.
   - **"Waiting for you"**: each pending person with what they asked for, the assistant's recommendation and evidence,
     and Approve / Deny.
   - **"Everyone with access"**: one row per person showing why they are trusted (operator, a trusted group, or
     approved by whom and when); a column per door (collab, member web, lab links) with its state; last seen; and
     Disable / Revoke. The list is filterable, and a row opens the person's detail: their evidence, every door, and a
     history of decisions.
   - **"Keys & machines"**: the API keys with their roles, the tailnet devices, and the fabric-trust machines.
6. **Disable and Revoke.**
   - **Disable** is a reversible pause. The person can no longer sign in at any door, and live sessions end within a
     minute. Artifacts, history and approval are kept. Enable restores the person exactly as they were.
   - **Revoke** is removal. It does everything Disable does, also revokes every share link the person created, and
     drops their approval. Coming back means asking again through the queue. Their artifacts stay for the operator to
     keep or purge; nothing is deleted automatically.
   - Both apply to trusted-group members too. A revoked or disabled person stays blocked on this app even while they
     remain in `Managers` or another trusted group.
7. **The operator is told when someone is waiting.** A request must not sit unseen for weeks again.
8. **Go-live grandfathers everyone.** Everyone with access on the day of the switch is approved. That includes
   anyone waiting today (the operator said "accept them"). The one exception is a person the operator explicitly
   removed: they stay removed and are flagged as a mismatch. The
   Access page lists everyone approved by the switch and every trusted-group member with the assistant's evidence, for
   one review pass. Nothing is revoked automatically.

## Warnings the page raises (initial set)

- The Cognito pool's sign-up and MFA settings, and how many accounts it has, when they widen who can ask.
- A trusted group contains an account that looks like a test or placeholder, for example a `test@...` address.
- A person is removed or disabled at one door but still admitted at another, for example removed from collab but still
  in a trusted group.
- A request has waited longer than a threshold. The builder chooses the threshold; a few days is the spirit.
- The roster data is stale, because `collab-sync` has not refreshed `members.json` recently.
- An unrecognised device is on the tailnet, for example a device with a generic name.

## Non-goals

- The assistant approving or denying anyone by itself, under any confidence.
- Managing Cognito: creating accounts, editing groups, changing MFA or self-signup. The page shows these facts and
  warns. Changing them stays in AWS. (Disable/Revoke act on this app's registry, not on the Cognito account, which
  other apps share.)
- Reading the operator's mail, Slack or other private sources for evidence. Only the notebook and GitHub.
- Phone or tablet layouts. The herdr dashboard is desktop-only.
- Changing how agents (API keys, fabric machines) authenticate. The page shows them; this design does not change
  them.

## Anti-goals (would make this a failure even if it works)

- Anyone the operator never approved, outside the three trusted groups, using any door.
- A revoke or disable that a trusted-group member undoes just by signing in again.
- An assistant recommendation that looks like a decision, so the operator rubber-stamps it. The recommendation must
  show its evidence, or say plainly that there is none.
- Grandfathering or a code change that silently locks out someone who has access today.

## Constraints and existing pieces

- **Bender deployment.** This is the herdr-engineering control plane: `herdr-cp-web`, `herdr-collab-public`,
  `herdr-cp-worker`, `collab-edge` and `share-public`, deployed by `deploy/control-plane/deploy.sh` from the central
  fleet config.
- **Existing approval machinery** in `herdr_engineering/control_plane/collab.py`:
  - `ApprovalPolicy` with `auto_groups` and `approver_groups`.
  - User statuses `pending`, `approved`, `denied`, `disabled` and `kicked`, kept as events in the collab log.
  - `list_users` and the admin user routes.
  - The fleet config's `collab.open_signup: true` and `collab.approver_groups: [Administrators, Managers]`.
  - Today `approver_groups` both auto-approves and grants the right to approve others. Under this design only the
    operator (and the operator's own decisions via the page) approves. Trusted groups are auto-approved but do **not**
    get to approve others.
- **Member web gating** is `control_plane.collab.members.group` (`local.dev`), checked against `members.json` written
  by `deploy/control-plane/collab-sync.sh` (usernames plus a `disabled` list, from the operator's AWS credentials). It
  must start consulting the approval registry.
- **Lab share links** carry `allow_emails` and `allow_groups` (`artifact_shares`), authorised by
  `share_lab.authorise`. An allow-listed recipient who is not yet approved is **blocked until the operator approves
  them** (the operator's decision, 2026-11-25). Their attempt lands in the queue as a request "invited by <link
  creator> via <artifact>", and the landing page says the request is with the operator. The invitation counts as
  evidence, not as approval. After approval, the link's own allow-list and expiry still apply.
- **Operator dashboard.** There is already a Members panel (`packages/artifact-members-panel.js`). It is
  operator-only and shows member artifact usage and links. The Access page sits beside it or absorbs it; the builder
  decides.
- **Identity.** Cognito access tokens carry the username (`sub`), not the email. `collab-sync.sh` already lists group
  members, and can also record email, name and the enabled flag for the roster the page shows.
- **GitHub access.** The deployment already has a GitHub App configured. Linking a
  GitHub account to a requester is the weak spot:
  - Match on commit email addresses and public profile emails.
  - Where those fail, the request offers an optional "your GitHub username" field, and the assistant checks that the
    account really is active in the operator's repos.
- **Repository rules** for herdr-engineering:
  - TDD, with real dependencies and no mocks.
  - The `Opus agent review` status on the exact head.
  - Woodpecker CI (`structural-gates`, `artifact-handoff`, `unit-gates`).
  - Never print secrets. The page shows emails and names to the operator only, never to members or the public
    listeners.

## Decided by the operator

| Decision | Answer |
|---|---|
| Who may use the app | Approved by the operator; trusted groups excepted |
| Trusted (auto-approved) | `local.dev`, `Administrators`, `Managers` |
| Doors covered | Collab / MCP, member web, lab share links |
| Assistant's authority | Never alone: it recommends, the operator decides |
| Approval criteria | "Part of my team or a close associate", taught by the operator over time |
| Evidence sources | The operator's notes, plus GitHub collaboration on their repos |
| Go-live | Accept everyone who has access now |
| Page layout | One page: warnings, queue, everyone, keys & machines (mockup A) |
| Disable vs Revoke | As described in goal 6 |
| Unapproved lab-link recipient | Blocked until approved |

## Calls made by the designer (check these)

These were settled without asking the operator. Each is the designer's call, not something the operator agreed to.

1. **Identity key.** The registry is keyed on the Cognito username (`sub`). Email and name are stored alongside for
   display and matching. All three doors already sign people in through the same Cognito pool; lab-link recipients
   use the same hosted sign-in, with `share_public`'s `CognitoAuthenticator`. Two Cognito accounts are two people
   until the operator says otherwise, for example an institutional and a personal account. The page
   may suggest that two accounts belong to the same person, but never merges them.
2. **Who "the operator" is.** The single identity `control_plane.collab.operator_user`, already in the fleet config.
   - Only the operator approves, denies, disables, revokes or edits the notebook, through the Access page or the
     existing admin routes.
   - Trusted groups lose the right to approve others. They keep their auto-approval.
   - There is no other approver. Break-glass is an edit to the fleet config on Bender, which is already
     operator-only.
3. **Enforcement.** Every door checks the registry on every request, with a cache of at most 60 seconds per process.
   That is how "sessions end within a minute" holds, and how a revoked trusted-group member stays out despite their
   group.
   - `members.json` stays the source of group membership, but no longer decides access on its own. The registry wins.
   - The registry lives where all doors can read it: the shared control-plane Postgres, or the collab log read
     through the existing collab service.
4. **What go-live grandfathers.** Every collab user with status `approved` or `pending` today, every current member
   of `local.dev`, and the operator.
   - Users who are `kicked`, `denied` or `disabled` stay that way. Today that is one account.
   - Lab-link recipients: none. No lab link is live today.
   - The migration first prints a dry-run report listing exactly who it will approve, for the operator to see.
5. **Revoke tombstone.** A revoke holds until the operator approves the person again through the queue. Being
   re-added to a Cognito group does not clear it.
6. **The assistant's model and the notebook.** The assistant runs only on the lab's own gateway on Bender. Requester
   data never goes to an outside API. There is one notebook, because there is one operator.
7. **GitHub reach.** The first build step checks what the installed GitHub App can actually read: both orgs,
   private repos, commit emails, reviews, issues and org membership. Anything missing is reported to the operator as
   a needed permission change. Until then, GitHub evidence shows as "not available", never as "no activity".

## Left to the builder

- Where the registry lives. It can extend the collab user registry or be a new store. It must be durable, auditable
  (who decided what, when, and why) and readable by all three doors.
- How the assistant runs: which model through the existing gateway, and when (on request arrival, re-run on demand).
  It must run within the existing deployment.
- The notebook's storage and editing UI, and how the operator teaches it: chat with the existing dashboard
  assistant, a note on approve/deny, or both.
- The notification channel for "someone is waiting".
- Whether the Access page replaces or sits beside the existing Members panel.
- Exact warning thresholds, column details, filtering and the per-person detail view.
- The rollout order across the three doors, as long as the anti-goals hold at every step.
