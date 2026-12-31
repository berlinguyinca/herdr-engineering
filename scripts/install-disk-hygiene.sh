#!/usr/bin/env bash
# Install the default-on disk-hygiene jobs for this user (no root, nothing outside $HOME):
#   worktrees  hourly      herdr-eng disk-hygiene run --only worktrees   (finished worktrees + targets)
#   docker     nightly     herdr-eng disk-hygiene run --only docker      (labelled test containers, unused anonymous volumes >24h)
#   tmp        hourly      herdr-eng disk-hygiene run --only tmp         (old pytest run dirs, orphaned test postgres,
#                                                                         abandoned stopped host-pg-* data dirs,
#                                                                         idle basetemps under tmp.basetemp_roots)
#   xcode      hourly      herdr-eng disk-hygiene run --only xcode       (idle DerivedData; macOS only)
#   lowdisk    every 15 m  herdr-eng disk-hygiene run --only lowdisk     (below the free-space threshold, shut down
#                                                                          unreferenced booted simulators; macOS only)
#   ai-sync    daily 04:15 herdr-eng disk-hygiene run --only ai-sync     (old ~/.ai-sync-backups snapshots)
# Linux: systemd user timers. macOS: launchd LaunchAgents. Re-running is idempotent.
# Every job runs through ~/.local/share/herdr-engineering/bin/herdr-job-run (a copy of scripts/herdr-job-run),
# which records a failed run and notifies, even when herdr-eng itself cannot start.
#
#   scripts/install-disk-hygiene.sh [install|uninstall|status] [--dry-run] [--no-load]
#
# Opt out: `disk_hygiene: {enabled: false}` in ~/.config/herdr-engineering/config.yaml (the jobs
# read exactly that file and then exit immediately), or `scripts/install-disk-hygiene.sh uninstall`.
# HERDR_DISK_HYGIENE=0 only affects interactive runs; a shell export never reaches these jobs.
# CARRIED lists the exceptions: each is written into the unit/plist when set at install time, so the
# jobs read the same git config and ignore file (XDG_CONFIG_HOME, GIT_CONFIG_GLOBAL) and the same
# Claude sessions (CLAUDE_CONFIG_DIR) as the user's own shell. Re-run the installer after changing one.
CARRIED="XDG_CONFIG_HOME GIT_CONFIG_GLOBAL CLAUDE_CONFIG_DIR HERDR_ENGINEERING_STATE"
# Environment: HERDR_ENG (binary; default: the first that runs of ~/.local/bin/herdr-eng, herdr-eng on
# PATH, <repo>/.venv/bin/herdr-eng).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACTION=install; DRY=0; LOAD=1
for arg in "$@"; do
  case "$arg" in
    install|uninstall|status) ACTION="$arg" ;;
    --dry-run) DRY=1 ;;
    --no-load) LOAD=0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done
# shellcheck source=scripts/job-install-lib.sh
. "$REPO_ROOT/scripts/job-install-lib.sh"
if [ "$ACTION" = install ]; then
  pick_herdr_eng || exit 1
  [ "$DRY" = 1 ] || install_job_run
else
  HERDR_ENG="${HERDR_ENG:-herdr-eng}"  # only rendered, never run
fi
case "$(uname -s)" in
  Darwin) JOBS="worktrees docker tmp xcode lowdisk ai-sync" ;;
  *) JOBS="worktrees docker tmp ai-sync" ;;  # xcode and lowdisk are macOS-only jobs
esac

write() { # path, content
  if [ "$DRY" = 1 ]; then printf '== %s\n%s\n' "$1" "$2"; else mkdir -p "$(dirname "$1")"; printf '%s\n' "$2" > "$1"; fi
}

linux() {
  local dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" job cal xdg="" name
  for name in $CARRIED; do
    [ -z "${!name:-}" ] || xdg="$xdg
Environment=\"$name=${!name//%/%%}\""
  done
  for job in $JOBS; do
    case "$job" in worktrees) cal='*-*-* *:15:00' ;; docker) cal='*-*-* 03:30:00' ;; tmp) cal='*-*-* *:25:00' ;; ai-sync) cal='*-*-* 04:15:00' ;; esac
    if [ "$ACTION" = uninstall ]; then
      systemctl --user disable --now "herdr-eng-disk-hygiene-$job.timer" 2>/dev/null || true
      rm -f "$dir/herdr-eng-disk-hygiene-$job.service" "$dir/herdr-eng-disk-hygiene-$job.timer"
      continue
    fi
    write "$dir/herdr-eng-disk-hygiene-$job.service" "[Unit]
