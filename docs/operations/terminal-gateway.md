# Terminal gateway

Live terminals of this host's Herdr panes over a WebSocket, with their layout and agents, for the
iPhone and iPad app. Why it
is built this way: [ADR-0009](../adr/ADR-0009-terminal-gateway.md). It is a prototype: nothing
installs or starts it unless you run `install`.

## Set up a host

On the computer whose Herdr you want to reach:

```sh
herdr-eng terminal-gateway setup
```

It checks, one after the other, that Herdr is running, the extra is installed, Tailscale is up, this computer belongs to a
login (not a tag) and the port is free, and names the command for whatever is missing. It shows what it will write, asks,
installs (watch-only), and shows the setup link as text and as a QR code for the iPhone or iPad camera. Then it lists your
own phones and tablets and asks which may type; **such a device has full shell access to this computer as you.** Enter means
none. Run it again whenever you like: an installed gateway keeps its settings, and nothing is changed without a terminal
unless you pass `--yes`, which never lets a device type.

The iPhone or iPad needs Tailscale, signed in with the same login.

### Get herdr-eng

You need Herdr, Tailscale, git and Python 3.12 or newer (the Python of macOS itself is older: `brew install python`).
The package is not on PyPI; install it from a checkout, and keep the checkout, which the command runs from:

```sh
git clone https://github.com/berlinguyinca/herdr-engineering
cd herdr-engineering
python3 -m venv .venv
.venv/bin/pip install -e '.[terminal-gateway]'
mkdir -p ~/.local/bin && ln -s "$PWD/.venv/bin/herdr-eng" ~/.local/bin/herdr-eng   # if ~/.local/bin is on your PATH
herdr-eng terminal-gateway setup
```

This installs only the command. `scripts/install.sh` sets up the whole integration layer (hooks, timers, skills) and is not
needed for the gateway.

### Who may type, later

```sh
herdr-eng terminal-gateway allow alice-ipad      # or the full name, alice-ipad.tail1.ts.net
herdr-eng terminal-gateway disallow alice-ipad
herdr-eng terminal-gateway status --qr           # running? and the link and QR code again
```

Both change only the typing list of the installed config (`--name NAME` for a further gateway), show the resulting list, ask
(`--yes` skips that) and restart a running gateway, which ends its open terminals; a stopped one stays stopped. A short name
must fit exactly one device. `allow` takes only a device Tailscale knows, owned by a login in `users`. Files that were edited
need `--force`; files `install` did not write are left alone.

### Without the questions

`setup` is `install` with checks and questions around it. On Linux with systemd user services or on a Mac:

```sh
herdr-eng terminal-gateway install --dry-run   # print the config and unit; change nothing
herdr-eng terminal-gateway install             # watch-only; asks before it does anything (--yes skips the question)
```

It asks tailscaled for this host's tailnet IPv4, DNS name and owner login, writes
`~/.config/herdr-engineering/terminal-gateway.yaml` (0600) and the user unit `herdr-eng-terminal-gateway.service` (on a Mac the
LaunchAgent `com.herdr-engineering.terminal-gateway`), runs
`check`, enables and starts the service, and prints the address and a `herdr://add?address=...` setup link.

- Watch-only unless you pass `--allow-typing DEVICE` (full tailnet name, repeatable). **That device gets full shell access
  to this host as you.** Running `install` again without it takes typing away; `setup` run again does not.
- `control_nodes`, `users`, `hosts` and `origins` in a `config.yaml` written later do not reach the service, so nothing there can
  allow typing. Its other settings, such as TLS, do.
- It refuses to start beside something that already listens on the port, and fails if the service does not come up.
- It starts again by itself after a crash and after a reboot: on Linux at once if linger is on, on a Mac when you log in.
- It refuses tagged hosts without `--config`, and a `config.yaml` that already has a `terminal_gateway` section (it does not merge).
  It will not overwrite a file you edited without `--force`.
- It uses no sudo and changes no linger, Tailscale, firewall or DNS setting. With linger off the service ends when you log
  out and starts only when you log in; `install` and `status` say so.
- The service keeps the `PATH` of the shell you ran `install` in: the app offers the agents found there. After installing an agent
  somewhere new, run `install` again.
- `status` says whether it is configured, running and listening (exit 0 only if all three) and prints the link again.
- `uninstall` stops the service and removes those two files; the audit log stays. Edited files are kept unless `--force`.
- After upgrading `herdr-eng`, restart it: `systemctl --user restart herdr-eng-terminal-gateway`, on a Mac
  `launchctl kickstart -k gui/$(id -u)/com.herdr-engineering.terminal-gateway`. On a Mac it logs to
  `~/Library/Logs/herdr-eng-terminal-gateway.log`.

### With your own settings

