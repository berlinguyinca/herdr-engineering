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

ACTION=""
DRY=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    status|retire)
      if [[ -n "$ACTION" ]]; then
        echo "Supply only one action, status or retire." >&2
        exit 2
      fi
      ACTION="$1" ;;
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

# Status is the default. Never reach a modifying command from an inspection.
units=()
for timer in "${TIMERS[@]}"; do
  units+=("$timer.timer" "$timer.service")
done
offline_mode() {
  local value="${SYSTEMD_OFFLINE:-}"
  case "${value,,}" in
    ""|0|no|false|off|n|f) return 1 ;;
    *) return 0 ;;
  esac
}
inventory=""
if ! command -v systemctl >/dev/null || ! inventory="$(systemctl --user list-unit-files --no-pager --no-legend "${units[@]}")"; then
  if [[ "$DRY" == 1 ]]; then
    echo "Dry run. No systemd user inventory available. No units changed."
    exit 0
  fi
  echo "Cannot read systemd user unit files." >&2
  exit 1
fi
if [[ "${ACTION:-status}" == status && "$DRY" == 0 ]]; then
  echo "${inventory:-No managed polling unit files installed.}"
  exit 0
fi

# Refuse before unlinking enablement files when the manager is disconnected.
connected=0
if ! offline_mode && systemctl --user list-jobs --no-legend --no-pager >/dev/null; then
  connected=1
elif [[ "$DRY" == 0 ]]; then
  echo "A running systemd user manager is required for retirement." >&2
  exit 1
else
  echo "Runtime state unknown. Showing enabled unit files only."
fi
changed=0
for unit in "${units[@]}"; do
  state="$(awk -v name="$unit" '$1 == name {print $2}' <<<"$inventory")"
  active=unknown
  if [[ "$connected" == 1 ]]; then
    active="$(systemctl --user show --property=ActiveState --value "$unit")"
  fi
  if [[ "$DRY" == 1 ]]; then
    if [[ "$state" == enabled || "$state" == enabled-runtime || ( "$connected" == 1 && "$active" != inactive && "$active" != failed ) ]]; then
      echo "would retire: $unit"
    fi
    continue
  fi
  case "$state" in
    enabled|enabled-runtime)
      flags=()
      if [[ "$state" == enabled-runtime ]]; then flags+=(--runtime); fi
      systemctl --user disable --now "${flags[@]}" "$unit"
      ((changed+=1))
      ;;
    *)
      if [[ "$active" != inactive && "$active" != failed ]]; then
        systemctl --user stop "$unit"
        ((changed+=1))
      fi
      ;;
  esac
done
if [[ "$DRY" == 1 ]]; then
  echo "Dry run. No units changed."
  exit 0
fi
remaining="$(systemctl --user list-unit-files --no-pager --no-legend --state=enabled,enabled-runtime "${units[@]}")"
running="$(systemctl --user list-units --no-pager --no-legend --state=active,activating,reloading,deactivating "${units[@]}")"
if [[ -n "$remaining" || -n "$running" ]]; then
  echo "Managed polling units remain enabled or active." >&2
  exit 1
fi
echo "Retirement verified. Changed $changed unit(s)."
