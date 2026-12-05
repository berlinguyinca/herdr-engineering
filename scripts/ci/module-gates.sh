#!/usr/bin/env bash
# Per-module coverage gates, ported from the retired GitHub Actions workflows (build-metrics, cargo-host,
# scratch-retention). Run by scripts/ci/unit-gates.sh in shard 1 (the required ci/woodpecker/pr/unit-gates context), inside its venv:
#   bash scripts/ci/module-gates.sh
# Each gate runs its module's tests under that module's own .coveragerc-* and then holds every file to 80% statements, branches and
# functions with scripts/ci/check-cargo-coverage.py. Thresholds are unchanged from the workflows. Linux only: the macOS legs (APFS
# volume, tests/test_scratch_swift_macos.py) are dropped, there is no macOS runner.
# Gates that need a real Rust toolchain are skipped LOUDLY on a local host with none, and FAIL in CI unless HERDR_ALLOW_NO_CARGO=1
# (scripts/ci/require-cargo.sh); the rest always run.
set -euo pipefail
cd "$(dirname "$0")/../.."

mkdir -p .superpowers
python3 -m pip install -q 'pytest-cov==7.0.0' 'coverage==7.13.1' 'build==1.3.0'
cov() {   # cov NAME RCFILE [pytest args...]: run pytest under RCFILE, then enforce the per-file thresholds
  local name="$1" rc="$2"; shift 2
  echo "== module gate: $name =="
  python3 -m pytest -q "$@" --cov --cov-config="$rc" --cov-report=term-missing --cov-report="json:.superpowers/$name-coverage.json"
  python3 scripts/ci/check-cargo-coverage.py ".superpowers/$name-coverage.json"
}

# Installed-wheel acceptance artifact the scratch tests look for.
python3 -m build --wheel
wheel="$(ls -1 "$PWD"/dist/herdr_engineering-*.whl | tail -n 1)"
export HERDR_SCRATCH_TEST_WHEEL="$wheel"

# build-metrics, Linux leg: coverage is measured the way the workflow did, with `coverage run`, so subprocess patching applies.
echo "== module gate: build-metrics =="
export COVERAGE_RCFILE=.coveragerc-build-metrics
rm -f .coverage .coverage.*
python3 -m coverage run -m pytest -q -m 'not integration' tests/test_build_metrics.py tests/test_build_metrics_wait.py tests/test_build_coord.py tests/test_build_trace.py
python3 -m coverage run -m pytest -q tests/test_build_registry.py tests/test_build_contract_events.py
python3 -m coverage combine
python3 -m coverage report --fail-under=80
python3 -m coverage json -o .superpowers/build-metrics-coverage.json
python3 scripts/ci/check-cargo-coverage.py .superpowers/build-metrics-coverage.json
unset COVERAGE_RCFILE

cargo_rc=0; bash scripts/ci/require-cargo.sh || cargo_rc=$?
[ "$cargo_rc" != 1 ] || exit 1   # CI without a toolchain fails; it does not skip
if [ "$cargo_rc" = 0 ]; then
  # scratch-retention: `-m ''` clears the default marker deselection, so the real-cargo integration test and the e2e run.
  cov scratch .coveragerc-scratch-reaper -m '' tests/test_scratch_reaper.py
  # cargo-host needs a real sccache for the run_rustc cache path; CI has none, so fetch a pinned official release.
  cargo_host_path="$PATH"
  if ! command -v sccache >/dev/null 2>&1; then
    sccache_version=v0.19.0
    sccache_sha256=aa73c7270c997894038c0d8f0d297865f57569e1687883322bc431713d4bb9dd   # x86_64-unknown-linux-musl tarball
    sccache_dir="sccache-$sccache_version-x86_64-unknown-linux-musl"
    if [ "$(uname -sm)" = "Linux x86_64" ]; then
      mkdir -p .superpowers/bin .superpowers/sccache-dl
      curl -fsSL --retry 3 -o ".superpowers/sccache-dl/$sccache_dir.tar.gz" \
        "https://github.com/mozilla/sccache/releases/download/$sccache_version/$sccache_dir.tar.gz"
      echo "$sccache_sha256  .superpowers/sccache-dl/$sccache_dir.tar.gz" | sha256sum -c -
      tar -xzf ".superpowers/sccache-dl/$sccache_dir.tar.gz" -C .superpowers/sccache-dl "$sccache_dir/sccache"
      install -m 0755 ".superpowers/sccache-dl/$sccache_dir/sccache" .superpowers/bin/sccache
      cargo_host_path="$PWD/.superpowers/bin:$PATH"
    else
      echo "module gate: NOTICE no sccache and no pinned build for $(uname -sm): sccache-dependent tests skip" >&2
    fi
  fi
  # cargo-host: real cargo tests, the e2e retention test last. Tests that need the APFS volume skip themselves on Linux.
  PATH="$cargo_host_path" cov cargo-host .coveragerc-cargo-host -m 'not e2e' \
    tests/test_cargo_host.py tests/test_cargo_host_real.py tests/test_build_cache_volume.py tests/test_cargo_target_storage.py \
    tests/test_cargo_managed_targets_real.py tests/test_cargo_target_retention.py
  PATH="$cargo_host_path" python3 -m pytest -m e2e -q tests/test_cargo_target_retention.py
fi