For a tagged host, more users, TLS, web origins or a host over SSH, write a file like this one and run
`herdr-eng terminal-gateway install --config FILE`. The section is copied, so after a change run `install` again. For a
second gateway on the same computer add `--name NAME` (also to `status` and `uninstall`): it gets its own config, service
and audit log.

Without a service, put the section in `~/.config/herdr-engineering/config.yaml` and use `check` and `serve`. A repository's
own config file cannot set it.

```yaml
terminal_gateway:
  bind: 100.64.0.7                          # this host's tailnet IP (`tailscale ip -4`); nothing else is accepted
  users: [alice@example.com]                # tailnet logins that may watch
  control_nodes: [alice-ipad.tail1.ts.net]  # devices of those users that may also type, create and close; omit for watch-only
  # port: 29990
  # hosts: [bender.tail1.ts.net]            # names clients use; an IP address always works
  # origins: ["https://dash.example"]       # web pages that may connect
  # tls_cert / tls_key: PEM files           # needed when the page is https; restart after renewal
  # ssh_host, ssh_python                   # serve another host's Herdr, see below
  # Optional local capabilities, omitted by default
  # native_report: /home/alice/private/report.json
  # native_handover: true
  # review_roots: [/home/alice/code/garden]
  # review_records: /home/alice/private/review.json
  # worktree_roots: [/home/alice/code/garden]
  # launch_profiles:
  #   pi:
  #     approval: ["--no-tools"]            # verify this profile with the installed provider
  # audit_log, max_streams (32), recheck_seconds (30), herdr_session, herdr_bin, tailscaled_socket
```

Use canonical absolute paths for `review_roots` and `worktree_roots`. Resolve any directory symlinks
before configuring them. Checkout review refuses local Git clean and process filters.
A working directory supplied to `/v1/launch` must match the live pane.
Only the gateway chooses the branch and sibling directory for a requested worktree.
See [native project tools](native-project-operations.md) for the complete launch, layout and report contracts
and [reviewed handovers](native-handovers.md) for the separate prepare and dispatch steps.

`herdr-eng terminal-gateway check` prints who may watch and type, and fails if tailscaled cannot be asked.
`herdr-eng terminal-gateway serve` runs it in the foreground. Run both as the user who owns the Herdr server; that user must
be able to read tailscaled's socket (or run the app).

On a Mac it asks the open-source `tailscaled` through its socket (`/var/run/tailscaled.socket`). Where no such socket exists,
it asks the command line of the Tailscale app (App Store or standalone) instead, `whois --json` and `status --json` of
`/Applications/Tailscale.app/Contents/MacOS/Tailscale`: only at that path, only if the program and its bundle are yours or
root's and nobody else can write them. A call that fails, takes over 5 s or answers in another form denies the caller. A
socket left behind by a removed `tailscaled` keeps the app from being asked; remove it. This has been tested against the same
command line in the open-source build and a stand-in, not yet with the app itself; `check` says whether it answers.

Connections from the gateway's own host are refused, because tailscaled would report the host's owner for every local
account and proxy. Test from another device.

## A host whose firewall does not let the gateway in

Run a second gateway on a neighbour that already logs in to that host over SSH, with its own port:

```yaml
terminal_gateway:
  bind: 100.64.0.7                    # the neighbour's tailnet IP
  port: 29991
  hosts: [bender.tail1.ts.net]        # the neighbour's name; clients use bender.tail1.ts.net:29991
  users: [alice@example.com]
  control_nodes: [alice-ipad.tail1.ts.net]
  ssh_host: futurama                  # as in `ssh futurama`
  ssh_python: /home/alice/venv/bin/python   # a Python on that host that has herdr-engineering; default python3
  herdr_bin: /home/alice/.local/bin/herdr   # its path on that host, if a plain `ssh futurama herdr` does not find it
```

```sh
herdr-eng terminal-gateway install --name futurama --config futurama.yaml
```

Nothing listens on the other host and nothing changes there. Access is decided and recorded on the neighbour. The login must
work unattended, with a key that needs no passphrase and a host key that is already known; `check` tries it. The app asks for
the overview every few seconds, so let SSH share a connection for that host (`ControlMaster auto`, `ControlPath`,
`ControlPersist` in `~/.ssh/config`); terminals always use their own. While the neighbour is off, the host cannot be reached.

### Approve from another device

A device that may only watch can ask to type, and a device that may type already allows or declines it in the app. No command
and no restart: the approval counts at once, open terminals stay open, and `disallow` takes it back.

- Only a login in `users` can ask. The device is the one Tailscale names for the connection, never one the client names.
- Only a device that may type can see or answer requests. It could run `allow` on this computer anyway.
- Requests are kept in memory: 10 minutes each, at most 16, none after a restart.
- An approval is written into the config that `install` wrote. If that file was edited, or the gateway serves any other
  config (by hand, or several files), nothing changes: use `allow`, or edit the file.
