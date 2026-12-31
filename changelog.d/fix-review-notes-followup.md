### Fixed: An empty forge host no longer rejects a session event

- A session event with an empty `forge_host` is accepted again and links to CI runs as if the field were absent. A malformed host is still rejected.
- The work center operator guide no longer describes the removed outcome route.
- The watcher issue guide explains what the settled-attempt index is for.
- A supervised watcher action counts as expired only if it was still running and approved at the end of its rolling window. An approval schedule that closes earlier is an interruption.
