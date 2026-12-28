# Connecting native clients and outside agents

Backend findings for the [native client audit](https://github.com/berlinguyinca/herdr-ios/issues/23).
The deployed version can differ by machine. This review distinguishes the
[merged dashboard](https://github.com/berlinguyinca/herdr-engineering/tree/a6c7c14b2)
from the [terminal gateway draft](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway.py#L373-L388).
The proposals below do not grant access or change the current protocol.

## Outside agents over MCP (#1232)

**Defer a public endpoint. Build a small private adapter after the gateway contract stabilizes.**

The merged dashboard sends session messages and returns terminal attach commands for the client to run
in [api.py](https://github.com/berlinguyinca/herdr-engineering/blob/a6c7c14b2/herdr_engineering/control_plane/api.py#L4634-L4660).
The [collaboration MCP endpoint](https://github.com/berlinguyinca/herdr-engineering/blob/a6c7c14b2/herdr_engineering/control_plane/collab_mcp.py#L1-L12)
serves rooms. The memory wrapper serves recall and storage. The
[artifact host](https://github.com/berlinguyinca/herdr-engineering/blob/a6c7c14b2/herdr_artifact_host/mcp.py#L1-L16)
offers artifact tools to authenticated clients. None of these endpoints gives
outside agents general terminal control.

The draft lists panes and workspaces, serves text, conversations and terminal streams,
and accepts messages and answers. It can start an agent when creating a workspace,
tab or split. The message route invokes the native CLI. The gateway route table
contains no MCP transport.

Start with four tools. List permitted sessions, read bounded output, request a new
session using an approved agent profile, and submit a message. Reuse the gateway's
identity check and native operations. Require an explicit operator approval bound to
the outside client, target, operation, scope and expiry. A room membership or a device
shared by several processes cannot establish which client asked. Bind every write to
the approved terminal and agent session, recheck them on delivery, and refuse if they
changed. Record the operation ID and outcome without logging terminal text.
Keep shell input, file transfers, approval answers and tunnels out of the adapter.

## Pairing and revocation (#1233)

**Keep address discovery separate from access. Build a device list with explicit revocation first.**

[Dashboard codes](https://github.com/berlinguyinca/herdr-engineering/blob/a6c7c14b2/herdr_engineering/control_plane/app_enrollment.py#L38-L61)
are reusable address lists. Scanning one grants no rights. The draft verifies the
[network peer and account](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway.py#L397-L435)
and rejects local proxy connections. Its [access rules](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway.py#L199-L203)
give approved logins observation access and require a listed device for control.
The [installer](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway_install.py#L424-L448)
warns that control grants full shell access. Removing typing permission leaves
observation available. The gateway restarts on a successful permission change and
[rechecks terminal streams](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway.py#L964-L969).

Show effective permissions and the last verification time per device. Offer distinct
actions to revoke control and to revoke all access. The latter needs a device denial
that overrides account-level observation, invalidates active streams and is enforced
on every request. Bind grants to stable device identity and confirm termination
before reporting success. If pairing should grant access, issue a separate short-lived,
single-use invitation redeemed atomically by the intended authenticated device.
Default to observation and require a new approval for control.

Do not promise “no writes” or “no pushes” while allowing unrestricted shell input,
agent prompts or tunnels. These restrictions require a separately confined execution
environment with filesystem and repository permissions that enforce them.

## Busy sessions (#1234)

**Build a durable Queue action. Offer Steer only for runtimes that explicitly support it.**

The [draft message handler](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway.py#L610-L635)
immediately submits `herdr agent prompt`. It does not wait for an idle signal. A blocked
decision returns 409, a missing target returns 404 and an unconfirmed delivery returns
502. A successful submission says nothing about when a working agent will consume it.
The [conversation reader](https://github.com/berlinguyinca/herdr-engineering/blob/29110ec94/herdr_engineering/terminal_gateway_conversation.py#L91-L97)
can display a Claude queued command. That recording format cannot establish a
gateway-wide delivery guarantee.

The merged [command ledger](https://github.com/berlinguyinca/herdr-engineering/blob/a6c7c14b2/herdr_engineering/control_plane/repo.py#L721-L770)
records submission before dispatch. A repeated operation ID returns its receipt.
[Native dispatch](https://github.com/berlinguyinca/herdr-engineering/blob/a6c7c14b2/herdr_engineering/control_plane/api.py#L1562-L1603)
checks identity, refuses pending launches and rejects an explicit negative readiness signal. Missing readiness does not block dispatch. A queued receipt alone cannot promise delivery
on the next turn. The collaboration steering proposal flow is room-specific.

1. Give Queue a per-session FIFO with an operation ID, cancel action, target
   identity and expiry. Dispatch after the runtime confirms readiness for the next
   turn. Pause on approval requests and cancel on session replacement.
2. Require an explicit mid-turn capability and runtime acknowledgement for Steer.
   Do not turn a rejected steer into keystrokes or silently queue it.
3. In the app show queued, delivered, failed and unconfirmed separately.
   Reconnect by operation ID. Never retry an ambiguous native send automatically.
   Keep answering a decision separate from sending a follow-up.
