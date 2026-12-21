# History retention

The control plane reads `control_plane.history_retention_enabled` only at startup. It defaults to false.
**Restart the control plane after enabling or disabling the setting.** Editing the fleet file alone leaves
the running deletion policy unchanged. Stop the sweeping process first if deletion must stop immediately.

Before enabling, verify a current database backup and the affected artifact backups. Run a read-only age
inventory and check the affected counts. Check legal holds and confirm the intended policies. Set the
boolean to true in the control plane section of the fleet configuration and redeploy. Inspect service
health and the sweep logs after restart. To disable, set false, restart and verify the running configuration.
Disabling cannot restore data already removed.

The policy expires in-memory telemetry after 24 hours, resource usage after 30 days and eligible
artifact payloads after 365 days. Resource journal maintenance is bounded per pass. Admission identities
and hashes remain for deduplication. This switch does not delete general operational history or govern
member-deleted blobs on the standalone artifact host.
