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

# herdr_ci_cache_prune: TRUSTED runs only. Bound the Playwright browsers a trusted run installed into the shared store (every revision
# stays because PLAYWRIGHT_SKIP_BROWSER_GC=1). One Chromium install adds several top-level directories (chromium-N, chromium_headless_shell-N,
# maybe ffmpeg-M), so the ledger $root/.main-created records them as ONE line per install generation: the names that appeared during
# this trusted run. Over the cap (HERDR_CI_PW_CAP_MB, default 3072, measured over the ledger's own live directories only, so builds from
# before the ledger can neither trigger nor satisfy it), whole OLD generations are removed, oldest first, by exact recorded name, always
# keeping the newest HERDR_CI_PW_KEEP generations (default 2) and anything touched in the last day. A name that a newer generation also
# lists is never removed. The ledger is on the advisory-rw mount: a PR job could add a line to it and cost a re-download, nothing more.
_herdr_du_kb() { { du -sk --apparent-size "$@" 2>/dev/null || du -sk "$@" 2>/dev/null; } | awk '{s+=$1} END {print s+0}'; }   # apparent size: ZFS under-reports blocks
herdr_ci_cache_prune() {
  [ -z "${HERDR_CI_PRIVATE_CACHE:-}" ] && [ -n "${HERDR_CI_CACHE_ROOT:-}" ] || return 0
  local pw="$HERDR_CI_CACHE_ROOT/playwright" ledger="$HERDR_CI_CACHE_ROOT/.main-created" name line
  local cap_kb=$(( ${HERDR_CI_PW_CAP_MB:-3072} * 1024 )) keep="${HERDR_CI_PW_KEEP:-2}"
  [ -d "$pw" ] || return 0
  touch "$ledger" 2>/dev/null || return 0
  local -a fresh=()
  while IFS= read -r name; do
    [ -n "$name" ] && ! printf '%s\n' "$HERDR_CI_PW_BEFORE" | grep -qxF -- "$name" && ! grep -qwF -- "$name" "$ledger" && fresh+=("$name")
  done < <(ls -1 "$pw" 2>/dev/null | sort)
  [ "${#fresh[@]}" -eq 0 ] || echo "${fresh[*]}" >> "$ledger"
  local -a groups=(); while IFS= read -r line; do [ -n "$line" ] && groups+=("$line"); done < "$ledger"
  local -a owned=() ; for line in "${groups[@]}"; do for name in $line; do [ -d "$pw/$name" ] && owned+=("$pw/$name"); done; done
  local used_kb=0; [ "${#owned[@]}" -eq 0 ] || used_kb="$(_herdr_du_kb "${owned[@]}")"
  echo "cache-prune: trusted-installed playwright builds ${used_kb} KiB (cap ${cap_kb} KiB, ${#groups[@]} generations)" >&2
  local i=0 g n
  while [ "$used_kb" -gt "$cap_kb" ] && [ $(( ${#groups[@]} - i )) -gt "$keep" ]; do
    for name in ${groups[$i]}; do
      case "$name" in ''|.|..|*/*) continue ;; esac
      [ -d "$pw/$name" ] || continue
      for ((g = i + 1; g < ${#groups[@]}; g++)); do case " ${groups[$g]} " in *" $name "*) continue 2 ;; esac; done   # newer generation lists it
      [ -z "$(find "$pw/$name" -maxdepth 0 -mtime -1 2>/dev/null)" ] || continue   # touched in the last day: maybe in use
      rm -rf -- "${pw:?}/$name" && echo "cache-prune: removed $pw/$name" >&2
    done
    i=$((i+1))
    owned=(); for line in "${groups[@]}"; do for name in $line; do [ -d "$pw/$name" ] && owned+=("$pw/$name"); done; done
    used_kb=0; [ "${#owned[@]}" -eq 0 ] || used_kb="$(_herdr_du_kb "${owned[@]}")"
  done
}