Description=HerdR Engineering disk hygiene ($job)

[Service]
Type=oneshot
Environment=\"HERDR_ENGINEERING_CONFIG=%h/.config/herdr-engineering/config.yaml\"
Environment=\"PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\"$xdg
ExecStart=\"$JOB_RUN\" disk-hygiene-$job \"$HERDR_ENG\" disk-hygiene run --only $job --json
Nice=19
IOSchedulingClass=idle
UMask=0077"
    write "$dir/herdr-eng-disk-hygiene-$job.timer" "[Unit]
Description=HerdR Engineering disk hygiene ($job) timer

[Timer]
OnCalendar=$cal
RandomizedDelaySec=300
Persistent=true

[Install]
WantedBy=timers.target"
  done
  [ "$DRY" = 1 ] && return 0
  if [ "$ACTION" = status ]; then
    systemctl --user list-timers 'herdr-eng-disk-hygiene-*' --no-pager || true; return 0
  fi
  systemctl --user daemon-reload
  if [ "$ACTION" = install ] && [ "$LOAD" = 1 ]; then
    for job in $JOBS; do systemctl --user enable --now "herdr-eng-disk-hygiene-$job.timer"; done
  fi
}

macos() {
  local dir="${HERDR_LAUNCH_AGENT_DIR:-$HOME/Library/LaunchAgents}" job label schedule plist
  local logs="${XDG_STATE_HOME:-$HOME/.local/state}/herdr-engineering" xdg="" name value
  for name in $CARRIED; do
    [ -z "${!name:-}" ] && continue
    value="${!name//&/&amp;}"; value="${value//</&lt;}"; value="${value//>/&gt;}"
    xdg="$xdg<key>$name</key><string>$value</string>"
  done
  for job in $JOBS; do
    label="com.herdr-engineering.disk-hygiene-$job"; plist="$dir/$label.plist"
    if [ "$ACTION" = uninstall ]; then
      launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true; rm -f "$plist"; continue
    fi
    if [ "$ACTION" = status ]; then launchctl print "gui/$(id -u)/$label" 2>/dev/null | sed -n '1,4p' || echo "$label: not loaded"; continue; fi
    case "$job" in
      worktrees) schedule="<key>StartInterval</key><integer>3600</integer>" ;;
      tmp) schedule="<key>StartInterval</key><integer>3600</integer>" ;;
      xcode) schedule="<key>StartInterval</key><integer>3600</integer>" ;;
      lowdisk) schedule="<key>StartInterval</key><integer>900</integer>" ;;
      docker) schedule="<key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>30</integer></dict>" ;;
      ai-sync) schedule="<key>StartCalendarInterval</key><dict><key>Hour</key><integer>4</integer><key>Minute</key><integer>15</integer></dict>" ;;
    esac
    write "$plist" "<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>
    <string>$JOB_RUN</string><string>disk-hygiene-$job</string>
    <string>$HERDR_ENG</string><string>disk-hygiene</string><string>run</string>
    <string>--only</string><string>$job</string><string>--json</string>
  </array>
  $schedule
  <key>RunAtLoad</key><false/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>19</integer>
  <key>StandardOutPath</key><string>$logs/disk-hygiene-$job.log</string>
  <key>StandardErrorPath</key><string>$logs/disk-hygiene-$job.log</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    $xdg
  </dict>
</dict></plist>"
    if [ "$DRY" = 0 ] && [ "$LOAD" = 1 ]; then
      mkdir -p "$logs"
      launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
      launchctl bootstrap "gui/$(id -u)" "$plist"
    fi
  done
}

case "$(uname -s)" in
  Linux) linux ;;
  Darwin) macos ;;
  *) echo "unsupported platform: $(uname -s)" >&2; exit 1 ;;
esac
[ "$DRY" = 1 ] || echo "disk-hygiene: $ACTION done ($(uname -s))"
