# Source from a gate script:  . scripts/ci/uv-hermetic.sh; herdr_uv_hermetic
#
# The unit gates run `uv export --locked` (tests/test_jobs_certs_collab.py, tests/test_deploy_scripts.py) to prove uv.lock still
# matches pyproject.toml. uv treats its own settings as part of that comparison: a UV_INDEX_URL / UV_DEFAULT_INDEX, UV_PRERELEASE,
# UV_RESOLUTION or UV_EXCLUDE_NEWER in the environment, or a uv.toml on the host, makes a perfectly good lock "need to be updated".
# From 2026-12-10 21:55 every PR pipeline failed that way on commits that had passed an hour earlier (pipeline 2653 vs its
# restart 2657, same commit). The gate must answer from the repository alone, so uv is told to ignore the host.
herdr_uv_hermetic() {
  local v
  for v in $(compgen -e | grep '^UV_' || true); do unset "$v"; done
  export UV_NO_CONFIG=1
}
