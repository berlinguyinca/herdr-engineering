### Add: disk-hygiene job `ai-sync` prunes old ai-sync backup snapshots

- Why: ai-sync writes a config snapshot to `~/.ai-sync-backups` on every pull (about 1 GB a day) and never prunes.
- What users see now: a daily job (04:15, macOS and Linux, default on) removes snapshots older than 7 days and always
  keeps the newest 20 (`disk_hygiene.ai_sync: {enabled, max_age_days, keep}`). `herdr-eng disk-hygiene run --only
  ai-sync --dry-run` previews it. Re-run `scripts/install-disk-hygiene.sh install` to schedule it, and update the
  installed `herdr-eng` before setting the key: an older copy rejects it and disables the destructive jobs.
