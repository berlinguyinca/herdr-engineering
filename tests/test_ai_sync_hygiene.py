"""``ai-sync`` disk-hygiene job: prunes ~/.ai-sync-backups snapshots. Real directories and processes."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from herdr_engineering.disk_hygiene import Policy, load_policy, run
from herdr_engineering.machine_hygiene import sweep_ai_sync

NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H-%M-%S-") + f"{when.microsecond // 1000:03d}Z"


def snap(root: Path, days_old: float, now: datetime = NOW) -> Path:
    path = root / stamp(now - timedelta(days=days_old))
    (path / "claude").mkdir(parents=True)
    (path / "claude" / "settings.json").write_text("{}")
    return path


def sweep(root: Path, *, keep: int = 0, max_age_days: float = 7, dry_run: bool = False) -> dict:
    return sweep_ai_sync(root, max_age_days=max_age_days, keep=keep, dry_run=dry_run,
                         now=NOW.timestamp())


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / ".ai-sync-backups"
    path.mkdir()
    return path


def test_removes_only_snapshots_older_than_the_cutoff_by_name_not_mtime(root: Path) -> None:
    old, edge, young = snap(root, 7.01), snap(root, 7), snap(root, 6.99)  # all have a fresh mtime
    out = sweep(root)
    assert [p.exists() for p in (old, edge, young)] == [False, True, True]
    assert out["job"] == "ai-sync" and out["status"] == "ok"
    assert (out["removed"], out["kept"]) == (1, 2)
    assert out["items"] == [{"path": str(old), "action": "removed", "reason": "expired"}]


def test_newest_keep_snapshots_stay_whatever_their_age(root: Path) -> None:
    snaps = [snap(root, days) for days in (40, 30, 20, 10)]  # oldest first
    out = sweep(root, keep=3)
    assert [p.exists() for p in snaps] == [False, True, True, True]
    assert (out["removed"], out["kept"]) == (1, 3)


def test_keep_larger_than_the_count_removes_nothing(root: Path) -> None:
    old = snap(root, 100)
    assert sweep(root, keep=20)["removed"] == 0 and old.exists()


@pytest.mark.parametrize("name", [
    "notes", "2020-01-01", "2020-01-01T00-00-00Z", "2020-01-01T00-00-00-000",
    "2020-01-01T00-00-00-000Z.bak", "x2020-01-01T00-00-00-000Z", "2020-01-01T00:00:00.000Z",
    "2020-02-30T00-00-00-000Z", "2020-13-01T00-00-00-000Z", "2020-01-01T25-00-00-000Z",
    "\u0662\u0660\u0662\u0660-01-01T00-00-00-000Z",
])
def test_other_names_and_impossible_dates_are_never_touched(root: Path, name: str) -> None:
    (root / name).mkdir()
    out = sweep(root)
    assert (root / name).exists() and (out["removed"], out["kept"], out["items"]) == (0, 0, [])


def test_future_snapshot_is_never_removed(root: Path) -> None:
    future = snap(root, -400)
    out = sweep(root, max_age_days=0)
    assert future.exists() and (out["removed"], out["kept"]) == (0, 1)


def test_symlinked_snapshot_and_files_are_never_touched(root: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = snap(elsewhere, 100)
    link = root / target.name
    link.symlink_to(target)
    file = root / stamp(NOW - timedelta(days=90))
    file.write_text("x")
    nested = root / "other" / stamp(NOW - timedelta(days=90))
    nested.mkdir(parents=True)
    out = sweep(root)
    assert link.is_symlink() and (target / "claude" / "settings.json").exists()
    assert file.exists() and nested.exists() and out["removed"] == 0


def test_dry_run_reports_and_removes_nothing(root: Path) -> None:
    old = snap(root, 30)
    out = sweep(root, dry_run=True)
    assert old.exists() and out["status"] == "dry_run" and out["removed"] == 1
    assert out["items"][0]["action"] == "would_remove"


def test_missing_root_is_skipped(tmp_path: Path) -> None:
    out = sweep(tmp_path / "nope")
    assert out == {"job": "ai-sync", "status": "skipped", "reason": "no_backups_dir"}


def test_snapshot_a_process_is_working_in_is_kept(root: Path) -> None:
    busy, idle = snap(root, 30), snap(root, 29)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=busy)
    try:
        time.sleep(0.3)
        out = sweep(root)
    finally:
        holder.kill()
        holder.wait()
    assert busy.exists() and not idle.exists()
    assert {r["path"]: r["reason"] for r in out["items"] if r["action"] == "kept"} == {str(busy): "in_use"}
    assert (out["removed"], out["kept"]) == (1, 1)


def test_config_defaults_values_and_opt_out() -> None:
    p = load_policy({})
    assert (p.ai_sync, p.ai_sync_max_age_days, p.ai_sync_keep) == (True, 7, 20)
    p = load_policy({"ai_sync": {"max_age_days": 3, "keep": 0}})
    assert (p.ai_sync_max_age_days, p.ai_sync_keep, p.config_error) == (3, 0, "")
    for cfg in ({"ai_sync": False}, {"ai_sync": {"enabled": False}}):
        p = load_policy(cfg)
        assert not p.ai_sync and p.tmp and not p.config_error


@pytest.mark.parametrize("cfg", [
    {"ai_sync": "no"}, {"ai_sync": {"enable": False}}, {"ai_sync": {"enabled": "false"}},
    {"ai_sync": {"max_age_days": -1}}, {"ai_sync": {"max_age_days": "7"}}, {"ai_sync": {"keep": -1}},
    {"ai_sync": {"keep": 1.5}}, {"ai_sync": {"keep": True}}, {"ai-sync": False},
    {"ai_sync": {"max_age_days": float("nan")}}, {"ai_sync": {"max_age_days": float("inf")}},
    {"worktree_ttl_days": float("nan")}, {"ai_sync": {"max_age_days": 10**400}},
])
def test_bad_config_fails_closed(cfg: dict) -> None:
    p = load_policy(cfg)
    assert p.config_error and not p.ai_sync
    assert run(p)["status"] == "config_unreadable"


def test_only_ai_sync_sweeps_the_home_backups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    backups = tmp_path / ".ai-sync-backups"
    backups.mkdir()
    old = snap(backups, 30, now=datetime.now(UTC))
    out = run(Policy(ai_sync_keep=0), only="ai-sync")
    assert [(j["job"], j["removed"]) for j in out["jobs"]] == [("ai-sync", 1)] and not old.exists()


def test_disabled_job_does_not_run() -> None:
    assert run(Policy(ai_sync=False), only="ai-sync")["jobs"] == []


def test_cli_accepts_only_ai_sync_and_status_reports_it(tmp_path: Path) -> None:
    old = tmp_path / ".ai-sync-backups" / "2020-01-01T00-00-00-000Z"
    old.mkdir(parents=True)
    config = tmp_path / ".config" / "herdr-engineering" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("disk_hygiene:\n  ai_sync: {keep: 0}\n")

    def cli(*args: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-m", "herdr_engineering.cli", "disk-hygiene", *args, "--json"],
            capture_output=True, text=True, check=False, cwd=Path(__file__).resolve().parent.parent,
            env={**os.environ, "HOME": str(tmp_path), "HERDR_ENGINEERING_STATE": str(tmp_path / "state"),
                 "HERDR_ENGINEERING_CONFIG": str(config)})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    assert '"ai_sync": true' in cli("status")
    assert '"job": "ai-sync"' in cli("run", "--only", "ai-sync")
    assert not old.exists()
