# Pi session snapshots

The automatic snapshot publisher is retired. The dashboard uses agent sessions,
workspace metadata and repository revisions. Workspace focus and close events
do not establish project status.

Keep the host, session and service metadata feeds running. Stopping a retired
collector leaves Pi sessions and historical records intact. Before disabling
any legacy collector, confirm that no active producer depends on it and keep
the installed service definition for rollback.
