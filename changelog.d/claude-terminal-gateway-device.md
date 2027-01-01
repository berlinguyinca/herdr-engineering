### Added: links, sound and conversation on the device through the terminal gateway

- `localhost` pages of the agents' computer open on the device (`/v1/tunnel/{port}`, control devices only, also over SSH).
- `herdr-eng device say|play` plays on the device in the person's hand (`/v1/events`), with the `device-sound` skill.
- `GET /v1/panes/{pane}/conversation` gives the agent's conversation as text, and the overview names the fabric domain.
