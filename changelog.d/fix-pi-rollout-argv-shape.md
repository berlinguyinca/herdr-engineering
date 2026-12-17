### Fixed: pi-rollout restarts live pi panes on herdr 0.9.5

On Linux, `herdr pane process-info` (herdr 0.9.5) reports `argv` (a list) and `name`, not the `argv0` it reports on macOS. pi-rollout read only `argv0`, so every live pi pane was skipped as "foreground process is not pi; nothing typed" and no rollout restarted anything. The foreground process is now normalized once (`foreground_process`), accepting both shapes and comparing the executable's basename.

herdr's installed pi integration reports `agent_session` as the session file (`kind: "path"`, `<timestamp>_<uuid>.jsonl`). pi-rollout accepted only `kind: "id"`, so it depended on finding a new resume hint in the scrollback. When an older hint had scrolled out, the restarted pane was left at a shell. The session id is now taken from the file name's uuid, the same id pi prints in its resume hint.
