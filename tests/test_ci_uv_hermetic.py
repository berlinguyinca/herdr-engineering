"""The unit gates run `uv export --locked` against uv.lock; any UV_* setting or uv.toml on the CI host that changes how uv
resolves (an index URL, a prerelease or resolution policy, an exclude-newer date) makes uv.lock look stale
("The lockfile at `uv.lock` needs to be updated, but `--locked` was provided"), failing the lock tests on every PR.
scripts/ci/uv-hermetic.sh makes uv ignore the host: it unsets every UV_* variable and sets UV_NO_CONFIG=1."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/ci/uv-hermetic.sh"
EXPORT = [sys.executable, "-m", "uv", "export", "--locked", "--no-dev", "--extra", "collab", "--no-emit-project",
          "--no-hashes", "--no-header", "--no-annotate"]  # fmt: skip
POISON = {"UV_INDEX_URL": "https://pypi.org/simple/", "UV_RESOLUTION": "lowest", "UV_PRERELEASE": "allow"}


def _have_uv() -> bool:
    return importlib.util.find_spec("uv") is not None


def test_the_helper_clears_every_uv_variable_and_disables_config() -> None:
    env = {**os.environ, **POISON, "UV_CACHE_DIR": "/nonexistent"}
    out = subprocess.run(["bash", "-c", f'. "{SCRIPT}"; herdr_uv_hermetic; env | grep ^UV_ | sort'],
                         env=env, capture_output=True, text=True, check=True).stdout  # fmt: skip
    assert out.split() == ["UV_NO_CONFIG=1"]


@pytest.mark.skipif(not _have_uv() and not os.environ.get("CI"), reason="uv lives in the ci-tools extra; CI never skips this")
def test_a_poisoned_uv_environment_fails_the_lock_check_unless_made_hermetic() -> None:
    poisoned = {**os.environ, **POISON}
    bare = subprocess.run(EXPORT, cwd=ROOT, env=poisoned, capture_output=True, text=True)
    assert bare.returncode != 0 and "needs to be updated" in bare.stderr  # proves the failure mode is reproducible
    fixed = subprocess.run(["bash", "-c", f'. "{SCRIPT}"; herdr_uv_hermetic; exec "$@"', "_", *EXPORT],
                           cwd=ROOT, env=poisoned, capture_output=True, text=True)  # fmt: skip
    assert fixed.returncode == 0, fixed.stderr


def test_the_unit_gates_source_the_helper_before_running_pytest() -> None:
    text = (ROOT / "scripts/ci/unit-gates.sh").read_text()
    assert "scripts/ci/uv-hermetic.sh" in text
    assert text.index("herdr_uv_hermetic") < text.index("== pytest ==")