- The audit log has `typing.allow` and `typing.decline` with the approving device and `device`, the one that asked. Without an
  audit log nothing changes.

## Revoke a device

Run `herdr-eng terminal-gateway disallow DEVICE` (by hand: remove it from `control_nodes` and restart the gateway), or
remove it from the tailnet. A removed device's open terminals
end within `recheck_seconds`. Stopping the gateway ends every open terminal.

## API

| Request | Answer |
|---|---|
| `GET /v1/whoami` | `{user, node, access}`; access is `observe` or `control` |
| `POST /v1/typing-requests` | no body; 202 `{state: "waiting", seconds_left}`, or 200 `{state: "allowed"}` if this device may type already |
| `GET /v1/typing-requests` | `{state, requests}`; `state` is this device's: `allowed`, `waiting`, `declined` or `none`; `requests` (`{node, user, seconds_left}`) is empty without `control` |
| `POST /v1/typing-requests/{node}` | `{allow}`, `control` only; 200 `{state: "allowed"}` or `{state: "declined"}` |
| `GET /v1/panes` | this host's panes with agent and status |
| `GET /v1/panes/{pane}/terminal` (WebSocket) | query: `mode=observe\|control`, `cols`, `rows`, `takeover=1` |
| `GET /v1/overview` | workspaces, tabs, layouts, panes with model, provider, last write and subagents |
| `GET /v1/host` | `{host}`: how this computer is doing, see below |
| `GET /v1/panes/{pane}/text` | `{text}`: the pane as plain text to copy from; the last 2000 lines with `control`, else what is on the screen |
| `POST /v1/panes/{pane}/message` | `{text}`: text and Return for the agent in the pane, up to 64 KB; 409 while the agent waits for a decision |
| `POST /v1/panes/{pane}/answer` | `{screen, keys}` or `{screen, text}`: keys, or a line and Return, for the question the pane shows; 409 if the screen has changed |
| `POST /v1/launch` | Control only. Verify the source pane and requested profile, then start the agent in the chosen layout or new worktree. |
| `POST /v1/project-layout` | Control only. Move the confirmed set of live panes and report how many moves were verified. |
| `GET /v1/schedules`, `GET /v1/usage` | Control only. Read the caller's schedule or account projection from the configured report. |
| `POST /v1/handovers` | Control only. Prepare a proposal for a verified destination without sending it. |
| `GET /v1/handovers/{job}`, `DELETE /v1/handovers/{job}` | Control only. Read job status, cancel preparation or stop tracking an already sent job. |
| `POST /v1/handovers/{job}/dispatch` | Control only. Submit the exact reviewed prompt after explicit confirmation and fresh session checks. |
| `GET /v1/panes/{pane}/review` | `control` only: the checkout of the pane's agent, see [review records](native-review-records.md); with `publish_roots` what publishing would take, with `checkpoint_restore` the messages to restore to, see below |
| `GET /v1/panes/{pane}/review/outcomes/{request_id}` | Control only. Read the scoped result without repeating an interrupted action. |
| `POST /v1/panes/{pane}/review/publish` | `control` only: commit, push and open a draft pull request, see below |
| `POST /v1/files?name=…` | body `application/octet-stream`, up to 25 MB; answers 201 `{path}` |
| `GET /v1/panes/{pane}/conversation?limit=1..100` | the agent's conversation as text, see below |
| `POST /v1/panes/{pane}/review/restore` | `{checkpoint_id, mode, revision}`: restore to before a message, see below |
| `POST /v1/panes/{pane}/review/restore/{operation}/undo` | Only available when the operation advertises undo. The gateway refuses in-place checkout writes. |
| `GET /v1/tunnel/{port}` (WebSocket) | a TCP connection to that port on the loopback of the agents' computer, `control` only |
| `GET /v1/events` (WebSocket) | sounds and texts agents want played on the device |
| `POST /v1/workspaces` | `{from_pane, label, agent}` |
| `POST /v1/tabs` | `{workspace_id, from_pane, label, agent}` |
| `POST /v1/panes/{pane}/split` | `{direction: right\|down, agent}` |
| `DELETE /v1/panes/{pane}`, `DELETE /v1/tabs/{tab}` | `{closed: true}`; 404 if already gone |

Every `POST` and `DELETE` needs `control`, except asking to type, and all but that and `/v1/files` a JSON body
(`Content-Type: application/json`). Errors of the typing requests: 400 the body is not exactly one boolean `allow`; 403 the
device may only watch, has no tailnet name, or a web page (a request with `Origin`) asks; 404 no such request, or it expired;
409 the config cannot be changed here; 415 not JSON; 429 16 devices are waiting; 503 the audit log is not writable. A `POST` that creates answers 201
`{workspace_id, tab_id, pane_id, terminal_id, warning}`. `agent` is `claude`, `codex`, `pi` or `opencode`; if it does not
start (allow up to 40 s) the pane stays and `warning` says so. The new shell starts where `from_pane` or the split pane
is. Nothing moves the focus of the person at the computer, except that closing the focused pane has to. Changes run one
at a time. A web page in `origins` can read the overview but cannot send these changes: there is no CORS preflight.

