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
#  - everything else, above all pull_request: a private per-job directory seeded by READING the shared store (copy only). A PR never
#    installs into or writes the shared store (by this script; see the advisory note below). A missing store means a cold private cache.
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
    echo "$tag: untrusted event or shared cache unwritable; private cache $root (seeded below when the shared store has content)" >&2
  fi
  export PIP_CACHE_DIR="$root/pip" npm_config_cache="$root/npm" PLAYWRIGHT_BROWSERS_PATH="$root/playwright"
  export PLAYWRIGHT_SKIP_BROWSER_GC=1   # an install must never delete a browser build another running job still uses
  mkdir -p "$PIP_CACHE_DIR" "$npm_config_cache" "$PLAYWRIGHT_BROWSERS_PATH"
  # Untrusted events READ the shared store, never write it: seed the private cache from what main/cron built (pip wheels, the npm
  # cache, the Chromium build), so a PR does not re-download ~150 MB of browser and every wheel per run. The shared directory is only
  # a copy source (cp -R reads it); every write lands in this job's private directory, which the caller removes by its exact path.
  # A failed copy of a subdirectory is deleted again, so the cache is either that complete copy or cold. Accepted: a PR job can write the
  # rw mount directly (advisory note above), so PR-to-PR poisoning of this seed is possible until the runner mounts the store read-only.
  if [ -n "$HERDR_CI_PRIVATE_CACHE" ] && [ -d "$shared" ] && [ -r "$shared" ]; then
    local sub seeded=""
    for sub in pip npm playwright; do
      [ -d "$shared/$sub" ] || continue
      if cp -R "$shared/$sub/." "$root/$sub/" 2>/dev/null; then seeded="$seeded $sub"
      else rm -rf "${root:?}/$sub"; mkdir -p "$root/$sub"; fi    # a partial copy (marker without the binary) is worse than cold
    done
    echo "$tag: private cache seeded read-only from $shared:${seeded:- nothing (cold)}" >&2
  fi
  HERDR_CI_CACHE_ROOT="$root"
}
