# Source from a gate script:   . "$(dirname "$0")/journal.sh"; ci_journal <gate-name>
# Mirrors everything the gate prints into a journal file. In CI the journal goes straight into the durable directory named by
# scripts/ci/log-archive.yml (written as it goes, so a killed step keeps what it had printed); anywhere else, or with no usable
# directory, it is a node-local temp file. The first line printed names the file, so a run is readable even when the agent drops the
# tail of the step log. Read the server's copy with scripts/ci/wp_log.py.
ci_journal() {
  local gate="$1" cfg dir="" candidate target why=""
  cfg="$(dirname "${BASH_SOURCE[0]}")/log-archive.yml"
  if [ -n "${CI_PIPELINE_NUMBER:-}" ] && [ -r "$cfg" ]; then
    while IFS= read -r candidate; do
      candidate="${candidate#*- }"
      if [ -d "$(dirname "$candidate")" ] && mkdir -p "$candidate" 2>/dev/null && [ -w "$candidate" ]; then dir="$candidate"; break; fi
      why="$why $candidate (parent missing or not writable)"
    done < <(grep -E '^[[:space:]]+- /' "$cfg")
  fi
  if [ -n "$dir" ]; then
    mkdir -p "$dir/${CI_REPO//\//_}" 2>/dev/null || true
    target="$dir/${CI_REPO//\//_}/${CI_PIPELINE_NUMBER}-${gate}.log"
  else
    target="${TMPDIR:-/tmp}/herdr-${gate}-$$.log"
  fi
  case "$gate" in
    ui-gates) export HERDR_VISUAL_ARCHIVE="$target.visual" ;;
    unit-gates*)
      export HERDR_PYTEST_PROGRESS_FAILURES="$target.failures.jsonl"
      echo "failed test names: $HERDR_PYTEST_PROGRESS_FAILURES" ;;
  esac
  echo "journal: $target"
  [ -z "$dir" ] && [ -n "${CI_PIPELINE_NUMBER:-}" ] && echo "log archive not used on $(hostname):${why:- no directory configured}"
  exec > >(tee "$target") 2>&1
}
