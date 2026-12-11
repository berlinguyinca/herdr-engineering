#!/bin/bash
# Cron proof that `main` is green (the pipeline: .woodpecker/main-cron.yml).
#
# `main` had no test coverage at all: unit-gates and ui-gates trigger on pull_request only, so the only pipeline that fires on a
# push to main is structural-gates, a 1.3s check of YAML/merge/pin that never runs pytest. #709 landed four deterministic test
# failures at 23:52 and nothing on main noticed for five hours (issue #719). This closes that without paying a full suite per push:
# the schedule decides *when to look*, and this script decides *whether there is anything new to prove*.
#
#     same commit as the last green run  -> exit 0 in about a second, no install, no suite
#     a commit that has never been proven -> run the whole gate, and record the commit only on success
#
# The memo lives in the shared CI store, the one path the exec agents mount read-write into every job. If it is not writable
# (a dev host, a docker agent, a first run) the script cannot tell, so it runs the suite - the same fail-open rule as
# unit-gates-applicable.sh: a guard that cannot read state must not hand back a green.
#
# HERDR_CI_STATE (the memo directory) is REQUIRED: .woodpecker/main-cron.yml sets it from the runner-provided WPCI_CI_DIR, the
# persistent shared CI store. There is deliberately no default: a writable but per-job directory would silently re-run the whole
# suite on every cron tick, so an unset value fails loudly instead.
set -euo pipefail
# The CI agent leaks the host LANG/LC_* (en_US.UTF-8) into the apptainer SIF, which lacks that locale, and a bare `initdb` inherits it and
# exits 1 (every unit-gates shard failed at setup from Dec 7). C.UTF-8 is always built in; runner/ci-steps/backend.sh pins it the same way.
export LC_ALL=C.UTF-8 LANG=C.UTF-8
cd "$(dirname "$0")/../.."

state_dir="${HERDR_CI_STATE:-}"
if [ -z "$state_dir" ]; then
  echo "main-cron: HERDR_CI_STATE is not set; refusing to guess a memo directory (it must be the persistent shared CI store)" >&2
  exit 2
fi
memo="${state_dir}/main-unit-gates-green.txt"
head_sha="$(git rev-parse HEAD)"

# `--record-green`: .woodpecker/unit-gates-main.yml runs the full suite on every push to main and calls this after it passed, so a
# commit proven by its push run is not proven a second time by the next cron tick. Records only; never runs the suite.
if [ "${1:-}" = "--record-green" ]; then
  if mkdir -p "$state_dir" 2>/dev/null && [ -w "$state_dir" ]; then
    printf '%s\n' "$head_sha" > "${memo}.tmp" && mv -f "${memo}.tmp" "$memo"
    echo "main-cron: recorded ${head_sha:0:12} as proven green by its push run"
  else
    echo "main-cron: memo path ${state_dir} is not writable; not recording (the cron will re-prove this commit)" >&2
  fi
  exit 0
fi

if [ -f "$memo" ] && [ "$(cat "$memo" 2>/dev/null)" = "$head_sha" ]; then
  echo "main-cron: ${head_sha:0:12} is already proven green; nothing to do"
  exit 0
fi

if ! mkdir -p "$state_dir" 2>/dev/null || [ ! -w "$state_dir" ]; then
  echo "main-cron: memo path ${state_dir} is not writable; cannot tell what is already proven, so running the full gate" >&2
  memo=""
fi

echo "main-cron: proving ${head_sha:0:12} on main"
bash scripts/ci/unit-gates.sh

# Only a green run earns the memo, and only when there is somewhere to write it.
if [ -n "$memo" ]; then
  printf '%s\n' "$head_sha" > "${memo}.tmp" && mv -f "${memo}.tmp" "$memo"
  echo "main-cron: recorded ${head_sha:0:12} as proven green"
fi
