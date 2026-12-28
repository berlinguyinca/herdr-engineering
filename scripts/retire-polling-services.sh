#!/usr/bin/env bash
# Retire the host-side GitHub polling services (Issue #1093).
#
# These services acted as the operator's GitHub user and shared its 5,000 REST calls/hour,
# which the fleet exceeded (measured 2026-12-10 on bender: 886 REST calls in 9 minutes).
# They are replaced by: local Opus review before push (`herdr-eng ship`), Woodpecker as the
# only CI, GitHub native auto-merge, and CI deploy. No always-on reviewer, no merge daemon,
# no update timers.
#
# Units retired (systemd user, Linux):
#   herdr-always-on-review.timer/.service  (Opus agent review polling)
#   herdr-ai-review.timer/.service         (Independent AI review polling)
#   herdr-eng-fleet-update.timer/.service  (unattended fleet update polling)
#   autospec-fleet-sync.timer/.service     (autospec fleet sync polling)
#
# Usage:
#   scripts/retire-polling-services.sh [status|retire] [--dry-run]
#
# Options:
#   --dry-run    print what would be retired, retire nothing
#
# The script is idempotent: retiring an already-retired unit is a no-op.
set -euo pipefail

ACTION="status"
DRY=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    status|retire) ACTION="$1" ;;
    --dry-run) DRY=1 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

# Units to retire (timer + service pairs). The service names are derived from the timer names.
TIMERS=(
  "herdr-always-on-review"
  "herdr-ai-review"
  "herdr-eng-fleet-update"
  "autospec-fleet-sync"
)

retired=0
remaining=0

for timer in "${TIMERS[@]}"; do
  service="${timer}.service"
  timer_unit="${timer}.timer"

  # Check if the timer is loaded (installed and enabled)
  if systemctl --user is-enabled --quiet "$timer_unit" 2>/dev/null; then
    if [ "$DRY" = "1" ]; then
      echo "would retire: $timer_unit (+ $service)"
      retired=$((retired + 1))
    else
      echo "retiring: $timer_unit"
      systemctl --user disable --now "$timer_unit" 2>/dev/null || true
      # Also disable the service if it's still loaded
      if systemctl --user is-enabled --quiet "$service" 2>/dev/null; then
        systemctl --user disable --now "$service" 2>/dev/null || true
      fi
      retired=$((retired + 1))
    fi
  elif [ "$ACTION" = "status" ]; then
    echo "not installed: $timer_unit"
  fi
done

# Check for any remaining polling-related timers
echo ""
echo "Remaining polling-related timers:"
if systemctl --user list-timers --all --no-pager 2>/dev/null | grep -iE "review|automerge|autospec|fleet" | grep -v "^$"; then
  remaining=1
else
  echo "  (none)"
fi

if [ "$ACTION" = "status" ]; then
  exit 0
fi

if [ "$DRY" = "1" ]; then
  echo ""
  echo "Dry run: $retired unit(s) would be retired."
  exit 0
fi

echo ""
echo "Retired $retired polling service unit(s)."
if [ "$remaining" = "1" ]; then
  echo "WARNING: some polling-related timers may still be present (see above)."
  exit 1
fi
exit 0