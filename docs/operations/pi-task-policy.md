# Pi task policy on a Herdr mission

Use this opt-in report with a trusted Pi checkout, operator-owned files and a Herdr ingest key.
The report is a point-in-time observation. It cannot authorize a tool or approve an amendment.
Anyone with access to the mission story may see these identifiers. Only use nonsecret identifiers.

Set `PI_TASK_DISCIPLINE` to the mode of the session being inspected. The reporting command
reads its own environment. Use the same decision log location as the session. For example,
to publish one report with the default log next to the contract, from the Pi checkout run

```sh
umask 077
node scripts/contract-review.ts panel "$CONTRACT" "$MISSION_ID" > "$PRIVATE_DIR/panel.json" &&
herdr-eng control-plane feed-pi --snapshot "$SNAPSHOT" --discipline-panel "$PRIVATE_DIR/panel.json"
```

Use the raw Pi mission ID, without the Herdr `pi:` prefix. Supply the control plane URL through
host configuration or `--url`. The CLI reads `HERDR_CP_INGEST_KEY` from the environment.
Regenerate the report for each new snapshot. With interval polling, publish updates by atomic
rename. The feed rereads both files. A static report can become stale.

The importer accepts a report up to 64 KiB with exactly one matching mission. It sends at most
five recent denials and five review records. It drops raw commands, evidence, reasons and paths.
The report travels on existing mission events and follows their retention. The latest Pi mission
update replaces the displayed report. A later update without a report clears the display.
Missing or truncated data cannot establish that an action was allowed. Use the trusted Pi logs
for the complete decision history. No contract contents or permissions are synchronized.

A JSON `null` result from Pi means it has no panel for that mission. Sending
it clears the current display. Direct ingest drops invalid panel data while
still processing the mission update. Use the CLI to validate reports before
upload. An invalid report file stops polling with exit code 2.
