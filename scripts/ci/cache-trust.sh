#!/usr/bin/env bash
# Decide whether this pipeline may WRITE the shared CI dependency cache (sourced by unit-gates.sh).
# Trusted = code already merged to main of this repo: push, cron or manual on branch main. A pull_request pipeline (fork or
# not) runs unreviewed code and is never trusted. Unknown or missing event/branch: untrusted (a private cache is only slower).
herdr_ci_cache_trusted() {
  local event="${CI_PIPELINE_EVENT:-${CI_EVENT:-}}"
  case "$event" in
    push|cron|manual) ;;
    *) return 1 ;;
  esac
  [ "${CI_COMMIT_BRANCH:-}" = "main" ] || return 1
  [ -n "${CI_REPO:-}" ] || return 1
  return 0
}

# herdr_ci_cache_setup TAG: point pip, npm and Playwright at a cache directory and set HERDR_CI_PRIVATE_CACHE to a directory the
# caller must delete on exit (empty when the shared cache is used).
#  - trusted event + writable shared store: use the shared store (what main and cron execute is built only by main/cron).
#  - everything else, above all pull_request: a private empty per-job directory. A PR never reads, installs into or seeds from the
#    shared store, so nothing a PR (or an edit of this file) leaves there can be run by a trusted pipeline, and one PR cannot poison
#    another. It is cold (Chromium ~150 MB is downloaded per PR run). Seeding PRs from the store was tried and dropped: the mount is
#    rw to PR jobs and there is no secret main could sign a snapshot with, so a PR-written seed could not be told from main's.
# This is advisory isolation: a PR job can still write the rw mount directly. Real isolation needs the runner
# (woodpecker-slurm) to mount the shared cache read-only for pull_request pipelines; that is a follow-up outside this repo.
herdr_ci_cache_setup() {
  local tag="$1" shared="${HERDR_CI_CACHE:-/home/wohlgemuth/woodpecker/ci/cache/herdr}" root
  HERDR_CI_PRIVATE_CACHE=""
  if herdr_ci_cache_trusted && mkdir -p "$shared" 2>/dev/null && [ -w "$shared" ]; then
    root="$shared"
    echo "$tag: trusted event; using the shared cache $root" >&2
  else
    HERDR_CI_PRIVATE_CACHE="$(mktemp -d "${TMPDIR:-/tmp}/herdr-ci-cache.XXXXXX")"
    root="$HERDR_CI_PRIVATE_CACHE"
    echo "$tag: untrusted event or shared cache unwritable; private cache $root" >&2
  fi
  export PIP_CACHE_DIR="$root/pip" npm_config_cache="$root/npm" PLAYWRIGHT_BROWSERS_PATH="$root/playwright"
  export PLAYWRIGHT_SKIP_BROWSER_GC=1   # an install must never delete a browser build another running job still uses
  mkdir -p "$PIP_CACHE_DIR" "$npm_config_cache" "$PLAYWRIGHT_BROWSERS_PATH"
  HERDR_CI_PW_BEFORE=""
  [ -z "$HERDR_CI_PRIVATE_CACHE" ] && HERDR_CI_PW_BEFORE="$(ls -1 "$root/playwright" 2>/dev/null | sort)"
  HERDR_CI_CACHE_ROOT="$root"
}

# herdr_ci_cache_prune: TRUSTED runs only. Bound the shared Playwright store (the only part that grows without limit: every Chromium
# revision stays because PLAYWRIGHT_SKIP_BROWSER_GC=1). Only entries a trusted run itself created are ever removed, by exact recorded
# name: the ledger $root/.main-created lists the top-level playwright entries that appeared during a trusted install. Over the cap
# (HERDR_CI_PW_CAP_MB, default 3072), the oldest ledger entries go, keeping the newest HERDR_CI_PW_KEEP (default 2) and anything touched in
# the last day (another running job may still use it). Entries a unit-gates run did not install (ui-gates PR runs use private caches; builds
# from before this ledger) are never touched, so the cap bounds what trusted runs add, not the whole store. The ledger sits on the advisory-rw
# mount: a PR job could add a name to it and cost a re-download, nothing more. Names are one path component under $root/playwright, checked before rm.
_herdr_du_kb() { { du -sk --apparent-size "$1" 2>/dev/null || du -sk "$1" 2>/dev/null; } | cut -f1; }   # apparent size: ZFS/compressing stores under-report blocks
herdr_ci_cache_prune() {
  [ -z "${HERDR_CI_PRIVATE_CACHE:-}" ] && [ -n "${HERDR_CI_CACHE_ROOT:-}" ] || return 0
  local root="$HERDR_CI_CACHE_ROOT" pw="$HERDR_CI_CACHE_ROOT/playwright" ledger="$HERDR_CI_CACHE_ROOT/.main-created" name
  local cap_kb=$(( ${HERDR_CI_PW_CAP_MB:-3072} * 1024 )) keep="${HERDR_CI_PW_KEEP:-2}"
  [ -d "$pw" ] || return 0
  touch "$ledger" 2>/dev/null || return 0
  while IFS= read -r name; do
    [ -n "$name" ] && ! printf '%s\n' "$HERDR_CI_PW_BEFORE" | grep -qxF -- "$name" && ! grep -qxF -- "$name" "$ledger" && echo "$name" >> "$ledger"
  done < <(ls -1 "$pw" 2>/dev/null | sort)
  local used_kb; used_kb="$(_herdr_du_kb "$pw")"; used_kb="${used_kb:-0}"
  echo "cache-prune: playwright store ${used_kb} KiB (cap ${cap_kb} KiB)" >&2
  [ "$used_kb" -gt "$cap_kb" ] || return 0
  local -a live=()
  # live ledger entries, oldest first by modification time (entries not in the ledger are never candidates)
  while IFS= read -r name; do
    case "$name" in ''|.|..|*/*) continue ;; esac
    grep -qxF -- "$name" "$ledger" && [ -d "$pw/$name" ] && live+=("$name")
  done < <(cd "$pw" && ls -1tr 2>/dev/null)
  local i=0
  while [ "$used_kb" -gt "$cap_kb" ] && [ $(( ${#live[@]} - i )) -gt "$keep" ]; do
    name="${live[$i]}"; i=$((i+1))
    [ -z "$(find "$pw/$name" -maxdepth 0 -mtime -1 2>/dev/null)" ] || continue   # touched in the last day: maybe in use
    rm -rf -- "${pw:?}/$name" && echo "cache-prune: removed $pw/$name" >&2
    used_kb="$(_herdr_du_kb "$pw")"; used_kb="${used_kb:-0}"
  done
}
