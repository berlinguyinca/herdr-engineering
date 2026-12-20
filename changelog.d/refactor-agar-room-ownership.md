### Remove: retire Herdr A2A and move room conversations to AGAR

- Herdr stops advertising the agent card and accepting A2A calls or MCP room posts.
- New server processes default to read-only chat history. Existing permissions, artifacts and task workflows remain available.
- Operators with REST bridges can temporarily enable `control_plane.collab.legacy_chat` while moving clients. See [migration steps](docs/operations/agar-migration.md).
