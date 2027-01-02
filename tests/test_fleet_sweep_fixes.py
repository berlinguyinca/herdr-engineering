"""Stage 3 fixes: a failed `inbox --refresh` is loud, repo_family follows the latest probe, slug truncation cannot collide."""
import json
import os
import subprocess
import sys
import time

from herdr_engineering import fleet_sweep as fs
from herdr_engineering import fleet_sweep_store as st
from tests.test_fleet_sweep import ROOT
from tests.test_fleet_sweep_store import sweep
from tests.test_fleet_triage import NOW, pane, repo


def run_cli(*args, herdr="/nonexistent/herdr"):
    env = dict(os.environ, HERDR_BIN_PATH=herdr)
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", *args], capture_output=True, text=True, cwd=ROOT,
                          timeout=120, check=False, env=env)


def seeded_store(tmp_path, age_s=7200.0):
    path = tmp_path / "s.sqlite"
    with st.Store(path) as store:
        sweep(store, time.time() - age_s, [pane()], [repo(dirty=2)])
    return path


def test_failed_refresh_exits_nonzero_says_so_and_marks_the_data_age(tmp_path, monkeypatch):
    path = seeded_store(tmp_path)
    monkeypatch.chdir(tmp_path)
    done = run_cli("sweep", "inbox", "--refresh", "--store", str(path))
    assert done.returncode == 1
    assert "refresh failed" in done.stderr and "local" in done.stderr
    assert "STALE" in done.stdout and "refresh failed" in done.stdout          # the table is never presented as fresh
    done = run_cli("sweep", "inbox", "--refresh", "--json", "--store", str(path))
    doc = json.loads(done.stdout)
    assert done.returncode == 1 and doc["stale"] is True and doc["refresh_failures"] and doc["data_age_s"] >= 3600


def test_a_plain_inbox_always_states_how_old_its_data_is(tmp_path):
    path = seeded_store(tmp_path)
    done = run_cli("sweep", "inbox", "--store", str(path))
    assert done.returncode == 0 and "data from the last sweep" in done.stdout and "ago" in done.stdout
    doc = json.loads(run_cli("sweep", "inbox", "--json", "--store", str(path)).stdout)
    assert doc["stale"] is False and doc["data_age_s"] > 0 and doc["refresh_failures"] == []


def test_a_successful_refresh_is_fresh_and_exits_zero(tmp_path, monkeypatch):
    path = seeded_store(tmp_path)
    monkeypatch.chdir(tmp_path)
    fake = tmp_path / "herdr"
    fake.write_text("#!/bin/sh\nif [ \"$1\" = pane ] && [ \"$2\" = list ]; then echo '{\"result\":{\"panes\":[]}}'; else echo '[]'; fi\n")
    fake.chmod(0o755)
    done = run_cli("sweep", "inbox", "--refresh", "--json", "--store", str(path), herdr=str(fake))
    doc = json.loads(done.stdout)
    assert done.returncode == 0 and doc["stale"] is False and doc["refresh_failures"] == [] and doc["data_age_s"] < 600


def test_repo_family_is_updated_on_conflict_not_only_on_insert(tmp_path):
    with st.Store(tmp_path / "s.sqlite") as store:
        sweep(store, NOW, [pane()], [repo(common_dir=None)])
        assert store.items()[0].repo_family == "/r"                       # first probe had no common dir: falls back to the toplevel
        sweep(store, NOW + 60, [pane()], [repo(common_dir="/shared/.git")])
        assert store.items()[0].repo_family == "/shared/.git"


def test_slug_truncation_gets_a_stable_hash_so_long_ids_do_not_collide():
    a, b = "x" * 120 + "A", "x" * 120 + "B"
    assert fs.slug(a) != fs.slug(b) and len(fs.slug(a)) <= 96
    assert fs.slug(a) == fs.slug(a)                                        # stable
    assert fs.slug("w1:p2") == "w1:p2" and fs.slug("ok-name") == "ok-name"   # short ids are untouched
    assert fs.slug("a/b") != fs.slug("a_b")                                # a rewrite that would merge two ids gets a hash too


# ---- sweep follow-ups ------------------------------------------------------------------------------------------
def test_tail_paths_never_collide_even_on_a_case_insensitive_filesystem(tmp_path):
    ids = ["w1:p1", "W1:P1", "..", "_", ".", "a/b", "a_b"]
    paths = [str(fs.tail_path(tmp_path, "h", i)).lower() for i in ids]
    assert len(set(paths)) == len(ids)
    hosts = [str(fs.tail_path(tmp_path, h, "p")).lower() for h in ("Beast", "beast", "..", "_")]
    assert len(set(hosts)) == 4


def test_close_stale_host_is_not_clobbered_by_the_sweep_host_option():
    from herdr_engineering.cli import _build_parser
    parser = _build_parser()
    args = parser.parse_args(["sweep", "--host", "beast", "close-stale"])
    assert args.host == ["beast"]                                          # the parent's --host survives the subcommand's defaults
    args = parser.parse_args(["sweep", "close-stale", "--host", "bender"])
    assert args.sub_host == ["bender"] and args.host is None


def test_refresh_never_writes_into_the_current_directory(tmp_path, monkeypatch):
    cwd, state = tmp_path / "cwd", tmp_path / "state"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("HERDR_BIN_PATH", "/nonexistent/herdr")
    fs.refresh(tmp_path / "s.sqlite")
    assert list(cwd.iterdir()) == []
