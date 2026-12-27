### Added: messages, files and plain text in the terminal gateway

Approved devices can send an agent a message without taking its pane over (`POST /v1/panes/{pane}/message`) and store a file
for it (`POST /v1/files`). Every allowed device can read a pane as plain text to copy from it (`GET /v1/panes/{pane}/text`).
A watched pane is shown whole also when Herdr's window is on another computer, where Herdr reports a smaller size.