A message does not resize the pane or take it over, but it does join whatever somebody has half typed there. Its text is an
argument of `herdr`, as with `herdr agent prompt`, so other accounts on that computer could see it for a moment. After a 502
it may have arrived all the same: look before you send it again.

An answer is for what the person saw. `screen` is the non-blank rows from the start of the question to the last non-blank
row of the pane (1 to 300 rows, 64 KB). The pane must still end with them, spacing aside, or nothing is sent. `keys` is 1 to 4
of `up`, `down`, `left`, `right`, `enter`, `esc`, `space`, `tab`, `shift+tab`, `backspace` or one printable ASCII character;
`text` is one line of up to 4096 bytes, and one that starts with `-` is sent with a space before it. Answers to a pane go one
at a time, each until the screen has changed or a second has passed. The audit log has `agent.answer` with the pane and
counts, never contents.

Files go to `~/.local/share/herdr-engineering/terminal-gateway-files/`, readable only by the account that runs Herdr. They are
removed after a week, when the next one is stored. An agent that asks before it reads outside its project asks for these too.

`features` in the overview lists what this gateway can do beyond the first version: `answer`, `conversation`, `events`,
`files`, `message`, `text`, `tunnel`. `typing_requests_v1` says that this gateway can keep an approval.

For control clients, `keyboard_fresh_v1` advertises independent verification after a keyboard grant.
Send `GET /v1/overview` with `X-Herdr-Fresh: keyboard`. The gateway starts a new snapshot even if
an earlier overview is still in flight and echoes the header on success. Overview responses use
`Cache-Control: no-store`. Check the echoed header and the pane, terminal and session identities
before releasing any queued input. A watch-only client receives HTTP 403 for this header.
Ordinary overview reads can still share one snapshot.

`fabric` in the overview is `{domain, aliases}`, or null. It comes from `fabric` in the configuration of the computer the
agents run on ([fabric names](fabric-public-names.md)): `domain` is `acme_domain`, else `url_base` if that is a name;
`aliases` are `url_aliases` and the private CA's domains. A client opens a link to an alias host under `domain` with the same
subdomain, port and path, over https.

In the overview, a value that is not known is null. `parent_pane_id` is always null: nothing records which pane started
which. `subagents` are Claude's only, those written in the last day, at most 20; `active` means not finished and written
in the last five minutes. Session records are looked for under `~/.claude`, `~/.codex`, `~/.pi` and
`~/.local/share/opencode`; a moved config directory is not followed.

For the WebSocket, `{pane}` is a pane id or, better, the `terminal_id` from `/v1/panes`: it stays the same when a pane is
moved. The other routes take the pane id only. Herdr shows a watcher the top left corner that fits its size; leave out `cols` and `rows` to get the whole pane.

Server messages: binary frames are raw ANSI bytes for a terminal emulator. Text frames are `{"type":"ready"}`,
`{"type":"size","cols","rows"}` before the first frame of a new size, and `{"type":"closed","reason"}`; the close frame repeats the reason, cut to 123 bytes.
Client messages, `control` only: binary frames are typed bytes. Text frames are `resize` (`cols`, `rows`), `scroll`
(`direction`, `lines`), `mouse` (`action`, `button`, `column`, `row`) and `release`. Close code 4403
means access was revoked, 1001 that the gateway is stopping, and 1009 that a message was over 1 MiB: split larger pastes.

## localhost on the device

Services that listen only on 127.0.0.1 open on the device through `GET /v1/tunnel/{port}`. One WebSocket is one TCP
connection to 127.0.0.1, then ::1, of the computer the agents run on (with `ssh_host`, of that host). Binary messages are the
bytes in both directions, each at most 1 MiB. `{"type":"eof"}` in a text message says that this side has finished sending;
closing the WebSocket ends both. Only devices that may type get a tunnel (they can run anything there already), and no web
page does: a request with an `Origin` header is refused, listed origins too.

Before the upgrade: 403 watch-only, 400 for a port outside 1-65535 or the gateway's own, 502 when nothing answers, 503 above 64
tunnels. A device that loses its right loses its tunnels (4403). The audit log has `tunnel.open` and `tunnel.close` for the
first and last connection of a device to a port, never contents. A side that does not read holds the other back; a client that
answers no ping for about a minute and a half, for example because it stopped reading, is disconnected.

