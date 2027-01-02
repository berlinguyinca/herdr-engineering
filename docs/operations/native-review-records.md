# Native session review metadata

The separately installed terminal gateway's control-only review endpoint can combine a live Git diff with a bounded provider export. Set terminal_gateway.review_records to a private absolute JSON file outside every review_roots checkout. The default is disabled. This is independent of native_report, which supplies schedules or usage totals.

Only enable trusted checkouts. The reader refuses a checkout with a local Git clean or process filter because generating a diff could run a program.

The file contains owner and sessions. Each session record supports the following fields.

- Server-assigned project_id and session_id. Include milestone_id if assigned.
- The exact registered checkout root, branch, session_key and revision that the gateway reports. The session key is a native replacement guard. It is never a provider resume value.
- Optional checkpoints in chronological order, with a unique id, the user-facing message and a unified diff for that turn.
- Optional pull_request with a display status, changes and an array of comment strings.

Only include content approved for the authenticated control owner. Never export credentials or raw provider records. Write as the service user with private permissions. Records with conflicting matches, unsafe paths, malformed data, changed branch, changed session, changed revision or wrong owner stay hidden. The live checkout diff remains readable if the provider export is unavailable.

The gateway cannot infer historical changes from the current checkout. A provider must supply those per-turn observations. No checkpoint is manufactured, and reading provider metadata enables neither restore nor publication. No remote is queried when opening a review, unless the gateway has
`publish_roots`: then GitHub is asked about the branch and its pull request
([publishing](terminal-gateway.md#publish-a-draft-pull-request)).
