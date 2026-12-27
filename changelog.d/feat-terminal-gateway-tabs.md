### Added: tabs, panes and an agent overview in the terminal gateway

`GET /v1/overview` lists workspaces, tabs, layouts and panes with each agent's model, provider, last write and Claude
subagents. Devices in `control_nodes` can create workspaces and tabs, split panes, close panes and tabs, and start
claude, codex, pi or opencode in a new pane, without moving the focus of the person at the computer. Each change is
audited. See `docs/operations/terminal-gateway.md` and ADR-0009.