With `ssh_host` the connections run through `herdr_engineering.terminal_gateway_sessions tunnel` over SSH connections the
gateway shares among tunnels itself (8 on each, kept 60 s when idle, sockets in a private folder under `/tmp`), so a page costs
one login. It changes nothing in your SSH configuration. The other host needs this version of herdr-engineering.

## Sound on the device

An agent runs `herdr-eng device say TEXT` or `herdr-eng device play FILE` on its own computer. The item
goes into `~/.local/share/herdr-engineering/device-outbox` (0700). While a device is connected to `GET /v1/events`, the gateway
watches that folder (over SSH if needed) and sends each item to one device: the one with the latest `here`.

* Server: `{"type":"say","id","text","pane"}`, or `{"type":"play","id","name","format","size","pane"}` and one binary message.
* Client: `{"type":"here"}` when it comes to the front and at most every 10 s while used; `{"type":"done","id"}` once it starts
  to play, or `{"type":"failed","id","error"}`.

The command waits 5 s: exit 0 `played on NAME`, exit 3 nobody listening (the item is withdrawn), exit 2 a bad file or text.
A large sound over a slow link may start after the command has given up. Watch-only devices get sounds too. Two gateways
serving one computer both watch its outbox, and whichever takes an item first sends it to its own device. The audit log has
`device.sound` with the kind and size, never the contents.

## This computer

`GET /v1/host` answers `{"host":{...}}` with `at` (UTC, when it was read), `cores`, `cpu`, `load1`, `load5`, `load15`, `mem`,
`mem_used_b`, `mem_total_b`, `swap`, `disk`, `uptime_s`, `net_rx_bps`, `net_tx_bps`, `mounts`, `gpus`, `agents_running` and
`top` (`cpu` and `mem`: the five processes that use most, with their users; only for devices that may type). What could not be
read is absent. `mounts` leaves out read-only file systems other than `/`, and Apple's helper volumes. It is read only when asked for; a reading younger than 5 s is given again, and the first one after a minute
takes a second longer, because CPU and network are rates. `overview` lists the feature `host_metrics_v1`. With `ssh_host`
the numbers are those of the computer the agents run on, read there over SSH; if `herdr_engineering` there is too old to read
them, the feature is absent. On a Mac the GPU's use is absent, because reading it needs root,
which the gateway never asks for.

## Conversation

`GET /v1/panes/{pane}/conversation?limit=30` answers `{"messages":[{"id","role","text","at"}],"more"}`, oldest first, from the
agent's own session record (claude, codex, pi, opencode): what a person wrote and what the agent said, without thinking, tool
calls and results, injected reminders and wrappers, or subagents. Up to 64 KB a message and 1 MB an answer; of a large record
only the last 16 MB are read. Send `If-None-Match` with the `ETag` to get 304 when nothing changed. A shell, or an agent whose
record Herdr does not name, gets 409.

## Publish a draft pull request

Off by default. It takes the review's checkout list and a second list of the ones that may be published:

```yaml
terminal_gateway:
  review_roots: [/home/alice/code/garden]
  publish_roots: [/home/alice/code/garden]   # each must also be in review_roots; not with ssh_host
```

The computer needs `git`, `gh` signed in (`gh auth status`, as the account that runs the gateway) and a `PATH` that finds
both; the overview then lists `draft_pr_v1`. Naming a checkout here trusts it: its git hooks and git configuration run as
you, as they do when you commit there yourself.

**What is committed** is what `git add -A` would take: staged, unstaged and untracked files that are not ignored. A file
staged and then edited again is committed as it is on disk. The review shows that, together with the commits the branch
already has over `origin`'s default branch. Nothing is fetched: the comparison uses the `origin/HEAD` this checkout knows,
and GitHub must confirm that what it is compared with is on its default branch. The review's `publication` is
`{available, reason, base, files, commits}`, with `commits` as the whole commit messages (at most 200 commits) and `files`
as `{path, state}` (`staged`, `unstaged`, `staged and unstaged`, `untracked`, `committed`). A state goes on with
`, content not shown` (binary, Git LFS pointer, or a file that holds a private key) and `, and earlier versions` (a commit
on the branch holds other content of that file, which is pushed too and not shown); `only in earlier commits` is a file
that is pushed although it is gone or back to what it was. Content is read from git's objects, so `.gitattributes`
(`-diff`, `binary`, textconv) hides nothing, and replace refs are ignored. A file left out of `changes` (binary, private
key, looks like a secret) is named there with the reason; exactly that file is left out, not what a directory of the same
name holds now. The suggested commit message, title and
description are made from the branch and file names alone; no code is sent anywhere to write them. An open draft of the
branch brings its own title and description, and its status, files and comments as `pull_request`. Reading a review writes
git objects for uncommitted files into the checkout, but changes neither its index nor its files.

An open draft's title and description are changed only where the text sent differs from the one the review offered, so
edits made on GitHub stay. A changed field over text that changed on GitHub since the review answers 409; look at the
review again. A description too long or unsafe to send back is offered as a one-line note; leaving the note keeps the text.

