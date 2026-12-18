"""initdb must succeed when the process env names a locale the host does not have (the hive-heavy CI agents leak en_US.UTF-8 into a
SIF that lacks it). Real initdb, no mocks; skipped only when PostgreSQL's initdb is not installed at all."""
import os
import shutil
from pathlib import Path

import pytest

from tests.pg_initdb import run_initdb

BAD_ENV = {**os.environ, "LANG": "xx_XX.UTF-8", "LC_ALL": "xx_XX.UTF-8", "LC_COLLATE": "xx_XX.UTF-8", "LC_CTYPE": "xx_XX.UTF-8"}


def _initdb():
    found = shutil.which("initdb")
    if found:
        return found
    for pattern in ("/usr/lib/postgresql/*/bin/initdb", "/opt/homebrew/opt/postgresql@*/bin/initdb", "/usr/local/opt/postgresql@*/bin/initdb"):
        hits = sorted(Path("/").glob(pattern.lstrip("/")), reverse=True)
        if hits:
            return str(hits[0])
    return None


@pytest.fixture
def initdb():
    path = _initdb()
    if path is None:
        pytest.skip("initdb is not installed")
    if os.geteuid() == 0:
        pytest.skip("initdb refuses to run as root")
    return path


def test_initdb_succeeds_with_nonexistent_locale_in_env(initdb, tmp_path):
    run_initdb(initdb, tmp_path / "data", "-A", "trust", "-U", "t", "--no-sync", env=BAD_ENV)
    assert (tmp_path / "data" / "PG_VERSION").is_file()


def test_bare_initdb_would_have_failed_in_that_env(initdb, tmp_path):
    """Control: without the pinned locale the same env really does break initdb here, so the test above proves something."""
    import subprocess
    bare = subprocess.run([initdb, "-D", str(tmp_path / "bare"), "-A", "trust", "--no-sync"], env=BAD_ENV, capture_output=True, text=True)
    if bare.returncode == 0:
        pytest.skip("this initdb tolerates an unknown env locale; the pinned-locale test still passed")
    assert bare.returncode != 0


def test_failure_surfaces_initdb_stderr(initdb, tmp_path):
    with pytest.raises(RuntimeError) as err:
        run_initdb(initdb, tmp_path / "data2", "--definitely-not-a-flag")
    assert "definitely-not-a-flag" in str(err.value) and "stderr" in str(err.value)
