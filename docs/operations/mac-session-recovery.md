# Recover HerdR sessions at Mac login

HerdR owns the workspace layout, pane positions and native resume commands. Keep its official agent integrations enabled.
Set `resume_agents_on_restore = true` under `[session]` in `~/.config/herdr/config.toml`. Check with `herdr config check`.

On a Mac with Python 3.11 or later and `~/.local/bin/herdr`, run the following in the checkout as the desktop user.

```sh
python3 scripts/mac_session_recovery.py check
python3 scripts/mac_session_recovery.py install
for job in login audit; do
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.herdr.session-recovery.$job.plist"
done
```

The login job starts the default server once if a saved session exists and the server is down. Attach with `herdr`.
The audit job runs every minute. It reads local Codex logs and thread metadata only for Codex panes without an ID.
It requires one live foreground process and a single matching primary thread with a matching directory and transcript header.
It does not launch agents, submit prompts or select conversations by recency. Missing directories must be restored at the original paths.
The audit supports Codex's `logs_2.sqlite` and `state_5.sqlite` schemas. Run `check` to count missing and verifiable IDs without changing a pane.
A nonzero audit exit means some IDs could not be confirmed or the native API failed.

The installer refuses to overwrite different files. To disable the jobs, move the two plists out of LaunchAgents and boot out
the audit job with `launchctl bootout "gui/$(id -u)/com.herdr.session-recovery.audit"`. If the login job owns the running
server, let it finish at logout. Booting it out while in use would stop that server.
