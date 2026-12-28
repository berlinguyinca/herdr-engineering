# shellcheck shell=bash
# Shared by the installers of scheduled jobs (sourced; needs REPO_ROOT).

# The failure-alert wrapper every job runs through, copied out of the checkout.
JOB_RUN="$HOME/.local/share/herdr-engineering/bin/herdr-job-run"

# Set HERDR_ENG to a binary that actually runs: an explicit HERDR_ENG, else the installed
# ~/.local/bin one, else PATH, else the checkout's venv. A scheduled job pointing at a broken venv
# fails for as long as nobody looks, so an unusable binary is refused rather than written into a unit.
pick_herdr_eng() {
  local candidate
  local -a candidates
  if [ -n "${HERDR_ENG:-}" ]; then
    candidates=("$HERDR_ENG")
  else
    candidates=("$HOME/.local/bin/herdr-eng" "$(command -v herdr-eng || true)" "$REPO_ROOT/.venv/bin/herdr-eng")
  fi
  for candidate in "${candidates[@]}"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ] && "$candidate" --help >/dev/null 2>&1; then
      HERDR_ENG="$candidate"
      return 0
    fi
  done
  echo "herdr-eng not found or cannot run: ${candidates[*]} (reinstall it, or set HERDR_ENG)" >&2
  return 1
}

# Atomic: a job may be running the old copy.
install_job_run() {
  mkdir -p "$(dirname "$JOB_RUN")"
  cp "$REPO_ROOT/scripts/herdr-job-run" "$JOB_RUN.$$"
  chmod 755 "$JOB_RUN.$$"
  mv -f "$JOB_RUN.$$" "$JOB_RUN"
}
