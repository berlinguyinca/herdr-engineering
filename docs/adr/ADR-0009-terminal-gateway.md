# ADR-0009 — A per-host terminal gateway on unmodified Herdr

**Status:** Proposed 2026-12-25. Merging the PR that adds this file accepts it.

## Context

The operator wants to see and use every agent's terminal from an iPhone, an iPad and the dashboard. Today the dashboard
only shows an attach command to copy (`docs/operations/terminal-attach.md`). Herdr must not be forked
(`HERDR_COMPATIBILITY.md`), which rules out HerdrUp, whose app needs its own Herdr fork. The official Herdr mobile app
says it does not show agents started in the Herdr TUI, which is where ours run.

Measured on the pinned Herdr 0.9.1:

| Fact | Consequence |
|---|---|
| `herdr terminal session observe\|control` streams ANSI frames as NDJSON and accepts input, resize, scroll and mouse on stdin | A live terminal needs no fork and no PTY of our own |
| Observing at 60x20 left a 173x49 desktop pane unchanged | Watching is harmless, so it is the default |
| Controlling at 60x20 resized that pane to 60x20 for everyone; it returned to 173x49 on release and when the controller was killed | Typing is a separate, explicit mode, and a lost phone cannot leave the desktop shrunk |
| A second controller is refused unless it passes `--takeover` | Taking over is explicit; the previous controller is told |

## Decision

1. Each host may run `herdr-eng terminal-gateway serve`, a small process that translates those two Herdr commands to a
   WebSocket. It is off by default. An explicit terminal-gateway install or setup configures and starts its user service.
2. This narrows an earlier rule. "The server must never spawn a terminal itself" still holds for the control plane. The
   gateway puts live input to panes on the tailnet and, for devices that may type, also creates and closes workspaces,
   tabs and panes and starts one of four named agents in a new one (amended 2026-12-26, so that the app can arrange
   panes as Herdr does). Such a device can already run anything in a pane, so this adds no authority. The client sends
   IDs, a label and fixed choices. For `POST /v1/launch` the client also echoes the source pane's working directory.
   The gateway verifies that directory against the live pane. Only the operator configures agent arguments and
   approved worktree roots. An explicit new-worktree launch creates a feature branch and sibling directory with
   gateway-generated names. The original focus stays put. The gateway records each change before asking Herdr
   and refuses the change if the audit record cannot be written.
3. Access is the caller's tailnet identity, denied by default: a listed login may watch; typing also needs that
   login's device on a second list. There are no tokens to store on a phone. Open streams are re-checked, so revoking a
   device ends them.
4. It listens on a tailnet address only. Requests from unlisted browser origins and host names are refused.
5. Each open and close is recorded with login, device, pane, mode and number of bytes typed, never the content. No
   record, no terminal. Each change is recorded with its ids and outcome, not its label.
6. The overview adds what the harnesses' own session records say (model, provider, last write, Claude's subagents).
   It sends each pane's working directory, label and terminal title and each subagent's description; the last two can
   summarise a prompt. It sends no path of a session record. Which pane started which is reported as unknown: nothing records it.

7. A gateway serves its own host. One exception (added 2026-12-27): with `ssh_host` it serves the Herdr of a host whose
   firewall admits SSH but not the gateway. This is no general relay: it needs an SSH login that the neighbour already has,
   so whoever takes over the neighbour's account gains nothing new, and one such gateway serves one host.
8. A device that may type can also send an agent a message in one step, without taking the pane over, and store a file on the
   host for an agent to read (added 2026-12-27, for the iPad app). It names the file; the gateway chooses the folder, strips
   the name and never opens the file. Both are recorded with their size, never their content or name. Such a device could
   already do both by typing. Every device that may watch can read a pane as text.

9. For the person holding the device (added 2026-12-27, for the iPad app):
   - Any device that may watch can read a pane's **conversation** as text. This is content of the session records leaving
     the machine: what a person wrote and what the agent said, on request, for one pane. Thinking, tool calls and results,
     injected context and subagents are left out. A watcher could already read the pane.
   - A device that may type can **tunnel** to a port on the loopback of the agents' computer, so that `localhost` pages open
     on the device. It can already run anything there, so this gives nobody new power; a watching device gets nothing, and no
     web page may open one. Ports and devices are recorded, contents never.
   - **Sounds and texts** that agents hand to `herdr-eng device` go to one connected device, whichever was last in use. The
     text and the sound leave the machine; only kind and size are recorded.

10. Setting it up is one command, and typing is only ever given by name (added 2026-12-27). `setup` installs watch-only
    and asks which of the person's own phones and tablets may type, default none; without a terminal it changes nothing
    unless `--yes`, which gives nobody typing. `allow` and `disallow` change the typing list and nothing else, and keep
    `install`'s guard on edited files. Run again, `setup` neither adds nor drops a device.
11. On a Mac without tailscaled's socket, identity comes from the command line of the Tailscale app (added 2026-12-27), run
    from one fixed path that others cannot write, with a fixed environment. Whatever is not the expected answer denies.
    A configured socket or an existing one is never replaced by it. The risk it adds: the app's program, instead of a
    root-owned socket, now says who is calling, so whoever can replace that program (an administrator of the Mac, or this
    account) can name any caller; both can already take over this account.

## Alternatives

- **SSH from the app to each host:** no new service, but the phone holds a key with full shell access, and the dashboard
  gains nothing.
- **Streaming through the control plane:** one address, but every keystroke then depends on it, and one compromise
  reaches every host.
- **herdr-mobile-relay:** works with stock Herdr, but is AGPL and knows nothing about AGAR or the fabric.

## Consequences

- An approved device can run anything the Herdr user can. Treat `control_nodes` like `authorized_keys`, and keep the
  device's passcode and tailnet key expiry on.
- Identity is per device, not per app: any app on an approved iPad can reach the gateway.
- Connections from the host itself are refused: tailscaled reports the host's owner for them, so a local reverse proxy
  would lend that identity to everybody. TLS therefore ends at the gateway.
- `terminal session` is a Herdr CLI, not a versioned protocol. The tests drive the real binary, so a pin bump shows a
  break.
- Next, as separate PRs: a live terminal in the dashboard, then the iPhone and iPad app in its own repository.
