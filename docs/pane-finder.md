# Pane finder (`herdr-eng panes`)

A searchable list of every Herdr pane on every host you have attached, with a live read-only preview and a plain-English
"what has this pane done" popup. Built for the day you have dozens of agent panes and cannot remember which one does what.

## What it shows

One row per pane: state dot (working, attention, idle, ✓ done, unknown), host, agent, `workspace/tab`, the task (the pane label and the
agent's own one-line terminal title), the working directory and its git branch (local panes only). Rows are sorted needs-attention
and working first, then idle and finished (✓) agents, then plain shells, then unreachable hosts.

Hosts: the local Herdr server (its socket) plus every **enabled** saved machine from `herdr machine list`. The socket API has no
machine-routing parameter, so remote hosts are read through `herdr --machine <label> pane|tab|workspace list` and
`pane read`; hosts are polled in parallel (local every 2 s, remote every 6 s) with a 5 s timeout. A host that cannot be reached
(or needs authentication, which is never prompted for: stdin is `/dev/null`, the child has no controlling terminal) shows one dim
`host unreachable: <reason>` row and never blocks or breaks the list. The finder's own pane and its preview pane are left out.

## Keys and mouse

| Input | Action |
| --- | --- |
| up/down, `j`/`k`, PgUp/PgDn, Home/End, wheel | move the selection (retargets the live preview) |
| click a row, or Enter | open the **summary popup** for that row |
| `g`, or double-click | **jump** to the pane (focus its workspace and tab) |
| right-click a row | context menu: Summary, Jump to pane, Preview, Copy pane id, Copy host/pane |
| `/` | search: case-insensitive, every word must match any shown field or the host; Esc clears |
| `x` (or Esc with no filter) | close the preview |
| `r` | refresh the list now |
| `q` | quit (closes the preview pane it opened) |

In the summary popup: Enter or `g` jumps, `r` refreshes the summary, arrows/PgUp/PgDn/wheel scroll, Esc/`q` or a click outside
closes it. The preview keeps running behind it. A second click inside the popup within 0.4 s of the opening click also jumps
(that is the double-click). A key hint bar sits at the bottom of the finder and of the popup.

## Live preview (read-only)

Selecting a row shows that pane's screen next to the list without touching the agent: the mirror only calls `pane.read`
(visible screen) and never sends input. Two layouts:

* **Docked** (`herdr-eng panes` in a pane): the finder splits its own pane to the right (`pane.split`, `direction: right`,
  `ratio: 0.4`, the share the finder keeps) once, and runs `herdr-eng panes --mirror` there. Selecting another row only rewrites a
  small state file, `~/.local/state/herdr-engineering/pane-finder/<socket-hash>-<finder-pane-id>.json` (the hash of the herdr socket path keeps two herdr sessions on one host apart; the finder passes the exact path to the mirror with `--state-file`) (atomic write; machine, pane id,
  header); the mirror re-reads it every cycle (~0.4 s local, ~1 s remote). `x` or quitting the finder closes the preview pane
  (`pane.close`); if you closed it yourself it is re-created on the next selection.
* **Popup** (`herdr-eng panes --popup`): there is no pane to split, so the preview is drawn inside the popup as a right-hand
  region (needs 100+ columns; narrower popups show the list only). A jump from a popup ends the finder, which closes the popup.

## Summary popup

Enter or a click opens a box over the list: a "Right now" line, what the pane did newest first, where it left off, and blockers.
It reads the last 400 lines of the pane's scrollback (`pane.read` with `source: recent`; remote hosts via
`herdr --machine <m> pane read --source recent --lines 400`), strips escapes, redacts secrets with the control plane's
`redact_text`, keeps only the tail (200 lines / 6000 characters) and asks a **local model** for JSON
(`now`, `events: [{seq, when, what}]`, `left_off`, `blockers`; at most 800 output tokens, 90 s timeout, sent with `X-InferWeave-Priority: interactive`, which the gateway does not honour yet: berlinguyinca/inferweave#3). The finder orders events
newest first by `seq`. The call runs on a background thread ("Summarizing..." shows at once) and results are cached per
(host, pane id), so reopening is instant. When the pane has moved on since, the old summary stays up marked as stale; `r` writes a new one.

Model configuration (environment; nothing is read from other tools' config files):

| Variable | Meaning |
| --- | --- |
| `HERDR_PANES_LLM_URL` | OpenAI-compatible base URL (a local server, or the Tern gateway). Default `https://llm.metabolomics.us/v1` when a key is set |
| `HERDR_PANES_LLM_MODEL` | model id; default `qwen4` on the Tern gateway |
| `HERDR_PANES_LLM_API_KEY` / `HERDR_PANES_LLM_API_KEY_FILE` | bearer key if the endpoint needs one (the file form keeps it out of `ps` and the environment). With neither set, `~/.config/herdr-engineering/llm-api-key` (mode 600), the herdr-wide gateway key, is used if present, and only when talking to the lab gateway (no URL, or the default URL). A key is never sent over plain http except to this machine |

The request goes through `control_plane.agent_summaries.OpenAICompatibleSummaryClient`. With a key it uses that client's
"fabric" routing (bearer token plus the `X-InferWeave-*` headers); without one, a plain direct call. Hosted vendor API hosts
(anthropic.com, openai.com and similar) are refused. With no model configured or reachable the popup says so and shows the last
40 lines of raw output, newest last. It never falls back to a paid model.

## Herdr shortcuts

`herdr-eng panes --install-keys` merges two `[[keys.command]]` entries into `~/.config/herdr/config.toml`: **`prefix+o` opens
the overview**, `herdr-eng panes --popup` as a 90% x 90% popup (session-modal, tab layout untouched), and `prefix+shift+o` opens
the docked pane variant. herdr's defaults bind `prefix+o` to `open_notification_target`; the installer moves that action to
`prefix+alt+o` (or the next free chord) with one line marked `# herdr-eng-panes:managed (moved from prefix+o)`, placed in your
own `[keys]` table if you have one. A chord or action you bound yourself is never taken or moved; then the overview falls back to
`prefix+f`. Everything else lives inside a marked block (`# herdr-eng-panes:managed begin/end`), so it is idempotent, never
edits anything else, writes a timestamped `config.toml.bak-*` first, writes
atomically (a symlinked `config.toml` is followed, the link stays) and runs `herdr server reload-config`. It refuses, writing nothing, when herdr's default bindings cannot be read (`HERDR_BIN_PATH` is honoured), when the file is not valid TOML, or when the marker block is damaged (a begin without its end). `--dry-run` prints the diff only; `--config PATH` edits another file (no
reload). The installed `herdr-eng` must include this command: reinstall the package first (see AGENTS.md, "Installed copy").

## Limits

* **Jump** focuses the workspace and tab (`workspace.focus`, `tab.focus`); herdr has no "focus this pane id" call, so you land on
  that tab's focused pane. For a **remote** pane the tab is focused on the remote server and the attach command
  (`herdr --remote <target>`) is shown and copied to the clipboard (OSC 52): herdr refuses `--remote` inside a herdr pane unless
  `[experimental] allow_nested = true`, and the finder does not turn that on.
* Remote hosts are read-only: only list, `pane read`, and workspace/tab focus are ever sent to them; no split, close or input.
* Branch names are shown for local panes only.
* **Context menu**: herdr's own right-click pane menu is not configurable (only `right_click_passthrough_modifier`) and this repo
  does not fork herdr, so the finder has its own right-click menu. A candidate upstream feature request: user-defined entries in
  the pane context menu (type, label, command with `$HERDR_PANE_ID`).
* **Sidebar "doing now" line**: not done. `pane.report_metadata` only sets display tokens (it has no lifecycle fields), but a line
  per pane would need a model call for every pane, and the pane's own title already is herdr's sidebar text.
* An AI session summary from the control plane's session record is not used: there is no pane-to-session mapping available locally.
