# Legacy Pi mission inspection

HerdR's live mission section is a read-only projection of Pi's owned mission state. It is separate from recorded mission lifecycle events and attention notifications. Collection and browser refreshes do not change recorded missions, append ordinary events, or produce global SSE notifications.

The native host collector queries private local Pi control sockets and requires matching UID, PID, instance, session, and nonce responses. It accepts only runtime-owned mission IDs and snapshot revisions matching the live reply. A missing or changing snapshot appears as updating; old details remain explicitly last known. A missing collector appears stale or disconnected, never as a fabricated mission crash.

`GET /api/v1/mission-activity` returns bounded summaries. `GET /api/v1/missions/pi%3AMSN-ID/activity` returns a worker inspection projection. The mission list places live Pi entries above recorded history and keeps the `pi:` namespace distinct from legacy bare mission IDs. Visible pages poll every five seconds and age labels update locally every second. Navigation and hidden pages stop polling.

Worker inspection includes captured activity, provider/model routes, waits, output and progress ages, bounded redacted tool output, test counts, changed files, and recovery evidence. It excludes private reasoning and arbitrary tool arguments. Collection timestamps and activity timestamps remain separate; a collector heartbeat cannot make an old snapshot current.

## Retirement

Current Pi runtimes no longer publish missions. The web dashboard uses agent sessions, workspace
metadata and repository revisions. Old mission URLs and ingestion remain available to read historical
work and support older producers. Workspace focus and close events are not work outcomes.

After confirming a host has no older Pi session publishing missions, disable the obsolete collector.
On macOS use `launchctl disable gui/$(id -u)/com.herdr.mission-feed` followed by
`launchctl bootout gui/$(id -u)/com.herdr.mission-feed`. Verify it is absent from
`launchctl list`. Keep the installed plist for rollback. Use `launchctl enable` and
`launchctl bootstrap` with that plist if an older runtime must resume.

On Linux use `systemctl --user disable --now` for each installed legacy unit,
`herdr-eng-mission-feed.service` and `herdr-pi-snapshot-feed.service`. Keep the host,
session and service metadata feeds running. Never delete the recorded event streams.
