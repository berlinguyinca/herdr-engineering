#!/bin/bash
# Decide whether this pipeline has to run the Python/client unit gates, and exit accordingly.
#
#     exit 0  -> applicable: run the suite
#     exit 3  -> not applicable: no covered path changed, so there is nothing for the suite to prove
#     other   -> a real error; the caller must fail the pipeline rather than skip
#
# Why this exists instead of Woodpecker's `when: {path: {include: [...]}}`: a path-filtered pipeline is never **created**, so on a
# docs-only PR the `ci/woodpecker/pr/unit-gates` context never reports at all. A context that never reports cannot be a required
# check - GitHub would wait forever - which is the only reason unit-gates is not required today, and why a PR whose unit-gates
# failed has been mergeable (issue #719: #709 merged red and main stayed red for five hours). Moving the decision here means the
# pipeline always exists and always reports a verdict; a docs-only PR pays a few seconds instead of nothing, and gets a green
# check that says why it was fast.
#
# Fail-open on purpose. Anything this script cannot work out - no merge base, a shallow fetch, an unrecognised event, a detached
# head it cannot resolve - is reported as **applicable**, so the suite runs. A guard that skips coverage because it is confused is
# worse than no guard: it turns a routing bug into a silent green.
set -euo pipefail

# One decision, two gates. `unit-gates-applicable.sh [unit|ui]` (default unit) selects which gate's covered paths are asked about;
# the ui-gates pipeline (.woodpecker/ui-gates.yml) had the same never-reports problem and uses `ui`. An unknown gate is an error,
# never a skip.
gate="${1:-unit}"
case "$gate" in
  unit)
    # Default = RUN. The unit gate is the broad one, so the list below is what may be skipped, not what must run: a new top-level
    # path (a new package, ansible/, skills/, a root script, package.json ...) is covered from its first commit with no edit here,
    # which an allow-list of covered paths cannot promise (herdr_artifact_host/, ansible/, skills/, scripts/*.sh, package*.json
    # all silently skipped the required check before). Add to this list only paths no test reads, and keep it short.
    GATE_MODE=exempt
    EXEMPT_PREFIXES='docs/
.github/
.autospec/'
    EXEMPT_FILES='.gitignore
.gitattributes
.gitguardian.yaml
.dockerignore
LICENSE
BUNDLE_MANIFEST.txt
.woodpecker/ui-gates.yml'
    ;;
  ui)
    GATE_MODE=covered
    # Anything that can change the browser gates' result: the old `when: path: include` list of ui-gates.yml, plus the routing
    # config and this script, which decide whether the gate runs at all.
    COVERED_PREFIXES='packages/
tests/playwright/
tests/visual/
docs/assets/screenshots/
herdr_engineering/control_plane/
herdr_artifact_host/member_static/
herdr_artifact_host/share_static/
schemas/
playwright.'
    COVERED_FILES='scripts/ci/ui-gates.sh
scripts/app_enrollment_discovery.py
eslint.communications.config.mjs
eslint.scratch.config.mjs
tsconfig.communications.json
scripts/ci-pipeline-freshness.sh
package.json
package-lock.json
.woodpecker/ui-gates.yml
scripts/ci/unit-gates-applicable.sh
pyproject.toml
scripts/ci/journal.sh
scripts/ci/cache-trust.sh
scripts/ci/pipeline_exchange.py
scripts/ci/integrate-main.sh'
    ;;
  *) echo "applicability: unknown gate '${gate}' (expected unit or ui)" >&2; exit 2 ;;
esac
label="${gate}-gates"

