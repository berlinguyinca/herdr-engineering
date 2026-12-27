# Terminal gateway

Live terminals of this host's Herdr panes over a WebSocket, for the dashboard and the planned iPhone and iPad app. Why it
is built this way: [ADR-0009](../adr/ADR-0009-terminal-gateway.md). It is a prototype: no client ships yet, and nothing
installs or starts it unless you run `install`.

## Set up a host

Install the extra (`pip install 'herdr-engineering[terminal-gateway]'` into the `herdr-eng` venv). Then, on Linux with
systemd user services:

```sh
herdr-eng terminal-gateway install --dry-run   # print the config and unit; change nothing
herdr-eng terminal-gateway install             # watch-only; asks before it does anything (--yes skips the question)
```

It asks tailscaled for this host's tailnet IPv4, DNS name and owner login, writes
`~/.config/herdr-engineering/terminal-gateway.yaml` (0600) and the user unit `herdr-eng-terminal-gateway.service`, runs
`check`, enables and starts the service, and prints the address and a `herdr://add?address=...` setup link.

- Watch-only unless you pass `--allow-typing DEVICE` (full tailnet name, repeatable). **That device gets full shell access
  to this host as you.** Running `install` again without it takes typing away.
- `control_nodes`, `users`, `hosts` and `origins` in a `config.yaml` written later do not reach the service, so nothing there can
  allow typing. Its other settings, such as TLS, do.
- It refuses to start beside something that already listens on the port, and fails if the service does not come up.
- It refuses tagged hosts, macOS, and a `config.yaml` that already has a `terminal_gateway` section (it does not merge).
  It will not overwrite a file you edited without `--force`.
- It uses no sudo and changes no linger, Tailscale, firewall or DNS setting. With linger off the service ends when you log
  out; `install` and `status` say so.
- `status` says whether it is configured, running and listening (exit 0 only if all three) and prints the link again.
- `uninstall` stops the service and removes those two files; the audit log stays. Edited files are kept unless `--force`.
- After upgrading `herdr-eng`, restart it: `systemctl --user restart herdr-eng-terminal-gateway`.

### By hand

For a tagged host, more users, TLS or web origins, do not use `install`; add this to
`~/.config/herdr-engineering/config.yaml`. A repository's own config file cannot set it.

```yaml
terminal_gateway:
  bind: 100.64.0.7                          # this host's tailnet IP (`tailscale ip -4`); nothing else is accepted
  users: [alice@example.com]                # tailnet logins that may watch
  control_nodes: [alice-ipad.tail1.ts.net]  # devices of those users that may also type; omit for watch-only
  # port: 29990
  # hosts: [bender.tail1.ts.net]            # names clients use; an IP address always works
  # origins: ["https://dash.example"]       # web pages that may connect
  # tls_cert / tls_key: PEM files           # needed when the page is https; restart after renewal
  # audit_log, max_streams (32), recheck_seconds (30), herdr_session, herdr_bin, tailscaled_socket
```

`herdr-eng terminal-gateway check` prints who may watch and type, and fails if tailscaled cannot be asked.
`herdr-eng terminal-gateway serve` runs it in the foreground. Run both as the user who owns the Herdr server; that user must
be able to read tailscaled's socket.

macOS is untested. It needs the open-source `tailscaled` (socket `/var/run/tailscaled.socket`); the Tailscale app has no such
socket, so a gateway beside it would deny everybody.

Connections from the gateway's own host are refused, because tailscaled would report the host's owner for every local
account and proxy. Test from another device.

## Revoke a device

Run `install` again without its `--allow-typing` (by hand: remove it from `control_nodes` and restart the gateway), or
remove it from the tailnet. A removed device's open terminals
end within `recheck_seconds`. Stopping the gateway ends every open terminal.

## API

| Request | Answer |
|---|---|
| `GET /v1/whoami` | `{user, node, access}`; access is `observe` or `control` |
| `GET /v1/panes` | this host's panes with agent and status |
| `GET /v1/panes/{pane}/terminal` (WebSocket) | query: `mode=observe\|control`, `cols`, `rows`, `takeover=1` |

Server messages: binary frames are raw ANSI bytes for a terminal emulator. Text frames are `{"type":"ready"}`,
`{"type":"size","cols","rows"}` before the first frame of a new size, and `{"type":"closed","reason"}`.
Client messages, `control` only: binary frames are typed bytes. Text frames are `resize` (`cols`, `rows`), `scroll`
(`direction`, `lines`), `mouse` (`action`, `button`, `column`, `row`) and `release`. Close code 4403
means access was revoked, 1001 that the gateway is stopping, and 1009 that a message was over 1 MiB: split larger pastes.

## Know before you type

- `control` resizes the pane for everyone until it is released or disconnected. `observe` does not.
- One controller at a time; `takeover=1` replaces the other one.
- Watchers cannot scroll back.

The audit log is `~/.local/share/herdr-engineering/state/terminal-gateway.jsonl` (0600). It never contains what was
typed. It is not rotated yet.