The commit is made with a copy of the index, which the hooks see through `GIT_INDEX_FILE`. The real index is replaced only
after the commit, under git's `index.lock`, and only if it still holds what it held. If another program holds the lock or
staged something meanwhile, the index is left as it is: the commit is made, and `git status` then shows the difference.
Continuing a publication that was stopped between the commit and the index brings the index up, if it still is as before.

**Checked twice.** GitHub, `origin` and the draft's text are asked before the commit and again after the commit hooks,
right before `git push`. A change made after that second look is not seen: the time left is that of the `pre-push` hook
(up to 10 minutes; without one, the second or so of the push itself). Afterwards the pull request is read once more, and a
failure then says that the branch was pushed. Likewise the branch and `HEAD` are looked at again right before
`git commit`; a switch while its `pre-commit` or `commit-msg` hooks run still moves the commit to the other branch, where
it stays, unpushed. Publishing is refused while another change is being made through the gateway (a restore among them);
the gateway also refuses restore while publishing.

**The request** is `{mode: "draft", branch, revision, commit_message, title, description}` with the header
`X-Herdr-Session`, plus optionally `request_id` (a UUID), `confirmed: true` and the review's
project ids. It answers 201 `{status: "draft", number, url, branch, commit, request_id, repeated}`. The revision covers
the branch, the commit, every file's content, the base and the repository; anything that changed answers 409. Without
`request_id` the content of the request is its id. With a UUID, an identical completed request answers 200
with the stored result, even after the commit changes the project record's revision. This requires current control,
the original owner, checkout, pane and session, and the same request body. Reusing the UUID for changed content is refused.

**If publication stops partway**, check the receipt first. Wait for an active request. If the outcome is
unknown, inspect the local branch, remote tip and existing draft before deciding whether anything remains
to do. Never automatically repeat a write. To continue an unfinished publication, reopen review in the
original pane and confirm a new request with a fresh UUID. The earlier UUID remains reserved. Only the
original owner in that pane can continue. If the session moved and the original pane is unavailable,
reconcile the branch and draft manually.

**Refused**, with the reason in the answer, in `publication.reason` and in the suggested description:

- a detached HEAD, an unfinished merge, rebase, cherry-pick or bisect, conflicts, changed submodules or nested repositories;
- the default branch, `main`, `master`, `trunk`, `develop`, `production`, `release*`, `gh-pages`, and whatever GitHub
  protects (branch protection or rules that stop a push);
- an `origin` that is not on GitHub, is a fork or archived, has another push address, or that this login cannot push to;
  a branch set to push elsewhere; commits on the remote branch that the checkout lacks;
- files that look like secrets by name (`.env`, keys, key stores, credentials) or content (private keys, common tokens,
  also `.envrc`, and data files (`.yaml`, `.json`, `.env`, `.txt`, ..., or no extension) in a folder named `secrets` or
  `.secrets`, but not code or `.example` files there; also inside binary files and local Git LFS files), in the changes or in any commit that would be pushed; also such a token
  in a file name, the branch name, a commit message, or the message, title or description sent;
- a shallow clone or a checkout with grafts; a base that GitHub does not have on its default branch; a commit object with
  headers or bytes git does not show; a Git LFS file that is not here to be checked; more than 200 commits, or more than
  30 MB of content to check;