herdr_covered_path() {
  local path="$path"
  while [ "${path#./}" != "$path" ]; do path="${path#./}"; done
  local entry
  if [ "$GATE_MODE" = exempt ]; then
    # Covered unless explicitly exempt.
    while IFS= read -r entry; do
      [ -n "$entry" ] && [ "${path#"$entry"}" != "$path" ] && return 1
    done <<< "$EXEMPT_PREFIXES"
    while IFS= read -r entry; do
      [ "$path" = "$entry" ] && return 1
    done <<< "$EXEMPT_FILES"
    case "$path" in */*) ;; *.md) return 1 ;; esac   # root-level markdown only: a skill's SKILL.md is read by tests
    return 0
  fi
  while IFS= read -r entry; do
    [ -n "$entry" ] && [ "${path#"$entry"}" != "$path" ] && return 0
  done <<< "$COVERED_PREFIXES"
  while IFS= read -r entry; do
    [ "$path" = "$entry" ] && return 0
  done <<< "$COVERED_FILES"
  return 1
}

# Only a pull request can be "not applicable": a push to main is the thing the push-to-main shard runs exist to prove, and a manual run is
# someone asking for the suite by name. With no CI environment at all (a local run) the same question is asked against origin/main.
# Woodpecker exports CI_PIPELINE_EVENT (CI_EVENT is the legacy name); read both, like ci-pipeline-freshness.sh and cache-trust.sh.
event="${CI_PIPELINE_EVENT:-${CI_EVENT:-}}"
case "$event" in
  pull_request|'') ;;
  *) echo "${label} applicability: event '${event}' always runs the suite"; exit 0 ;;
esac

# DECIDED ONCE PER PIPELINE. The sharded unit gates (three shard workflows) and ui-gates each run this script in their own checkout, at
# different moments; if main moved in between, each would diff against a different main and one shard could run while another exempted,
# so the aggregate `unit-gates` check could go red spuriously or go green with a shard that never ran. In CI (CI_PIPELINE_NUMBER set) the
# first caller computes the verdict, pins the target SHA and records it in the pipeline's exchange (scripts/ci/pipeline_exchange.py,
# first writer wins, atomic); every later caller reads that record and never diffs again. Any error reading or writing the record means
# RUN, never exempt. Outside CI (no pipeline number) the decision is local and unrecorded.
exchange() { python3 "$(dirname "${BASH_SOURCE[0]}")/pipeline_exchange.py" "$@"; }
# verdict: run|exempt; sets $verdict $reason $recorded_id from the exchange record on stdout "verdict\nid\nreason".
parse_record() {
  local v id r
  { read -r v; read -r id; read -r r; } <<<"$1"
  case "$v" in run|exempt) ;; *) return 1 ;; esac
  verdict="$v"; recorded_id="$id"; reason="$r"
}
finish() {
  if [ "$verdict" = exempt ]; then echo "${label} applicability: ${reason}${recorded_id:+ [decision ${recorded_id}]}"; exit 3; fi
  case "$reason" in
    *"fail open"*) echo "${label} applicability: ${reason}" >&2 ;;   # a confused guard is loud: stderr, like before
    *) echo "${label} applicability: ${reason}${recorded_id:+ [decision ${recorded_id}]}" ;;
  esac
  exit 0
}

verdict=run; reason=""; recorded_id=""; files=""; base=""; head=""; target_sha=""
use_exchange=""; [ -n "${CI_PIPELINE_NUMBER:-}" ] && use_exchange=1

if [ -n "$use_exchange" ]; then
  rc=0; out="$(exchange scope-get "$gate" 2>/dev/null)" || rc=$?
  if [ "$rc" = 0 ] && parse_record "$out"; then finish; fi
  if [ "$rc" != 0 ] && [ "$rc" != 4 ]; then
    verdict=run; reason="scope record unreadable (exchange exit ${rc}); running the suite (fail open)"; recorded_id=""; finish
  fi
fi

# Compute from git. Sets verdict/reason (and base/head/target_sha/files for the record).
# CI_COMMIT_TARGET_BRANCH is what Woodpecker sets for a pull request (integrate-main.sh and main-moved-check.sh read it first); a stacked PR
# targets its parent branch, and diffing against main there would attribute the parent PR's files to this one.
target="${CI_COMMIT_TARGET_BRANCH:-${CI_TARGET_BRANCH:-main}}"
base_ref="${HERDR_APPLICABILITY_BASE:-origin/${target}}"
head_ref="${CI_COMMIT_SHA:-HEAD}"

# The checkout step fetches only the pipeline commit, so the base has to be fetched before a merge base exists.
git rev-parse --verify -q "$base_ref" >/dev/null || git fetch -q --no-tags origin \
  "+refs/heads/${target}:${base_ref}" 2>/dev/null || true
target_sha="$(git rev-parse --verify -q "${base_ref}^{commit}" 2>/dev/null || true)"
head="$(git rev-parse --verify -q "${head_ref}^{commit}" 2>/dev/null || true)"
base="$(git merge-base "$base_ref" "$head_ref" 2>/dev/null || true)"
compute() {
  if [ -z "$base" ]; then
    reason="no merge base against ${base_ref}; running the suite (fail open)"; return
  fi
  # The pinned merge base, not the moving branch name, is what is diffed.
  if ! files="$(git diff --name-only "$base" "$head_ref" 2>/dev/null)"; then
    files=""; reason="could not diff ${base}..${head_ref}; running the suite (fail open)"; return
  fi
  if [ -z "$files" ]; then
    verdict=exempt; reason="${head_ref} is identical to the merge base; nothing to prove"; return
  fi
  local path
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    if herdr_covered_path "$path"; then reason="'${path}' is covered; running the suite"; return; fi
  done <<< "$files"
  verdict=exempt; reason="no covered path in $(echo "$files" | grep -c .) changed file(s); skipping the suite"
}
compute

if [ -n "$use_exchange" ] && [ -n "$base" ] && [ -n "$head" ] && [ -n "$target_sha" ]; then
  # The record on disk wins over what this process computed, so a racing caller cannot disagree with the first writer.
  if out="$(printf '%s\n' "$files" | exchange scope-decide "$gate" "$target" "$target_sha" "$base" "$head" "$verdict" "$reason" 2>/dev/null)" \
      && parse_record "$out"; then
    finish
  fi
  verdict=run; reason="scope record could not be written; running the suite (fail open)"; recorded_id=""
elif [ -n "$use_exchange" ] && [ "$verdict" = exempt ]; then
  verdict=run; reason="cannot record an exempt decision without base, head and target SHAs; running the suite (fail open)"
fi
finish
