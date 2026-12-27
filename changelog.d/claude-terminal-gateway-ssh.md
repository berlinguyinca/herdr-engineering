### Added: terminal gateway for a host that is reachable only over SSH

`terminal_gateway.ssh_host` makes a gateway serve the Herdr of another host, over an SSH login the gateway's host already
has. It is for hosts whose firewall admits SSH but not the gateway; nothing listens or changes there. See
`docs/operations/terminal-gateway.md` and ADR-0009.
