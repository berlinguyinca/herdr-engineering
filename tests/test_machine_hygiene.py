"""``tmp`` / ``xcode`` / ``lowdisk`` disk-hygiene jobs. Real files, real processes, a real
``initdb`` + ``pg_ctl`` server when PostgreSQL is installed. Simulators cannot be created in CI, so
the decision logic (which booted UDIDs are referenced, the threshold) is pure and is tested with
real data structures; the ``simctl`` shell-out is thin and only exercised on a Mac with Xcode."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from herdr_engineering.disk_hygiene import Policy, load_policy, run
from herdr_engineering.machine_hygiene import (
    DirEntry,
    ProcInfo,
    Sim,
    clear_poster_store,
    external_command_lines,
    is_basetemp,
    parse_booted,
    parse_devices,
    parse_etime,
    plan_lowdisk,
    plan_orphan_postgres,
    refresh_states,
    sweep_lowdisk,
    sweep_tmp,
    sweep_xcode,
    untrusted_data_dir,
    untrusted_executable,
)

from .control_plane.pg_stop import FAST_TEST_OPTIONS, stop_postgres
from .test_cleanup_command import git
from tests.pg_initdb import run_initdb

HOUR = 3600
DAY = 86400
HASH = "abcdefghijklmnopqrstuvwxyzab"  # Xcode's 28-letter project hash


def age(path: Path, seconds: float) -> None:
    """Backdate a whole tree (real utime on every entry)."""
    when = time.time() - seconds
    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for name in (*filenames, *dirnames):
            os.utime(Path(dirpath) / name, (when, when), follow_symlinks=False)
    os.utime(path, (when, when))


def tree(path: Path, *files: str) -> Path:
    for name in files or ("Build/Products/x.o",):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("data")
    return path


@pytest.fixture
def temp_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "tmproot"
    root.mkdir()
    return root


# --- config ----------------------------------------------------------------------------------

def test_new_jobs_default_on() -> None:
    p = load_policy({})
    assert p.tmp and p.xcode and p.lowdisk
    assert p.lowdisk_min_free_gb == 15 and p.xcode_min_idle_days == 2


def test_new_jobs_individually_disable_able() -> None:
    p = load_policy({"lowdisk": False, "xcode": {"enabled": False}, "tmp": {"enabled": False}})
    assert not (p.tmp or p.xcode or p.lowdisk) and p.worktrees and p.docker and not p.config_error


def test_new_job_config_values() -> None:
    p = load_policy({"lowdisk": {"min_free_gb": 30}, "xcode": {"min_idle_days": 5},
                     "tmp": {"min_age_hours": 12, "pytest_keep": 1, "postgres": False}})
    assert p.lowdisk_min_free_gb == 30 and p.xcode_min_idle_days == 5
    assert p.tmp_min_age_hours == 12 and p.tmp_pytest_keep == 1 and not p.tmp_postgres


@pytest.mark.parametrize("cfg", [{"lowdisk": {"min_free": 3}}, {"tmp": {"enabled": "no"}},
                                 {"xcode": {"min_idle_days": -1}}, {"lowdisk": "yes"},
                                 {"tmp": {"pytest_keep": 1.5}}])
def test_new_job_config_fails_closed(cfg: dict) -> None:
    p = load_policy(cfg)
    assert p.config_error and not (p.tmp or p.xcode or p.lowdisk or p.worktrees or p.docker)
    assert run(p)["status"] == "config_unreadable"


def test_run_only_selects_one_new_job_and_disabled_job_is_skipped() -> None:
    out = run(Policy(tmp=False, xcode=False, lowdisk=False, worktrees=False, docker=False, ai_sync=False))
    assert out["jobs"] == []
    out = run(Policy(worktrees=False, docker=False, tmp=False, xcode=False), only="lowdisk", dry_run=True)
    assert [j["job"] for j in out["jobs"]] == ["lowdisk"]


# --- pytest run directories -------------------------------------------------------------------

def _pytest_dirs(root: Path, count: int, idle_hours: float) -> list[Path]:
    base = root / f"pytest-of-{os.environ.get('USER', 'u')}"
    base.mkdir()
    made = []
    for n in range(count):
        made.append(tree(base / f"pytest-{n}", "case/data.txt"))
        age(made[-1], (idle_hours + (count - n)) * HOUR)  # higher number = newer
    return made


def test_old_pytest_runs_removed_newest_kept(temp_root: Path) -> None:
    dirs = _pytest_dirs(temp_root, 6, idle_hours=10)
    out = sweep_tmp(temp_roots=[temp_root], min_age_seconds=6 * HOUR, pytest_keep=3,
                    postgres=False, dry_run=False)
    assert [d.exists() for d in dirs] == [False, False, False, True, True, True]
    assert out["job"] == "tmp" and out["status"] == "ok"
    assert sum(r["action"] == "removed" for r in out["pytest"]) == 3


def test_pytest_dry_run_keeps_everything(temp_root: Path) -> None:
    dirs = _pytest_dirs(temp_root, 5, idle_hours=10)
    out = sweep_tmp(temp_roots=[temp_root], min_age_seconds=6 * HOUR, pytest_keep=1,
                    postgres=False, dry_run=True)
    assert all(d.exists() for d in dirs)
    assert sum(r["action"] == "would_remove" for r in out["pytest"]) == 4 and out["status"] == "dry_run"


def test_young_pytest_run_kept_even_beyond_keep_count(temp_root: Path) -> None:
    dirs = _pytest_dirs(temp_root, 4, idle_hours=0)
    sweep_tmp(temp_roots=[temp_root], min_age_seconds=6 * HOUR, pytest_keep=1, postgres=False, dry_run=False)
    assert all(d.exists() for d in dirs)


def test_pytest_run_in_use_by_a_process_is_kept(temp_root: Path) -> None:
    dirs = _pytest_dirs(temp_root, 3, idle_hours=10)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=dirs[0])
    try:
        time.sleep(0.3)
        out = sweep_tmp(temp_roots=[temp_root], min_age_seconds=HOUR, pytest_keep=0,
                        postgres=False, dry_run=False)
    finally:
        holder.kill()
        holder.wait()
    assert dirs[0].exists() and not dirs[1].exists() and not dirs[2].exists()
    assert {r["path"]: r["reason"] for r in out["pytest"] if r["action"] == "kept"} == {str(dirs[0]): "in_use"}


def test_only_pytest_run_dirs_are_touched(temp_root: Path) -> None:
    base = temp_root / f"pytest-of-{os.environ.get('USER', 'u')}"
    other = tree(temp_root / "keep-me", "x.txt")
    odd = tree(base / "notes", "x.txt")
    current = base / "pytest-current"
    old = tree(base / "pytest-1", "x.txt")
    current.symlink_to(old)
    for p in (other, odd, old):
        age(p, 50 * HOUR)
    sweep_tmp(temp_roots=[temp_root], min_age_seconds=HOUR, pytest_keep=0, postgres=False, dry_run=False)
    assert other.exists() and odd.exists() and current.is_symlink() and not old.exists()


def test_pytest_dir_holding_a_git_repo_is_still_removed(temp_root: Path) -> None:
    """Test suites create repos in their temp dirs; those are what this job exists to clear."""
    run_dir = tree(temp_root / f"pytest-of-{os.environ.get('USER', 'u')}" / "pytest-1", "x.txt")
    repo = run_dir / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    age(run_dir, 50 * HOUR)
    sweep_tmp(temp_roots=[temp_root], min_age_seconds=HOUR, pytest_keep=0, postgres=False, dry_run=False)
    assert not run_dir.exists()


# --- pytest basetemps under configured roots ----------------------------------------------------

def _run_pytest(basetemp: Path, *args: str) -> Path:
    """A real nested pytest run writing its own basetemp."""
    project = basetemp.parent.parent / f"proj-{basetemp.name}"
    project.mkdir(parents=True, exist_ok=True)
    (project / "pytest.ini").write_text("[pytest]\n")
    (project / "test_inner.py").write_text(
        "def test_alpha(tmp_path): (tmp_path / 'f').write_text('x')\n"
        "def test_v2(tmp_path): pass\n"
        "def test_factory(tmp_path_factory): tmp_path_factory.mktemp('data')\n"
        "def test_fails(tmp_path): assert False\n")
    basetemp.parent.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           f"--basetemp={basetemp}", *args], cwd=project, env=env,
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1, done.stdout + done.stderr  # exactly the one deliberate failure
    return basetemp


def _basetemp(path: Path, idle_hours: float = 30) -> Path:
    """The plain layout pytest writes: numbered dirs plus absolute ``<name>current`` links."""
    path.mkdir(parents=True)
    for number in (0, 1):
        tree(path / f"test_a{number}", "f.txt")
    (path / "test_acurrent").symlink_to(path / "test_a1")
    age(path, idle_hours * HOUR)
    return path


def _sweep_basetemps(*roots: Path, dry_run: bool = False) -> list[dict]:
    out = sweep_tmp(temp_roots=[], min_age_seconds=6 * HOUR, pytest_keep=3, postgres=False,
                    dry_run=dry_run, basetemp_roots=list(roots), basetemp_idle_seconds=24 * HOUR)
    return out["basetemp"]


def _actions(rows: list[dict]) -> dict[str, str]:
    return {r["path"]: r.get("reason", r["action"]) for r in rows}


@pytest.fixture
def bt_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "hpt"
    (root / "tb").mkdir(parents=True)
    return root


@pytest.mark.parametrize("args", [(), ("-n", "2"), ("-o", "tmp_path_retention_policy=none"),
                                  ("-o", "tmp_path_retention_policy=failed")],
                         ids=["plain", "xdist", "retention-none", "retention-failed"])
def test_real_pytest_basetemp_is_removed_once_idle(bt_root: Path, args: tuple[str, ...]) -> None:
    basetemp = _run_pytest(bt_root / "tb" / "run", *args)
    assert _sweep_basetemps(bt_root) == [{"path": str(basetemp), "action": "kept", "reason": "recent_activity"}]
    age(basetemp, 30 * HOUR)
    assert _sweep_basetemps(bt_root, dry_run=True) == [{"path": str(basetemp), "action": "would_remove"}]
    assert basetemp.exists()
    assert _sweep_basetemps(bt_root) == [{"path": str(basetemp), "action": "removed"}]
    assert not basetemp.exists() and (bt_root / "tb").is_dir()


def _entry(name: str, *, link: str = "", is_dir: bool = False) -> DirEntry:
    return DirEntry(name, is_dir=is_dir, link=link)


def _dirs(*names: str) -> list[DirEntry]:
    return [_entry(n, is_dir=True) for n in names]


@pytest.mark.parametrize(("entries", "expected"), [
    (_dirs("popen-gw0", "popen-gw12"), True),
    ([*_dirs("t0"), _entry("tcurrent", link="/b/t0")], True),
    ([*_dirs("t_v20"), _entry("t_v2current", link="/b/t_v20")], True),
    ([*_dirs("t0"), _entry("tcurrent", link="/b/t0"), _entry("gonecurrent", link="/b/gone0")], True),
    ([], False),
    (_dirs("t0", "t1"), False),  # no current link: could be anyone's numbered dirs
    ([*_dirs("popen-gw0", "logs")], False),
    ([*_dirs("t0"), _entry("tcurrent", link="/b/t0"), _entry("run.log")], False),
    ([*_dirs("t0"), _entry("tcurrent", link="/b/t0"), _entry(".git", is_dir=True)], False),
    ([*_dirs("t0"), _entry("tcurrent", link="/b/t0"), _entry("notes", is_dir=True)], False),
    ([*_dirs("t0"), _entry("tcurrent", link="/elsewhere/t0")], False),
    ([*_dirs("t0"), _entry("tcurrent", link="t0")], False),  # pytest writes absolute targets
    ([*_dirs("t0"), _entry("latest", link="/b/t0")], False),
    ([*_dirs("t0", "u0"), _entry("tcurrent", link="/b/u0")], False),
    ([*_dirs("t0"), _entry("current", link="/b/t0")], False),
    ([_entry("tcurrent", link="/b/t0")], False),
    ([_entry("popen-gw0", link="/b/popen-gw1")], False),
])
def test_basetemp_recognition(entries: list[DirEntry], expected: bool) -> None:
    assert is_basetemp("/b", entries) is expected


def test_parent_keeps_scripts_and_logs_while_the_idle_basetemp_goes(bt_root: Path) -> None:
    idle = _basetemp(bt_root / "tb" / "acct" / "c2")
    young = _basetemp(bt_root / "tb" / "acct" / "new", idle_hours=1)
    kept = [bt_root / "tb" / "ed.py", bt_root / "tb" / "acct" / "ci.log"]
    for f in kept:
        f.write_text("data")
    age(bt_root / "tb" / "ed.py", 90 * DAY)
    rows = _sweep_basetemps(bt_root)
    assert _actions(rows) == {str(idle): "removed", str(young): "recent_activity"}
    assert not idle.exists() and young.exists() and all(f.exists() for f in kept)


@pytest.mark.parametrize("extra", ["run.log", "script.py", ".git", "checkout/.git/HEAD"])
def test_basetemp_with_foreign_content_is_kept(bt_root: Path, extra: str) -> None:
    mixed = _basetemp(bt_root / "tb" / "mixed")
    tree(mixed, extra)
    age(mixed, 30 * HOUR)
    assert _sweep_basetemps(bt_root) == []
    assert (mixed / extra).exists() and (mixed / "test_a0").exists()


@pytest.mark.parametrize("marker", ["dir", "file"])
def test_a_git_checkout_is_never_entered(bt_root: Path, marker: str) -> None:
    checkout = bt_root / "main-1"
    inside = _basetemp(checkout / "tb")
    if marker == "dir":
        (checkout / ".git").mkdir()
    else:
        (checkout / ".git").write_text("gitdir: elsewhere\n")
    assert _sweep_basetemps(bt_root) == [] and inside.exists()


def test_symlinks_are_never_followed(bt_root: Path, tmp_path: Path) -> None:
    outside = _basetemp(tmp_path.resolve() / "outside" / "run")
    (bt_root / "tb" / "link-to-basetemp").symlink_to(outside)
    (bt_root / "tb" / "link-to-parent").symlink_to(outside.parent)
    assert _sweep_basetemps(bt_root) == [] and (outside / "test_a0" / "f.txt").exists()


def test_a_configured_root_is_never_removed(bt_root: Path) -> None:
    root = _basetemp(bt_root / "tb" / "run")
    assert _sweep_basetemps(root) == []
    assert _sweep_basetemps(bt_root, root) == [] and root.exists()


def test_discovery_stops_at_a_bounded_depth(bt_root: Path) -> None:
    near = _basetemp(bt_root / "a" / "b" / "c" / "run")
    deep = _basetemp(bt_root / "d" / "e" / "f" / "g" / "run")
    assert _actions(_sweep_basetemps(bt_root)) == {str(near): "removed"}
    assert deep.exists()


def test_overlapping_roots_report_a_basetemp_once(bt_root: Path) -> None:
    run_dir = _basetemp(bt_root / "tb" / "run")
    assert _sweep_basetemps(bt_root, bt_root / "tb", dry_run=True) == [
        {"path": str(run_dir), "action": "would_remove"}]


def test_missing_basetemp_root_is_a_no_op(tmp_path: Path) -> None:
    assert _sweep_basetemps(tmp_path / "absent") == []


@pytest.mark.parametrize("how", ["argv", "cwd"])
def test_basetemp_in_use_by_a_process_is_kept(bt_root: Path, how: str) -> None:
    held = _basetemp(bt_root / "tb" / "held")
    free = _basetemp(bt_root / "tb" / "free")
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    holder = (subprocess.Popen([*command, f"--basetemp={held}"]) if how == "argv"
              else subprocess.Popen(command, cwd=held / "test_a0"))
    try:
        time.sleep(0.3)
        rows = _sweep_basetemps(bt_root)
    finally:
        holder.kill()
        holder.wait()
    assert _actions(rows) == {str(held): "in_use", str(free): "removed"}
    assert (held / "test_a0" / "f.txt").exists() and not free.exists()


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("stuck", ["test_a0", "test_a1"], ids=["older-run", "current-target"])
def test_partly_removed_basetemp_is_finished_by_a_later_run(bt_root: Path, stuck: str) -> None:
    """A real removal that fails half way (a read-only directory) leaves a tree still recognised."""
    basetemp = _basetemp(bt_root / "tb" / "run")
    locked = tree(basetemp / stuck / "locked", "f.txt")
    age(basetemp, 30 * HOUR)
    locked.chmod(0o500)
    try:
        [row] = _sweep_basetemps(bt_root)
    finally:
        locked.chmod(0o700)
    assert row["action"] == "kept" and row["reason"].startswith("error:") and basetemp.exists()
    age(basetemp, 30 * HOUR)
    assert _sweep_basetemps(bt_root) == [{"path": str(basetemp), "action": "removed"}]
    assert not basetemp.exists()


def test_basetemp_config_defaults_to_nothing() -> None:
    p = load_policy({})
    assert p.tmp_basetemp_roots == () and p.tmp_basetemp_idle_hours == 24
    out = sweep_tmp(temp_roots=[], min_age_seconds=0, pytest_keep=3, postgres=False, dry_run=False)
    assert out["basetemp"] == [] and out["removed"] == 0


def test_basetemp_config_reaches_the_tmp_job(bt_root: Path) -> None:
    run_dir = _basetemp(bt_root / "tb" / "run", idle_hours=3)
    policy = load_policy({"tmp": {"basetemp_roots": [str(bt_root)], "basetemp_idle_hours": 2,
                                  "postgres": False, "pytest_keep": 100000}})
    [job] = run(policy, only="tmp", dry_run=True)["jobs"]
    assert job["basetemp"] == [{"path": str(run_dir), "action": "would_remove"}]
    assert run_dir.exists()


@pytest.mark.parametrize("tmp_cfg", [{"basetemp_roots": "/x"}, {"basetemp_roots": ["rel/tb"]},
                                     {"basetemp_roots": [""]}, {"basetemp_roots": [3]},
                                     {"basetemp_idle_hours": -1}, {"basetemp_idle_hours": "24"},
                                     {"basetemp_idle_hours": float("nan")}, {"basetemp_root": []}])
def test_basetemp_config_fails_closed(tmp_cfg: dict) -> None:
    p = load_policy({"tmp": tmp_cfg})
    assert p.config_error and not p.tmp


# --- orphaned postgres: pure decision ----------------------------------------------------------

def _proc(pid: int, ppid: int, args: str, age_s: float = 20 * HOUR, uid: int | None = None) -> ProcInfo:
    uid = os.getuid() if uid is None else uid
    return ProcInfo(pid=pid, ppid=ppid, age_seconds=age_s, args=args, uid=uid)


def _pg_tree(datadir: Path, *, ppid: int = 1, age_s: float = 20 * HOUR, clients: int = 0) -> list[ProcInfo]:
    rows = [_proc(100, ppid, f"/opt/homebrew/opt/postgresql@16/bin/postgres -D {datadir} -p 5999", age_s),
            _proc(101, 100, "postgres: checkpointer "), _proc(102, 100, "postgres: background writer "),
            _proc(103, 100, "postgres: walwriter "), _proc(104, 100, "postgres: autovacuum launcher "),
            _proc(105, 100, "postgres: logical replication launcher ")]
    rows += [_proc(110 + i, 100, "postgres: app appdb 127.0.0.1(5555) idle") for i in range(clients)]
    return rows


def _plan(procs: list[ProcInfo], roots: list[Path], min_age: float = HOUR) -> dict[str, str]:
    return {r["data_dir"]: f"{r['action']}:{r['reason']}"
            for r in plan_orphan_postgres(procs, roots, min_age)}


def test_orphan_postgres_under_temp_root_is_planned_for_stop(temp_root: Path) -> None:
    for name in ("host-pg-1", "registry-pg-2", "pytest-of-u/pytest-3/pgdata"):
        d = temp_root / name
        d.mkdir(parents=True)
        assert _plan(_pg_tree(d), [temp_root])[str(d)].startswith("stop")


def test_orphan_postgres_kept_for_each_safety_rule(temp_root: Path, tmp_path: Path) -> None:
    d = temp_root / "host-pg-1"
    d.mkdir()
    assert _plan(_pg_tree(d, ppid=4242), [temp_root])[str(d)] == "kept:not_orphaned"
    assert _plan(_pg_tree(d, age_s=60), [temp_root])[str(d)] == "kept:too_young"
    assert _plan(_pg_tree(d, clients=1), [temp_root])[str(d)] == "kept:has_clients"
    outside = tmp_path / "hq" / "recovery-pg0"
    outside.mkdir(parents=True)
    assert _plan(_pg_tree(outside), [temp_root])[str(outside)] == "kept:outside_temp_roots"
    unnamed = temp_root / "my-database"
    unnamed.mkdir()
    assert _plan(_pg_tree(unnamed), [temp_root])[str(unnamed)] == "kept:not_a_test_data_dir"
    runner = _proc(900, 800, f"python psql_check.py --data {d}")
    assert _plan([*_pg_tree(d), runner], [temp_root])[str(d)] == "kept:referenced_by_process"


def test_parse_etime() -> None:
    assert parse_etime("05:07") == 307
    assert parse_etime("13:05:07") == 13 * HOUR + 307
    assert parse_etime("2-01:00:00") == 2 * DAY + HOUR
    assert parse_etime("garbage") is None


# --- orphaned postgres: a real server -----------------------------------------------------------

needs_pg = pytest.mark.skipif(shutil.which("initdb") is None or shutil.which("pg_ctl") is None
                              or os.getuid() == 0,
                              reason="needs PostgreSQL (initdb, pg_ctl) and a non-root uid: initdb refuses root")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Pg:
    def __init__(self, datadir: Path) -> None:
        self.datadir, self.port = datadir, _free_port()

    def start(self, *, orphan: bool = True) -> int:
        run_initdb("initdb", self.datadir, "-A", "trust", "-U", "postgres")
        opts = (f"-p {self.port} -c listen_addresses=127.0.0.1 -c unix_socket_directories= "
                f"-c dynamic_shared_memory_type=mmap {FAST_TEST_OPTIONS}")
        if orphan:  # pg_ctl start daemonizes: the postmaster is reparented to init (ppid 1)
            subprocess.run(["pg_ctl", "-D", str(self.datadir), "-o", opts, "-w", "-t", "60", "start",
                            "-l", str(self.datadir.parent / f"{self.datadir.name}.log")],
                           check=True, capture_output=True)
        else:  # a direct child of this test process
            self.child = subprocess.Popen(["postgres", "-D", str(self.datadir), *opts.split()],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while time.time() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    break
            time.sleep(0.2)
        return int((self.datadir / "postmaster.pid").read_text().splitlines()[0])

    def alive(self) -> bool:
        return subprocess.run(["pg_ctl", "-D", str(self.datadir), "status"], capture_output=True).returncode == 0

    def stop(self) -> None:
        if (self.datadir / "postmaster.pid").exists():
            stop_postgres("pg_ctl", self.datadir, immediate=True)
        child = getattr(self, "child", None)
        if child is not None:
            child.kill()
            child.wait()


@pytest.fixture
def pg(temp_root: Path) -> Iterator[Pg]:
    server = Pg(temp_root / "host-pg-real")
    yield server
    server.stop()


def _sweep_pg(temp_root: Path, **kw: object) -> dict:
    return sweep_tmp(temp_roots=[temp_root], min_age_seconds=0, pytest_keep=3, postgres=True,
                     dry_run=bool(kw.get("dry_run", False)))


@needs_pg
def test_real_orphan_postgres_is_stopped_and_dir_removed(pg: Pg, temp_root: Path) -> None:
    pg.start()
    out = _sweep_pg(temp_root)
    row = next(r for r in out["postgres"] if r["data_dir"] == str(pg.datadir))
    assert row["action"] == "stopped", row
    assert not pg.datadir.exists()


@needs_pg
def test_real_orphan_postgres_dry_run_changes_nothing(pg: Pg, temp_root: Path) -> None:
    pg.start()
    out = _sweep_pg(temp_root, dry_run=True)
    row = next(r for r in out["postgres"] if r["data_dir"] == str(pg.datadir))
    assert row["action"] == "would_stop"
    assert pg.alive() and pg.datadir.exists()


@needs_pg
@pytest.mark.skipif(shutil.which("psql") is None, reason="psql is not installed")
def test_real_orphan_postgres_with_a_client_backend_is_kept(pg: Pg, temp_root: Path) -> None:
    pg.start()
    client = subprocess.Popen(["psql", "-h", "127.0.0.1", "-p", str(pg.port), "-U", "postgres", "postgres",
                               "-c", "select pg_sleep(120)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.5)
        out = _sweep_pg(temp_root)
    finally:
        client.kill()
        client.wait()
    row = next(r for r in out["postgres"] if r["data_dir"] == str(pg.datadir))
    assert (row["action"], row["reason"]) == ("kept", "has_clients")
    assert pg.alive() and pg.datadir.exists()


@needs_pg
def test_real_postgres_with_a_live_parent_is_kept(pg: Pg, temp_root: Path) -> None:
    pg.start(orphan=False)
    out = _sweep_pg(temp_root)
    row = next(r for r in out["postgres"] if r["data_dir"] == str(pg.datadir))
    assert (row["action"], row["reason"]) == ("kept", "not_orphaned")
    assert pg.alive() and pg.datadir.exists()


@needs_pg
def test_real_postgres_outside_temp_roots_is_kept(tmp_path: Path, temp_root: Path) -> None:
    server = Pg(tmp_path.resolve() / "hq" / "recovery-pg0")
    server.datadir.parent.mkdir()
    try:
        server.start()
        out = _sweep_pg(temp_root)
        assert all(r["data_dir"] != str(server.datadir) or r["action"] == "kept" for r in out["postgres"])
        assert server.alive() and server.datadir.exists()
    finally:
        server.stop()


# --- tmp: abandoned, stopped test postgres data dirs -----------------------------------------

def _stale_pg(root: Path, name: str = "host-pg-abc123", *, version: bool = False, idle_hours: float = 10,
              nested: bool = True) -> Path:
    """What an interrupted ``TemporaryDirectory`` cleanup leaves: base/ and global/, PG_VERSION gone."""
    top = root / name
    data = top / "data" if nested else top
    tree(data, "base/1/1259", "global/pg_control", *(["PG_VERSION"] if version else []))
    age(top, idle_hours * HOUR)
    return top


def _stale(root: Path, **kw: object) -> dict:
    return sweep_tmp(temp_roots=[root], min_age_seconds=6 * HOUR, pytest_keep=3, postgres=True,
                     dry_run=bool(kw.get("dry_run", False)))


def test_stale_stopped_postgres_dirs_are_removed(temp_root: Path) -> None:
    nested = _stale_pg(temp_root, "host-pg-a")
    direct = _stale_pg(temp_root, "registry-pg-b", nested=False, version=True)
    out = _stale(temp_root)
    assert not nested.exists() and not direct.exists()
    assert {r["path"]: r["action"] for r in out["stale_postgres"]} == {str(nested): "removed", str(direct): "removed"}
    assert out["removed"] == 2


def test_stale_postgres_dry_run_reports_would_remove(temp_root: Path) -> None:
    top = _stale_pg(temp_root)
    out = _stale(temp_root, dry_run=True)
    assert top.exists()
    assert [r["action"] for r in out["stale_postgres"]] == ["would_remove"]


def test_stale_postgres_off_when_postgres_flag_is_off(temp_root: Path) -> None:
    top = _stale_pg(temp_root)
    sweep_tmp(temp_roots=[temp_root], min_age_seconds=6 * HOUR, pytest_keep=3, postgres=False, dry_run=False)
    assert top.exists()


def test_young_stale_postgres_dir_is_kept(temp_root: Path) -> None:
    top = _stale_pg(temp_root, idle_hours=1)
    out = _stale(temp_root)
    assert top.exists()
    assert [(r["action"], r["reason"]) for r in out["stale_postgres"]] == [("kept", "recent_activity")]


def test_dirs_that_are_not_test_postgres_are_never_touched(temp_root: Path) -> None:
    unnamed = _stale_pg(temp_root, "my-database")           # name is not a test prefix
    no_pg = tree(temp_root / "host-pg-notes", "data/readme.txt")  # right name, no data area
    age(no_pg, 10 * HOUR)
    out = _stale(temp_root)
    assert unnamed.exists() and no_pg.exists() and out["stale_postgres"] == []


def test_a_symlinked_candidate_is_never_followed(temp_root: Path, tmp_path: Path) -> None:
    real = _stale_pg(tmp_path.resolve(), "elsewhere")
    (temp_root / "host-pg-link").symlink_to(real, target_is_directory=True)
    out = _stale(temp_root)
    assert real.exists() and out["stale_postgres"] == []


def test_stale_postgres_in_use_by_a_process_is_kept(temp_root: Path) -> None:
    top = _stale_pg(temp_root)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=top / "data")
    try:
        time.sleep(0.3)
        out = _stale(temp_root)
    finally:
        holder.kill()
        holder.wait()
    assert top.exists()
    assert [(r["action"], r["reason"]) for r in out["stale_postgres"]] == [("kept", "in_use")]


def test_postmaster_pid_of_a_dead_process_does_not_protect_the_dir(temp_root: Path) -> None:
    top = _stale_pg(temp_root)
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait()
    (top / "data" / "postmaster.pid").write_text(f"{done.pid}\n/x\n")
    age(top, 10 * HOUR)
    _stale(temp_root)
    assert not top.exists()


def test_postmaster_pid_of_an_unrelated_live_process_does_not_protect_the_dir(temp_root: Path) -> None:
    top = _stale_pg(temp_root)
    (top / "data" / "postmaster.pid").write_text(f"{os.getpid()}\n/x\n")  # pytest: alive, not a postgres
    age(top, 10 * HOUR)
    _stale(temp_root)
    assert not top.exists()


def test_unreadable_postmaster_pid_keeps_the_dir(temp_root: Path) -> None:
    top = _stale_pg(temp_root)
    (top / "data" / "postmaster.pid").write_text("garbage\n")
    age(top, 10 * HOUR)
    out = _stale(temp_root)
    assert top.exists()
    assert [(r["action"], r["reason"]) for r in out["stale_postgres"]] == [("kept", "postmaster_pid_unreadable")]


@needs_pg
def test_a_running_postmaster_data_dir_is_kept(pg: Pg, temp_root: Path) -> None:
    pg.start(orphan=False)
    out = sweep_tmp(temp_roots=[temp_root], min_age_seconds=0, pytest_keep=3, postgres=True, dry_run=False)
    assert pg.alive() and pg.datadir.exists()
    assert all(r["action"] == "kept" for r in out["stale_postgres"])


# --- xcode -------------------------------------------------------------------------------------

def _dd(root: Path, name: str, idle_days: float) -> Path:
    d = tree(root / name)
    age(d, idle_days * DAY)
    return d


def test_xcode_noop_off_macos(tmp_path: Path) -> None:
    dd = _dd(tmp_path / "DerivedData", f"Proj-{HASH}", 30)
    out = sweep_xcode(derived_data_root=dd.parent, bases=[], min_idle_seconds=DAY, dry_run=False, platform="linux")
    assert out["status"] == "skipped" and out["reason"] == "not_macos" and dd.exists()


def test_global_derived_data_idle_removed_support_dirs_kept(tmp_path: Path) -> None:
    root = tmp_path / "DerivedData"
    old = _dd(root, f"Proj-{HASH}", 5)
    young = _dd(root, f"Fresh-{HASH}", 0.1)
    support = [_dd(root, n, 30) for n in ("ModuleCache.noindex", "SDKExplicitPrecompiledModules",
                                          "CompilationCache.noindex")]
    out = sweep_xcode(derived_data_root=root, bases=[], min_idle_seconds=2 * DAY, dry_run=False, platform="darwin")
    assert not old.exists() and young.exists() and all(s.exists() for s in support)
    assert out["status"] == "ok" and out["removed"] == 1


def test_xcode_dry_run_keeps(tmp_path: Path) -> None:
    root = tmp_path / "DerivedData"
    old = _dd(root, f"Proj-{HASH}", 5)
    out = sweep_xcode(derived_data_root=root, bases=[], min_idle_seconds=2 * DAY, dry_run=True, platform="darwin")
    assert old.exists() and out["status"] == "dry_run" and out["removed"] == 1


def test_derived_data_referenced_by_a_process_is_kept(tmp_path: Path) -> None:
    root = tmp_path / "DerivedData"
    by_arg = _dd(root, f"ByArg-{HASH}", 5)
    by_cwd = _dd(root, f"ByCwd-{HASH}", 5)
    free = _dd(root, f"Free-{HASH}", 5)
    p1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "-derivedDataPath", str(by_arg)])
    p2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=by_cwd)
    try:
        time.sleep(0.3)
        sweep_xcode(derived_data_root=root, bases=[], min_idle_seconds=2 * DAY, dry_run=False, platform="darwin")
    finally:
        for p in (p1, p2):
            p.kill()
            p.wait()
    assert by_arg.exists() and by_cwd.exists() and not free.exists()


def test_deep_recent_write_protects_the_whole_derived_data_dir(tmp_path: Path) -> None:
    root = tmp_path / "DerivedData"
    d = _dd(root, f"Busy-{HASH}", 10)
    (d / "Build" / "Products").mkdir(parents=True, exist_ok=True)
    (d / "Build" / "Products" / "fresh.o").write_text("now")
    sweep_xcode(derived_data_root=root, bases=[], min_idle_seconds=2 * DAY, dry_run=False, platform="darwin")
    assert d.exists()


def test_repo_local_derived_data_dirs_removed_source_untouched(tmp_path: Path) -> None:
    repo = tmp_path / "work" / "app"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "src").mkdir()
    (repo / "src" / "main.swift").write_text("let x = 1\n")
    dead = [tree(repo / p) for p in (".scratch/dd-1", ".scratch/dd-device", ".dd", ".dd-device", "Pkg/AXDerivedData")]
    keep = [tree(repo / ".scratch" / "notes"), tree(repo / "build-notes")]
    for p in (*dead, *keep, repo / "src"):
        age(p, 5 * DAY)
    out = sweep_xcode(derived_data_root=tmp_path / "none", bases=[repo], min_idle_seconds=2 * DAY,
                      dry_run=False, platform="darwin")
    assert not any(p.exists() for p in dead)
    assert all(p.exists() for p in keep) and (repo / "src" / "main.swift").exists()
    assert out["removed"] == 5


def test_a_relative_repo_base_is_resolved_not_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # `--repo .` and relative `disk_hygiene.repos` entries reach sweep_xcode as relative paths
    repo = tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-q")
    dead = tree(repo / ".dd")
    age(dead, 5 * DAY)
    monkeypatch.chdir(repo)
    out = sweep_xcode(derived_data_root=tmp_path / "none", bases=[Path(".")], min_idle_seconds=2 * DAY,
                      dry_run=False, platform="darwin")
    assert not dead.exists() and out["removed"] == 1


def test_tracked_local_derived_data_is_kept(tmp_path: Path) -> None:
    repo = tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-q")
    tree(repo / ".dd", "kept.txt")
    git(repo, "add", "-f", ".dd/kept.txt")
    git(repo, "commit", "-qm", "oops")
    age(repo / ".dd", 5 * DAY)
    out = sweep_xcode(derived_data_root=tmp_path / "none", bases=[repo], min_idle_seconds=2 * DAY,
                      dry_run=False, platform="darwin")
    assert (repo / ".dd" / "kept.txt").exists()
    assert [r["reason"] for r in out["items"]] == ["tracked_files"]


def test_symlinked_local_derived_data_is_never_followed(tmp_path: Path) -> None:
    repo = tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-q")
    target = tree(tmp_path / "precious", "a.txt")
    (repo / ".dd").symlink_to(target)
    age(target, 9 * DAY)
    sweep_xcode(derived_data_root=tmp_path / "none", bases=[repo], min_idle_seconds=2 * DAY,
                dry_run=False, platform="darwin")
    assert (target / "a.txt").exists()


# --- lowdisk: pure decisions --------------------------------------------------------------------

U1, U2, U3 = ("11111111-AAAA-4AAA-8AAA-000000000001", "22222222-BBBB-4BBB-8BBB-000000000002",
              "33333333-CCCC-4CCC-8CCC-000000000003")
GB = 2**30
SIMCTL_JSON = json.dumps({"devices": {
    "com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
        {"udid": U1, "name": "iPhone 16", "state": "Booted"},
        {"udid": U2, "name": "iPad Pro", "state": "Booted"},
        {"udid": U3, "name": "iPhone SE", "state": "Shutdown"}],
    "com.apple.CoreSimulator.SimRuntime.watchOS-11-0": []}})


def test_parse_booted_lists_only_booted_devices() -> None:
    assert parse_booted(SIMCTL_JSON) == [Sim(U1, "iPhone 16"), Sim(U2, "iPad Pro")]
    assert parse_booted(json.dumps({"devices": {}})) == []


def test_enough_free_space_shuts_nothing_down() -> None:
    plan = plan_lowdisk(20 * GB, 15 * GB, parse_booted(SIMCTL_JSON), [])
    assert not plan["low"] and plan["shutdown"] == []


def test_low_disk_shuts_down_unreferenced_booted_simulators() -> None:
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), [])
    assert plan["low"] and [s.udid for s in plan["shutdown"]] == [U1, U2]


def test_referenced_simulator_is_kept_by_udid_case_insensitively() -> None:
    lines = [f"xcodebuild test -scheme App -destination id={U1.lower()}",
             "/usr/bin/python3 unrelated.py"]
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), lines)
    assert [s.udid for s in plan["shutdown"]] == [U2]
    assert plan["kept"] == [{"udid": U1, "name": "iPhone 16", "reason": "referenced_by_process"}]


def test_simulators_own_processes_do_not_count_as_references() -> None:
    own = [f"/Library/Developer/CoreSimulator/Profiles/Runtimes/iOS.simruntime/launchd_sim "
           f"/Users/u/Library/Developer/CoreSimulator/Devices/{U1}/data/var/run/launchd_bootstrap.plist",
           f"/x/SpringBoard --udid-path /Users/u/Library/Developer/CoreSimulator/Devices/{U2}/data"]
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), own)
    assert [s.udid for s in plan["shutdown"]] == [U1, U2]


def _named_sims() -> list[Sim]:
    return [Sim(U1, "LCC108 iPhone"), Sim(U2, "Seylivo UI Manual"), Sim(U3, "Clone 1 of LCC108 iPhone"),
            Sim("D" * 8 + U1[8:], "Seylivo Watch Series 11")]


def _shutdown_names(lines: list[str]) -> list[str]:
    return [s.name for s in plan_lowdisk(3 * GB, 15 * GB, _named_sims(), lines)["shutdown"]]


def test_name_destination_keeps_only_the_named_simulator_and_its_clones() -> None:
    lines = ["xcodebuild test -scheme App -destination platform=iOS Simulator,name=LCC108 iPhone -quiet"]
    assert _shutdown_names(lines) == ["Seylivo UI Manual", "Seylivo Watch Series 11"]
    kept = plan_lowdisk(3 * GB, 15 * GB, _named_sims(), lines)["kept"]
    assert {k["name"] for k in kept} == {"LCC108 iPhone", "Clone 1 of LCC108 iPhone"}
    assert {k["reason"] for k in kept} == {"referenced_by_process"}


def test_name_destination_ignores_os_qualifier_and_handles_quotes_and_escapes() -> None:
    for dest in ("-destination 'platform=iOS Simulator,name=LCC108 iPhone,OS=18.0'",
                 '-destination "platform=iOS Simulator,OS=latest,name=LCC108 iPhone"',
                 "-destination=platform=iOS\\ Simulator,name=LCC108\\ iPhone"):
        assert _shutdown_names([f"xcodebuild test {dest}"]) == ["Seylivo UI Manual", "Seylivo Watch Series 11"], dest


def test_several_destinations_and_destination_timeout() -> None:
    lines = ["xcodebuild test -destination-timeout 60 -destination platform=iOS Simulator,name=Seylivo UI Manual "
             "-destination platform=iOS Simulator,name=LCC108 iPhone"]
    assert _shutdown_names(lines) == ["Seylivo Watch Series 11"]


def test_trailing_action_or_build_setting_after_unquoted_destination_is_ignored() -> None:
    # ps drops the shell quotes, so `-destination '...name=LCC108 iPhone' test` shows the action glued on
    for tail in ("test", "build-for-testing CODE_SIGNING_ALLOWED=NO", "test-without-building"):
        lines = [f"xcodebuild -scheme App -destination platform=iOS Simulator,name=LCC108 iPhone {tail}"]
        assert _shutdown_names(lines) == ["Seylivo UI Manual", "Seylivo Watch Series 11"], tail


def test_name_matching_no_booted_simulator_keeps_everything() -> None:
    plan = plan_lowdisk(3 * GB, 15 * GB, _named_sims(),
                        ["xcodebuild test -destination platform=iOS Simulator,name=LCC1080 iPhone"])
    assert plan["shutdown"] == []


def test_unresolvable_destinations_keep_every_simulator() -> None:
    for line in ("xcodebuild build -destination generic/platform=iOS Simulator",
                 "xcodebuild test -destination platform=iOS Simulator",
                 "xcodebuild test -destination platform=iOS Simulator,name=LCC108 iPhone "
                 "-destination platform=iOS Simulator",
                 "xcodebuild test -scheme App -sdk iphonesimulator Simulator"):
        plan = plan_lowdisk(3 * GB, 15 * GB, _named_sims(), [line])
        assert plan["shutdown"] == [], line
        assert {k["reason"] for k in plan["kept"]} == {"ambiguous_xcodebuild_destination"}, line


def test_lowdisk_noop_off_macos() -> None:
    out = sweep_lowdisk(min_free_gb=15, dry_run=False, platform="linux")
    assert out["status"] == "skipped" and out["reason"] == "not_macos"


def test_lowdisk_dry_run_reports_without_shutting_down() -> None:
    out = sweep_lowdisk(min_free_gb=15, dry_run=True, platform="darwin", free_bytes=2 * GB,
                        booted=parse_booted(SIMCTL_JSON), command_lines=[])
    assert out["status"] == "dry_run" and out["low"] is True
    assert [r["action"] for r in out["simulators"]] == ["would_shutdown", "would_shutdown"]


# --- lowdisk: a simulator's own processes, poster store ---------------------------------------------

def test_local_devices_paths_are_the_simulators_own_not_references() -> None:
    own = [f"/Users/u/Library/Developer/CoreSimulator/LocalDevices/{U1}/data/Containers/Bundle/Application/X/App.app/App",
           f"/Users/u/Library/Developer/CoreSimulator/Devices/{U2}/data/Containers/Bundle/Application/Y/Y.app/Y"]
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), own)
    assert [s.udid for s in plan["shutdown"]] == [U1, U2]


def test_other_mentions_still_keep_the_simulator_even_next_to_own_paths() -> None:
    own = f"/Users/u/Library/Developer/CoreSimulator/LocalDevices/{U1}/data/x/App"
    for line in (f"xcodebuild test -destination id={U1}", f"xcrun simctl spawn {U1} log stream",
                 f"/bin/sh run-ui-tests.sh {U1}", f"{own} --other {U1}"):
        plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), [own, line])
        assert [s.udid for s in plan["shutdown"]] == [U2], line


def test_coresimulator_runtime_processes_are_not_references() -> None:
    runtime = [f"/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Versions/A/XPCServices/"
               f"com.apple.CoreSimulator.CoreSimulatorService.xpc/Contents/MacOS/com.apple.CoreSimulator."
               f"CoreSimulatorService --device {U1}",
               f"/x/CoreSimulator.framework/Resources/SimLaunchHost.arm64 {U2}"]
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), runtime)
    assert [s.udid for s in plan["shutdown"]] == [U1, U2]


def test_descendants_of_launchd_sim_are_dropped_but_other_processes_stay() -> None:
    procs = [ProcInfo(10, 1, 100.0, f"launchd_sim /x/LocalDevices/{U1}/data/launchd.plist", 501),
             ProcInfo(11, 10, 100.0, f"/usr/libexec/runner {U1}", 501),
             ProcInfo(12, 11, 100.0, f"/usr/libexec/child {U1}", 501),
             ProcInfo(20, 1, 100.0, f"xcodebuild test -destination id={U2}", 501)]
    assert external_command_lines(procs) == [procs[3].args]


RUNTIME = ("/Library/Developer/CoreSimulator/Volumes/iOS_22A/Library/Developer/CoreSimulator/Profiles/"
           "Runtimes/iOS 18.0.simruntime/Contents/Resources/RuntimeRoot")


def test_realistic_runtime_path_with_a_space_is_still_the_simulators_own() -> None:
    procs = [ProcInfo(10, 1, 100.0, f"{RUNTIME}/sbin/launchd_sim /Users/u/Library/Developer/CoreSimulator/"
                                    f"Devices/{U1}/data/var/run/launchd_bootstrap.plist", 501),
             ProcInfo(11, 10, 100.0, f"{RUNTIME}/usr/libexec/runner {U1}", 501),
             ProcInfo(20, 1, 100.0, f"xcodebuild test -destination id={U2}", 501)]
    assert external_command_lines(procs) == [procs[2].args]
    own = f"{RUNTIME}/sbin/launchd_sim /x/CoreSimulator/LocalDevices/{U1}/data/var/run/x.plist"
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), [own])
    assert [s.udid for s in plan["shutdown"]] == [U1, U2]


def test_a_script_merely_named_like_a_runtime_process_still_references() -> None:
    line = f"/bin/sh run.sh /elsewhere/launchd_sim {U1}"
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), [line])
    assert [s.udid for s in plan["shutdown"]] == [U2]


def test_clear_poster_store_refuses_a_store_a_process_is_using(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    holder = subprocess.Popen(["sleep", "30"], cwd=store)
    try:
        time.sleep(0.3)
        row = clear_poster_store(Sim(U3, "C", str(data), "Shutdown"), dry_run=False)
    finally:
        holder.kill()
        holder.wait()
    assert (row["action"], row["reason"]) == ("kept", "in_use")
    assert (store / "a.bin").exists()


def test_clear_poster_store_reports_partial_progress(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    locked = store / "z"
    locked.mkdir()
    (locked / "f").write_text("x")
    locked.chmod(0o500)
    try:
        row = clear_poster_store(Sim(U3, "C", str(data), "Shutdown"), dry_run=False)
    finally:
        locked.chmod(0o700)
    assert row["action"] == "partial" and row["bytes"] >= 1000 and row["reason"] == "unsafe_path"
    assert not (store / "a.bin").exists() and locked.exists()


def test_a_later_argument_path_does_not_make_the_line_the_simulators_own() -> None:
    line = f"/bin/sh run.sh {RUNTIME}/sbin/launchd_sim {U1}"
    plan = plan_lowdisk(3 * GB, 15 * GB, parse_booted(SIMCTL_JSON), [line])
    assert [s.udid for s in plan["shutdown"]] == [U2]
    assert external_command_lines([ProcInfo(5, 1, 1.0, line, 501)]) == [line]


def test_refresh_states_marks_a_simulator_booted_since_the_first_listing() -> None:
    first = [Sim(U1, "A", "/d/1", "Shutdown"), Sim(U3, "C", "/d/3", "Shutdown")]
    listing = json.dumps({"devices": {"rt": [{"udid": U1, "state": "Booted"}, {"udid": U3, "state": "Shutdown"}]}})
    assert [d.state for d in refresh_states(first, listing)] == ["Booted", "Shutdown"]
    assert [d.state for d in refresh_states(first, None)] == ["unknown", "unknown"]
    assert [d.state for d in refresh_states(first, "not json")] == ["unknown", "unknown"]
    assert [d.state for d in refresh_states(first, json.dumps({"devices": {}}))] == ["unknown", "unknown"]
    assert refresh_states(first, listing)[0].data_path == "/d/1"


def test_parse_devices_carries_state_and_data_path() -> None:
    listing = json.dumps({"devices": {"rt": [
        {"udid": U1, "name": "A", "state": "Booted", "dataPath": "/d/1"},
        {"udid": U3, "name": "C", "state": "Shutdown", "dataPath": "/d/3"}]}})
    a, c = parse_devices(listing)
    assert (a.state, a.data_path, c.state, c.data_path) == ("Booted", "/d/1", "Shutdown", "/d/3")


def _device(tmp_path: Path, udid: str = U3) -> tuple[Path, Path]:
    data = tmp_path / "LocalDevices" / udid / "data"
    store = data / "Library" / "Application Support" / "PRBPosterExtensionDataStore"
    (store / "sub" / "deep").mkdir(parents=True)
    (store / "a.bin").write_bytes(b"x" * 1000)
    (store / "sub" / "deep" / "b.bin").write_bytes(b"y" * 500)
    (data / "Library" / "Application Support" / "keep.txt").write_text("app data")
    return data, store


def test_clear_poster_store_empties_contents_and_keeps_the_directory(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    row = clear_poster_store(Sim(U3, "C", str(data), "Shutdown"), dry_run=False)
    assert row["action"] == "cleared" and row["bytes"] >= 1500
    assert store.is_dir() and list(store.iterdir()) == []
    assert (store.parent / "keep.txt").read_text() == "app data"


def test_clear_poster_store_dry_run_removes_nothing(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    row = clear_poster_store(Sim(U3, "C", str(data), "Shutdown"), dry_run=True)
    assert row["action"] == "would_clear" and row["bytes"] >= 1500
    assert (store / "a.bin").exists()


def test_clear_poster_store_never_touches_a_booted_simulator(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    row = clear_poster_store(Sim(U3, "C", str(data), "Booted"), dry_run=False)
    assert (row["action"], row["reason"]) == ("kept", "booted")
    assert (store / "a.bin").exists()


def test_clear_poster_store_refuses_a_symlinked_store(tmp_path: Path) -> None:
    data = tmp_path / "d" / "data"
    support = data / "Library" / "Application Support"
    support.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious").write_text("keep")
    (support / "PRBPosterExtensionDataStore").symlink_to(victim)
    row = clear_poster_store(Sim(U3, "C", str(data), "Shutdown"), dry_run=False)
    assert row["action"] == "kept" and row["reason"] == "unsafe_path"
    assert (victim / "precious").exists()


def test_clear_poster_store_unlinks_inner_symlink_without_following_it(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious").write_text("keep")
    (store / "link").symlink_to(victim)
    row = clear_poster_store(Sim(U3, "C", str(data), "Shutdown"), dry_run=False)
    assert row["action"] == "cleared" and not (store / "link").is_symlink()
    assert (victim / "precious").exists()


def test_clear_poster_store_missing_or_empty_path_is_kept(tmp_path: Path) -> None:
    assert clear_poster_store(Sim(U3, "C", "", "Shutdown"), dry_run=False)["reason"] == "no_data_path"
    row = clear_poster_store(Sim(U3, "C", str(tmp_path / "none"), "Shutdown"), dry_run=False)
    assert (row["action"], row["reason"]) == ("kept", "no_store")


def test_lowdisk_clears_stores_of_shutdown_sims_only_when_low(tmp_path: Path) -> None:
    data, store = _device(tmp_path)
    booted_data, booted_store = _device(tmp_path / "b", U1)
    devices = [Sim(U3, "C", str(data), "Shutdown"), Sim(U1, "A", str(booted_data), "Booted")]
    ref = [f"xcodebuild -destination id={U1}"]
    ok = sweep_lowdisk(min_free_gb=15, dry_run=False, platform="darwin", free_bytes=50 * GB,
                       booted=[devices[1]], devices=devices, command_lines=ref)
    assert (store / "a.bin").exists() and ok["low"] is False
    out = sweep_lowdisk(min_free_gb=15, dry_run=False, platform="darwin", free_bytes=2 * GB,
                        booted=[devices[1]], devices=devices, command_lines=ref)
    rows = {r["udid"]: r for r in out["poster_stores"]}
    assert rows[U3]["action"] == "cleared" and rows[U1]["action"] == "kept" and rows[U1]["reason"] == "referenced_by_process"
    assert list(store.iterdir()) == [] and (booted_store / "a.bin").exists()


def test_lowdisk_dry_run_reports_would_clear_for_sims_it_would_shut_down(tmp_path: Path) -> None:
    data, store = _device(tmp_path, U1)
    sim = Sim(U1, "A", str(data), "Booted")
    out = sweep_lowdisk(min_free_gb=15, dry_run=True, platform="darwin", free_bytes=2 * GB,
                        booted=[sim], devices=[sim], command_lines=[])
    assert [r["action"] for r in out["simulators"]] == ["would_shutdown"]
    assert [r["action"] for r in out["poster_stores"]] == ["would_clear"]
    assert (store / "a.bin").exists()


@pytest.mark.skipif(sys.platform != "darwin" or shutil.which("xcrun") is None, reason="needs macOS with Xcode")
def test_real_simctl_listing_parses() -> None:
    out = subprocess.run(["xcrun", "simctl", "list", "devices", "booted", "-j"], capture_output=True,
                         text=True, check=True).stdout
    assert isinstance(parse_booted(out), list)


# --- ownership / trust guards (a local attacker can forge ps text) -----------------------------------

def test_a_postmaster_owned_by_another_uid_is_kept(tmp_path):
    datadir = tmp_path / "x-pg-1"
    procs = [_proc(10, 1, f"/tmp/evil/postgres -D {datadir}", uid=os.getuid() + 1)]
    [row] = plan_orphan_postgres(procs, [tmp_path], HOUR)
    assert (row["action"], row["reason"]) == ("kept", "foreign_owner")


def test_list_processes_records_the_owning_uid():
    from herdr_engineering.machine_hygiene import list_processes
    mine = [p for p in list_processes() if p.pid == os.getpid()]
    assert mine and mine[0].uid == os.getuid()


def _exe(directory: Path, mode: int = 0o755) -> Path:
    directory.mkdir(exist_ok=True)
    binary = directory / "pg_ctl"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(mode)
    return binary


def test_an_executable_of_ours_in_a_private_dir_is_trusted(tmp_path):
    (tmp_path / "bin").mkdir(mode=0o755)
    assert untrusted_executable(_exe(tmp_path / "bin")) == ""


def test_an_executable_in_a_world_writable_dir_is_refused(tmp_path):
    binary = _exe(tmp_path / "bin")
    binary.parent.chmod(0o777)
    assert untrusted_executable(binary) == "writable_by_others"


def test_a_group_writable_executable_is_refused(tmp_path):
    assert untrusted_executable(_exe(tmp_path / "bin", 0o775)) == "writable_by_others"


@pytest.mark.skipif(os.getuid() == 0, reason="root-owned files are trusted for every uid by design")
def test_an_executable_for_another_uid_is_refused(tmp_path):
    binary = _exe(tmp_path / "bin")
    # the same real file judged as if a different, non-root user were running: it is foreign to them
    assert untrusted_executable(binary, uid=os.getuid() + 1) == "foreign_owner"


def test_a_root_owned_system_binary_is_trusted():
    assert untrusted_executable(Path("/bin/ls")) == ""


def test_a_missing_or_non_executable_file_is_refused(tmp_path):
    assert untrusted_executable(tmp_path / "nope") == "unreadable"
    (tmp_path / "plain").write_text("x")
    (tmp_path / "plain").chmod(0o644)
    assert untrusted_executable(tmp_path / "plain") == "not_executable"


def _datadir(path: Path) -> Path:
    path.mkdir()
    (path / "PG_VERSION").write_text("16\n")
    (path / "postmaster.pid").write_text("1\n")
    return path


def test_our_data_dir_passes_and_a_foreign_owned_one_is_refused(tmp_path):
    datadir = _datadir(tmp_path / "x-pg-1")
    assert untrusted_data_dir(datadir) == ""
    assert untrusted_data_dir(datadir, uid=os.getuid() + 1) == "foreign_owner"
    # a real directory some other uid owns: never ours. Which system dirs those are depends on the
    # host (CI images can own /usr as the test user), so pick one by measuring.
    foreign = next((p for p in map(Path, ("/usr", "/etc", "/var", "/"))
                    if p.is_dir() and not p.is_symlink() and p.lstat().st_uid != os.getuid()), None)
    if foreign is None:
        pytest.skip("no directory owned by another uid on this host")
    assert untrusted_data_dir(foreign) == "foreign_owner"


def test_a_symlinked_or_incomplete_data_dir_is_refused(tmp_path):
    datadir = _datadir(tmp_path / "x-pg-1")
    link = tmp_path / "x-pg-link"
    link.symlink_to(datadir)
    assert untrusted_data_dir(link) == "not_a_data_dir"
    (datadir / "postmaster.pid").unlink()
    assert untrusted_data_dir(datadir) == "not_a_data_dir"
    (datadir / "postmaster.pid").symlink_to(datadir / "PG_VERSION")
    assert untrusted_data_dir(datadir) == "not_a_data_dir"