- `.herdr/pipeline.yaml` at `mode: on` (that repository publishes through `herdr-eng ship`, run it in the session), and
  an `AGENTS.md` or `CLAUDE.md` that forbids pushing or pull requests or asks for `herdr-eng ship` or `merge-it`, in the
  checkout or on the default branch. This reads sentences, not intent: `@` imports are not followed, and a rule worded
  unusually can be missed or refuse wrongly. A rule about how to push ("never push without running the tests", "do not push
  broken code", "never send push notifications") does not refuse. A symlink that leads out of the checkout is not read;
- an open pull request of the branch that is ready for review, set to auto-merge or into another branch than the default;
- another agent `working` in the same checkout, or a publication, restore or undo of it under way (they exclude each other);
- nothing that differs from the default branch.

The secret check is a filter for the usual mistakes, not a scanner. It does not see a secret that is encoded (base64,
UTF-16, compressed, archived), split over lines, or of a kind it has no pattern for, and it does not refuse a secret that
is already on the default branch. A file or commit name counts as a secret only for content the branch itself pushes, not for what a merge brought from the
default branch. Also not covered: the content of binary files, of earlier versions of files and of Git
LFS files is named but not shown (and the LFS hook uploads where `.lfsconfig` points); commit authors and signatures are
not shown; characters that reorder text (bidirectional controls) can make a shown line read differently; hooks and git
configuration, trusted as said above, can change what is pushed by running their own commands.

Git hooks run for the commit and the push; if the
commit they leave is not exactly what was reviewed, it stays local and is not pushed. Nothing is ever forced, merged or
armed to merge, and the pull request is always a draft. The audit log has `session.publish` with the pane, branch,
revision and request id, and the outcome's status, never the text. What was asked is kept in `publications/` beside the
audit log.

## Restore to before a message

Off by default. It needs `"checkpoint_restore": true` and `"review_roots": ["/absolute/checkout", ...]` in the gateway's
config, a gateway on the computer of the agents (no `ssh_host`), and a device in `control`. The overview then lists
`restore_v1` beside `session_review_v1`. These are conversation checkpoints; they have nothing to do with backups or
recovery of production data.

| Agent | Conversation | Files | Per-message diffs |
|---|---|---|---|
| Claude Code | yes, by a new session file beside the original (checked with 2.1.358) | no, exclusive access unavailable | of its editing tools |
| Codex | yes, by `codex app-server` `thread/fork` with `lastTurnId` (checked with 0.177.4) | no: Codex keeps no file backups | of its own edits |
| pi, opencode, others | no | no | no |

What each agent offers for going back to an earlier message (checked December 2026):

- Claude Code 2.1.358: `--fork-session` copies a whole conversation. `--resume-session-at <message id>` is not in
  `--help` and is ignored without `--print`; `--rewind-files` restores files only, also only with `--print`. In the TUI
  there is `/rewind`. Anthropic's Agent SDK has `fork_session(up_to_message_id=...)`, which the gateway's transform
  follows. The [session docs](https://code.claude.com/docs/en/sessions) call the record format internal and changing
  between versions: run the two `-m integration` tests `tests/test_session_checkpoint_*_e2e.py` after an agent update.
- Codex 0.177.4: `codex fork` and `codex resume` take no message; `codex app-server` has `thread/fork` with
  `lastTurnId`, and `thread/revert`, which rewrites the thread and is not used here.
- pi 1.10.0: `--fork` copies a whole session; `/fork` in the TUI and the RPC command `fork` (`entryId`) start one from
  an earlier message. No command line option does. Its JSONL tree is documented. Not implemented.
- opencode 1.18.23: `--fork` copies a whole session; its server API documents a fork at a message. Not implemented.

Where restore is configured, `GET /v1/panes/{pane}/review` adds (else none of these keys):

```json
{"restore": {"available": true, "modes": ["conversation"], "note": "..."},
 "checkpoints": [{"id": "<message>.<state>", "message": "what was typed", "diff": "diff --git a/x b/x ..."}],
 "operations": [{"id": "24 hex", "at": 1798760000.0, "mode": "conversation", "status": "done", "undo_available": false}]}
```

or `{"restore": {"available": false, "reason": "..."}, "operations": [...]}`. `modes` without files comes with
`files_reason`. At most the newest 200 messages are listed; a diff is cut at 60,000 characters and all of them at 1.2
million. Checkpoints a `review_records` provider supplied stay when this gateway has none of its own; they cannot be
restored here.

`POST .../review/restore` takes `{"checkpoint_id", "mode": "conversation", "request_id": "<UUID>", "revision"}` (the
app's `project_id`, `milestone_id` and `session_id` are checked when supplied) with `X-Herdr-Session: <session_key>`. It
answers 201 `{"operation", "mode", "pane_id", "terminal_id", "tab_id", "workspace_id", "restored_files", "skipped_files",
"overwritten_edits"}`, plus `warning` when the restore happened but its journal entry could not be written afterwards.
The earlier conversation runs in a **new tab** of the same workspace (`claude --resume`, `codex resume`, or a fresh agent
before the first message), with the agent's default permissions. The original pane, its record and the branch, index and
stash of the checkout are not changed.
The gateway refuses in-place file restore and undo because another editor can change a file
between validation and replacement. The review explains this in `files_reason`. The gateway
keeps earlier journal records and saved files intact for manual reconciliation. It also refuses
a changed checkout, a different conversation, an active agent or a repeated restore.

A separate Git worktree alone cannot isolate the restored agent. In a disposable
checkout with Claude Code 2.1.358, the CLI resumed in a second worktree but its
transcript retained the source working directory and original absolute filenames.
The agent ran as the same user with write access to the original checkout. Both trees
shared Git metadata. The new worktree also omitted local edits and untracked files.
Resuming an agent inside a restored checkout would require a provider that can resume
against its new paths, and an enforced write boundary protecting the source checkout
and Git metadata. The existing worktree launcher provides no such boundary.

### Recover historical files separately

Set `terminal_gateway.checkpoint_file_snapshots: true` together with `checkpoint_restore: true`.
Both default to off. Keep the audit directory outside every reviewed checkout. The gateway
advertises `file_snapshot_v1` to control clients. Claude Code checkpoints with recoverable
file backups include a `snapshot` preview. Its `files` array names files with historical
content, `absent` lists paths that did not exist before the turn, and `skipped_files`
maps excluded paths to reasons. A review with at least one preview offers `file_snapshot`
in `restore.modes`. Codex remains conversation only.

After confirmation, send the same restore request with `mode` set to `file_snapshot`,
`confirmed` set to true and a new UUID in `request_id`. The checkpoint ID binds the
preview and backup contents. Changes to the reviewed checkout or that preview invalidate
the request. The gateway starts no agent and opens no tab. It writes only the selected
historical files into a new private directory beside the gateway journal on the host.
The original checkout stays untouched. No Git metadata or unrelated files are copied.
A snapshot can cover at most 256 paths and 30 MB of content. Individual files are limited
to 5 MiB. The gateway excludes ignored, linked and sensitive paths and checks known
secret patterns. Treat exported files as private, since these checks cannot identify every secret.

The 201 response includes `operation`, `mode`, `snapshot_path`, `restored_files`,
`absent_files`, `skipped_files` and an empty `overwritten_edits` list. Subsequent reviews
include the path and `undo_available` for intact snapshots. To archive one, send
`POST .../review/restore/{operation}/undo` with JSON `{}`, `X-Herdr-Session` and
a fresh UUID in `X-Herdr-Request-ID`. Edited snapshots are refused. Undo moves the
private folder into the operation's `archive/files` directory. The response gives the
new host path in `snapshot_path`. The operation remains visible as `archived`. Its
files are still available for manual recovery. No request deletes an archive.

An interrupted undo can resume with an empty, private archive directory owned by the
service user. If the move finished before the journal update, review recognizes the
archive by its original manifest and never moves it again. A changed archive or an
occupied destination prevents another move. The host filesystem must support atomic
no-replace renames (Linux or macOS).

## Recovering an interrupted review action

A gateway advertising `review_outcomes_v1` accepts a fresh UUID in the `request_id` field
of a restore or publish request, or the `X-Herdr-Request-ID` header for undo.
Keep the receipt until the operation is resolved. After interruption, read
`GET /v1/panes/{pane}/review/outcomes/{request_id}` with the original `X-Herdr-Session`.
This read requires control access and rejects browser origins. It never starts or resumes a write.

The response echoes `request_id` and `session_key`. A known receipt includes `action`
(`restore`, `publish` or `undo`). The `state` field is one of the following.

- `completed` includes the original successful response in `result`.
- `refused` includes an `error`. Inspect the checkout for any local changes before another attempt.
- `pending` means a worker holds the exclusive receipt lock. Recheck later.
- `unknown` means no receipt exists in this scope or no active worker holds an
  unfinished receipt. The latter includes a stopped gateway or ambiguous server error.
  Check local and remote state manually. A previously reserved UUID remains blocked.

Never infer that an unknown or pending operation is safe to repeat. Inspect the checkout,
gateway journal and remote if an interruption leaves a receipt unresolved. A pending UUID
cannot start another write. An identical completed request replays its result without a write.
Receipts are stored beside the audit log under `review-outcomes/` with private permissions.
Request text is represented by a digest and is excluded from the lookup response.

## Know before you type

- `control` resizes the pane for everyone until it is released or disconnected. `observe` does not.
- One controller at a time; `takeover=1` replaces the other one.
- Watchers cannot scroll back.

The audit log is `~/.local/share/herdr-engineering/state/terminal-gateway.jsonl` (0600). It never contains what was
typed, or labels. It is not rotated yet.

### Incomplete historical snapshots

If storage runs out or another file operation fails, the failed operation can retain partial private files. The owner can find their folder under **Earlier restores of this checkout**. Treat that folder as incomplete. It cannot be archived by the app. Inspect the failed operation and reclaim its partial files on the host before another attempt. No files in the active checkout are changed.

### Native workspace inspection

A local gateway can enable read-only workspace inspection for its authorized control clients. List trusted canonical checkout paths in `terminal_gateway.workspace_roots`, each also present in `review_roots`. The default is empty. Enabling this shares tracked working copies, recent commit subjects and private cached summary reports associated with current panes with **all control clients of this gateway**. Only opt in when each of those clients may read the entire project and its session reports. Name-based credential exclusions cannot detect sensitive content in arbitrary files.

When the overview advertises `workspace_inspect_v1`, request `GET /v1/panes/{pane}/workspace` with the current opaque session key in `X-Herdr-Session`. Pass an optional relative `path` from the response to read a text preview. The first 2,000 indexed names are considered. A preview must be a regular, singly linked UTF-8 file owned by the gateway user, at most 256 KiB. Reports require an ID-backed session and a local cached Markdown report. Missing summaries never trigger inference. A changed identity requires a fresh overview.
