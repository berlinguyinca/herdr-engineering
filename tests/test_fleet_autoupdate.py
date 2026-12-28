"""Unattended updates report refused preconditions as skips and serialize invocations."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """An unattended-update test must never read or record the developer's real state."""
    monkeypatch.delenv("FLEET_INVENTORY", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never read the real pin file


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / ".gitignore").write_text("ansible/inventory/\n")
    subprocess.run(["git", "-C", str(root), "add", ".gitignore"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "Initial"], check=True, capture_output=True)
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(root))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (root / ".git/info/exclude").write_text("ansible/inventory/\n")
    (root / "ansible/inventory").mkdir(parents=True)
    (root / "ansible/inventory/hosts.yml").write_text("private inventory")
    return root


@pytest.mark.parametrize("dirty", ["tracked", "untracked"])
def test_dirty_checkout_is_a_reported_skip_not_a_failure(checkout, dirty, capsys):
    """Local work is never touched, and a refused update must not look like a broken timer."""
    from herdr_engineering import fleet_autoupdate

    (checkout / (".gitignore" if dirty == "tracked" else "notes.txt")).write_text("local work")
    with patch.object(fleet_autoupdate, "fleet_update") as update:
        assert fleet_autoupdate.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["skipped"] is True
    assert "dirty" in report["reason"]
    assert report["detail"]["dirty_paths"] == 1
    assert report["detail"]["tracked_changes"] == (1 if dirty == "tracked" else 0)
    assert report["detail"]["examples"]
    assert "clean checkout" in report["detail"]["hint"]
    update.assert_not_called()
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "skipped" and recorded["skipped"] is True
    assert "dirty" in recorded["reason"]


def test_non_main_checkout_is_a_reported_skip(checkout, capsys):
    from herdr_engineering import fleet_autoupdate

    subprocess.run(["git", "-C", str(checkout), "checkout", "-b", "feature"], check=True, capture_output=True)
    with patch.object(fleet_autoupdate, "fleet_update") as update:
        assert fleet_autoupdate.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["skipped"] is True
    assert "main branch" in report["reason"] and report["detail"]["branch"] == "feature"
    update.assert_not_called()
    assert fleet_autoupdate.read_state()["outcome"] == "skipped"


def test_success_allows_ignored_inventory_and_records_the_revision(checkout, capsys):
    from herdr_engineering import fleet_autoupdate

    inventory = checkout / "ansible" / "inventory"
    inventory.mkdir(parents=True, exist_ok=True)
    (inventory / "hosts.yml").write_text("private inventory")
    result = {"ok": True, "steps": {"fleet_sync": {"rc": 0}}}
    with patch.object(fleet_autoupdate, "fleet_update", return_value=result) as update:
        assert fleet_autoupdate.main() == 0
    update.assert_called_once_with()
    assert json.loads(capsys.readouterr().out) == result
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "updated" and recorded["ok"] is True
    assert recorded["last_run"] and recorded["revision"] is None


def test_update_failure_has_nonzero_exit_and_is_recorded(checkout, capsys):
    from herdr_engineering import fleet_autoupdate

    result = {"ok": False, "steps": {"fleet_sync": {"rc": 2}}, "error": "fleet sync failed"}
    with patch.object(fleet_autoupdate, "fleet_update", return_value=result):
        assert fleet_autoupdate.main() == 1
    assert json.loads(capsys.readouterr().out) == result
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "failed" and recorded["ok"] is False
    assert recorded["reason"] == "fleet sync failed"


def test_overlapping_timer_is_rejected(checkout, tmp_path, capsys):
    from herdr_engineering import fleet_autoupdate

    lock_path = tmp_path / "state" / "herdr-engineering" / "fleet-auto-update.lock"
    lock_path.parent.mkdir(parents=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(fleet_autoupdate, "fleet_update") as update:
            assert fleet_autoupdate.main() == 1
    assert "running" in json.loads(capsys.readouterr().out)["error"]
    update.assert_not_called()


def test_missing_repository_setting_fails_closed(monkeypatch, capsys):
    from herdr_engineering import fleet_autoupdate

    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    with patch.object(fleet_autoupdate, "fleet_update") as update:
        assert fleet_autoupdate.main() == 1
    assert "HERDR_ENGINEERING_REPO" in json.loads(capsys.readouterr().out)["error"]
    update.assert_not_called()


def test_run_update_refuses_the_sentinel_form_python_m_actually_produces(checkout, monkeypatch,
                                                                        capsys):
    """`python -m` leaves `sys.path[0] == ""`; that sentinel is the working directory.

    This is the shape bender's unit produced (`WorkingDirectory=<checkout>` + `-m`). The first version
    of `shadowed()` returned False for an empty entry, so the real invocation went past the guard -
    caught by running the new code in a clean main checkout on bender, not by the unit tests.
    """
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    monkeypatch.setattr(fleet_autoupdate, "package_root", lambda: checkout)
    monkeypatch.setattr(fleet_autoupdate, "ENTRY_PATH_ZERO", "")
    monkeypatch.chdir(checkout)
    with patch.object(fleet_autoupdate, "fleet_update") as update:
        assert fleet_autoupdate.main() == 1
    assert "checkout it would update" in json.loads(capsys.readouterr().out)["error"]
    update.assert_not_called()


def test_importing_fleet_leaves_sys_path_zero_alone():
    """`herdr_engineering.fleet` no longer inserts `<checkout>/scripts` into `sys.path`.

    The shadowing guard reads `_entry.PATH_ZERO` (captured at start-up); it must still name where
    the interpreter began after `.fleet` is imported. Proven in a fresh interpreter.
    """
    from pathlib import Path

    from herdr_engineering import fleet_autoupdate

    checkout = Path(fleet_autoupdate.__file__).resolve().parent.parent
    probe = subprocess.run(
        [sys.executable, "-c",
         "import herdr_engineering._entry as e, herdr_engineering.fleet, sys;"
         "print(e.PATH_ZERO or '<cwd-sentinel>'); print(sys.path[0] or '<cwd-sentinel>')"],
        cwd=str(checkout), capture_output=True, text=True, check=True)
    captured, after = probe.stdout.split()
    assert captured == after
    assert not after.endswith("scripts")


def test_every_run_records_which_code_executed_it(checkout, capsys, monkeypatch):
    """The state file says which code performed the update, and whether that was the checkout."""
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True}):
        assert fleet_autoupdate.main() == 0
    capsys.readouterr()

    runner = fleet_autoupdate.read_state()["detail"]
    assert runner["runner_module"] == str(fleet_autoupdate.package_root())
    assert runner["runner_is_checkout"] is False


def test_a_skip_records_the_runner_too(checkout, capsys, monkeypatch):
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    subprocess.run(["git", "-C", str(checkout), "checkout", "-b", "feature"],
                   check=True, capture_output=True)
    with patch.object(fleet_autoupdate, "fleet_update") as update:
        assert fleet_autoupdate.main() == 0
    capsys.readouterr()
    update.assert_not_called()

    detail = fleet_autoupdate.read_state()["detail"]
    assert detail["branch"] == "feature"
    assert detail["runner_is_checkout"] is False


def test_editable_controller_runs_and_says_so(checkout, capsys, monkeypatch):
    """An editable install of the checkout is the other route to running its own code (bender).

    Not refused - for a clean checkout the fast-forward updates the code the next run uses - but it
    must be visible in the record, because it is why a dirty checkout stays permanently self-blocking.
    """
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    monkeypatch.setattr(fleet_autoupdate, "package_root", lambda: checkout)
    with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True}) as update:
        assert fleet_autoupdate.main() == 0
    capsys.readouterr()
    update.assert_called_once_with()

    runner = fleet_autoupdate.read_state()["detail"]
    assert runner["runner_is_checkout"] is True
    assert runner["runner_module"] == str(checkout)


def test_installer_renders_explicit_checkout_and_interpreter_without_enabling(tmp_path):
    source = Path(__file__).resolve().parents[1]
    root = tmp_path / 'checkout space %n $here "quote"'
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for name in ("fleet-auto-update.sh", "herdr-eng-fleet-update.service", "herdr-eng-fleet-update.timer"):
        shutil.copy(source / "scripts" / name, scripts / name)
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "config")}
    subprocess.run(["bash", str(scripts / "fleet-auto-update.sh"), "--no-enable"], env=env, check=True)
    unit_dir = tmp_path / "config" / "systemd" / "user"
    service = (unit_dir / "herdr-eng-fleet-update.service").read_text()
    assert 'Environment="HERDR_ENGINEERING_REPO=' in service
    assert '%%n $here \\"quote\\"' in service
    assert '%%n $$here \\"quote\\"/.venv/bin/python" -m herdr_engineering.fleet_autoupdate' in service
    assert 'Environment="PATH=' in service
    timer = (unit_dir / "herdr-eng-fleet-update.timer").read_text()
    assert "OnCalendar=*-*-* 11:59:00" in timer
    assert "Persistent=true" in timer
    assert "RandomizedDelaySec=0" in timer
    if shutil.which("systemd-analyze"):
        validation = subprocess.run(
            ["systemd-analyze", "--user", "verify", str(unit_dir / "herdr-eng-fleet-update.service"),
             str(unit_dir / "herdr-eng-fleet-update.timer")],
            capture_output=True, text=True,
        )
        # Environment-gated: `systemd-analyze --user` needs a user manager it
        # can initialize (bus/runtime dir). On hosts where that is unavailable
        # it fails with "Failed to initialize manager" / "Failed to lookup
        # RuntimeDirectory" even for valid units -- skip the verification
        # there; the rendered-unit assertions above still run.
        stderr = validation.stderr or ""
        if "Failed to initialize manager" in stderr or "Failed to lookup RuntimeDirectory" in stderr:
            pytest.skip("user systemd manager unavailable for systemd-analyze verify")
        assert validation.returncode == 0, stderr


def test_service_working_directory_stays_outside_the_checkout():
    """Issue #584: `python -m` puts the working directory first on sys.path.

    The repository is flat-layout, so `WorkingDirectory=<checkout>` makes the timer import the
    checkout instead of the installed build - and then the updater a host needs is the code the
    checkout is too far behind (or too dirty) to receive.
    """
    source = Path(__file__).resolve().parents[1]
    text = (source / "scripts/herdr-eng-fleet-update.service").read_text()
    assert "WorkingDirectory=%h" in text
    # Nothing may re-inject the checkout as the working directory.
    assert "__REPO__" not in text
    assert "WorkingDirectory=__" not in text


def test_shadowing_is_only_cwd_shadowing():
    from herdr_engineering.fleet_autoupdate import shadowed

    target = Path("/srv/controller")
    assert shadowed(target, "/srv/controller", target) is True
    # An editable install of the same checkout reached through the console script keeps its own
    # interpreter directory first on sys.path; that is the operator's choice, not shadowing.
    assert shadowed(target, "/home/operator/.local/bin", target) is False
    # Running the installed build from inside the checkout is also fine.
    assert shadowed(Path("/opt/herdr-engineering"), "/srv/controller", target) is False
    # A sentinel sys.path[0] means the current directory; under pytest that is not /srv/controller.
    # (Its cwd-dependence is pinned in the next test - the first predicate excused the sentinel
    # altogether, and the sentinel is the shape `python -m` actually produces.)
    assert shadowed(target, "", target) is False


def test_the_sentinel_sys_path_entry_is_the_working_directory(tmp_path, monkeypatch):
    """`python -m` puts the sentinel `""` at `sys.path[0]`, and that sentinel means the cwd.

    Read back on bender with the new code in a clean main checkout: `-m herdr_engineering.fleet_autoupdate`
    ran with `sys.path[0] == ''` and the package inside the checkout, and the first version of
    `shadowed()` answered "not shadowing" - so the guard existed while the production shape walked past
    it. The predicate must resolve the sentinel against the process working directory.
    """
    from herdr_engineering.fleet_autoupdate import shadowed

    target = (tmp_path / "controller").resolve()
    target.mkdir()

    monkeypatch.chdir(target)
    assert shadowed(target, "", target) is True                    # -m from inside the checkout
    monkeypatch.chdir(tmp_path)
    assert shadowed(target, "", target) is False                   # -m from a neutral directory
    assert shadowed(target, str(target), target) is True           # cwd spelled absolutely
    assert shadowed(target, str(tmp_path / "bin"), target) is False  # console script


def test_run_update_refuses_to_update_the_checkout_it_imported(checkout, monkeypatch, tmp_path,
                                                               capsys):
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    monkeypatch.setattr(fleet_autoupdate, "package_root", lambda: checkout)
    monkeypatch.setattr(fleet_autoupdate, "ENTRY_PATH_ZERO", str(checkout))
    with patch.object(fleet_autoupdate, "fleet_update") as update:
        assert fleet_autoupdate.main() == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert "checkout it would update" in error
    assert "herdr-eng fleet update" in error
    update.assert_not_called()
    # Refused before any work: no lock file, no state recorded as a fleet change.
    assert not (tmp_path / "state" / "herdr-engineering" / "fleet-auto-update.lock").exists()


def test_a_parity_failure_records_which_host_failed(checkout, capsys, monkeypatch):
    """`unattended update failed: None` told the operator nothing.

    The 2026-11-04 run on bender deployed to all three hosts (`fleet_sync` rc 0, status rc 0) and
    failed only the parity check on one host's agent state. That report has no `error` key, so the
    recorded reason was null and `herdr-eng memory doctor` printed `unattended update failed: None`.
    """
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    report = {
        "ok": False,
        "revision": "3c1946abd8b6c6a89390257fe88d88d23520992b",
        "steps": {
            "fleet_sync": {"ok": True, "rc": 0},
            "revision_parity": {"ok": False, "invalid_hosts": ["mac"], "mismatched_hosts": []},
        },
    }
    with patch.object(fleet_autoupdate, "fleet_update", return_value=report):
        assert fleet_autoupdate.main() == 1
    capsys.readouterr()

    state = fleet_autoupdate.read_state()
    assert state["outcome"] == "failed"
    assert state["reason"] is not None, "a failure must never record a null reason"
    assert "mac" in state["reason"]
    assert state["revision"] == report["revision"]


def test_a_failure_with_no_detail_at_all_still_says_so(checkout, capsys, monkeypatch):
    from herdr_engineering import fleet_autoupdate

    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(checkout))
    with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": False}):
        assert fleet_autoupdate.main() == 1
    capsys.readouterr()
    assert fleet_autoupdate.read_state()["reason"] == "fleet update failed without reporting a reason"


# --- #844: the daily unit drains the Pi runtime rollout ----------------------

PIN = "1" * 40
PLAN_ID = "2" * 32


def test_daily_unit_resumes_unfinished_rollout_for_pinned_revision(checkout, monkeypatch, capsys):
    from contextlib import ExitStack

    from herdr_engineering import fleet_autoupdate, fleet_rollout

    plan = {"id": PLAN_ID, "revision": PIN, "inventory": str(checkout / "ansible/inventory/hosts.yml"),
            "status": "pending"}
    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    started = []
    with ExitStack() as stack:
        stack.enter_context(patch.object(
            fleet_autoupdate, "fleet_update", return_value={"ok": True, "steps": {}}))
        stack.enter_context(patch.object(fleet_rollout, "read_pin", return_value=PIN))
        stack.enter_context(patch.object(fleet_rollout, "latest_unfinished", return_value=plan))
        stack.enter_context(patch.object(fleet_rollout, "create_rollout"))
        stack.enter_context(patch.object(fleet_rollout, "inventory_targets"))
        stack.enter_context(patch.object(fleet_rollout, "prune_settled", return_value=[]))
        stack.enter_context(patch.object(
            fleet_rollout, "run_rollout",
            side_effect=lambda store, rollout_id, **kw: started.append((rollout_id, kw))
            or {"id": rollout_id, "status": "pending", "runner": {"status": "max_passes"}}))
        assert fleet_autoupdate.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pi_rollout"]["id"] == PLAN_ID
    assert out["pi_rollout"]["runner"] == "max_passes"
    assert started == [(PLAN_ID, {"interval_seconds": 30, "max_passes": 3})]
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "updated"
    assert recorded["detail"]["pi_rollout"]["id"] == PLAN_ID


def test_daily_unit_skips_pi_rollout_without_pin(checkout, monkeypatch, capsys):
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.delenv("HERDR_PI_ROLLOUT_REVISION", raising=False)
    with patch.object(fleet_rollout, "read_pin", return_value=None) as read_pin, \
         patch.object(fleet_rollout, "latest_unfinished") as latest, \
         patch.object(fleet_rollout, "run_rollout") as run, \
         patch.object(fleet_rollout, "create_rollout") as create:
        with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True, "steps": {}}):
            assert fleet_autoupdate.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pi_rollout"]["status"] == "skipped"
    assert "pi-rollout-revision" in out["pi_rollout"]["reason"]
    read_pin.assert_called_once()
    latest.assert_not_called()
    run.assert_not_called()
    create.assert_not_called()
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "updated" and recorded["detail"]["pi_rollout"]["status"] == "skipped"


def test_daily_unit_skips_pi_rollout_on_pin_mismatch(checkout, monkeypatch, capsys):
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    other = {"id": "3" * 32, "revision": "4" * 40, "status": "pending"}
    with patch.object(fleet_rollout, "latest_unfinished", return_value=other), \
         patch.object(fleet_rollout, "run_rollout") as run, \
         patch.object(fleet_rollout, "create_rollout") as create:
        with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True, "steps": {}}):
            assert fleet_autoupdate.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pi_rollout"]["status"] == "skipped"
    assert other["id"] in out["pi_rollout"]["reason"]
    assert "abandon" in out["pi_rollout"]["reason"]
    run.assert_not_called()
    create.assert_not_called()


def test_daily_unit_mints_plan_for_pin_when_nothing_unfinished(checkout, monkeypatch, capsys):
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    started = []
    with patch.object(fleet_rollout, "latest_unfinished", return_value=None), \
         patch.object(fleet_rollout, "list_rollouts", return_value=[]), \
         patch.object(fleet_rollout, "prune_settled", return_value=[]), \
         patch.object(fleet_rollout, "run_rollout",
                      side_effect=lambda store, rollout_id, **kw: started.append(rollout_id)
                      or {"id": rollout_id, "status": "pending", "runner": {"status": "running"}}) as run, \
         patch.object(fleet_rollout, "create_rollout",
                      return_value={"id": PLAN_ID, "revision": PIN, "status": "planned"}) as create, \
         patch.object(fleet_rollout, "inventory_targets",
                      return_value=[{"host": "bender", "sshTarget": "bender", "port": 22, "local": True}]) as targets:
        with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True, "steps": {}}):
            assert fleet_autoupdate.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["pi_rollout"]["id"] == PLAN_ID
    assert started == [PLAN_ID]
    run.assert_called_once()
    create.assert_called_once()
    assert create.call_args.args[1] == PIN
    assert create.call_args.kwargs["inventory"] == checkout / "ansible" / "inventory" / "hosts.yml"
    targets.assert_called_once_with(checkout / "ansible" / "inventory" / "hosts.yml", None)


def test_daily_unit_skips_pi_step_when_controller_update_not_ok(checkout, capsys):
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    with patch.object(fleet_autoupdate, "fleet_update",
                      return_value={"ok": False, "error": "parity failed", "steps": {}}), \
         patch.object(fleet_rollout, "read_pin") as read_pin:
        assert fleet_autoupdate.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["pi_rollout"]["status"] == "skipped"
    assert "controller update not ok" in out["pi_rollout"]["reason"]
    read_pin.assert_not_called()
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "failed"
    assert recorded["detail"]["pi_rollout"]["status"] == "skipped"


def test_daily_unit_skips_when_another_driver_holds_the_rollout_lock(checkout, monkeypatch, capsys):
    """Lock contention from a concurrent `fleet rollout run` is time, not a failure (#844)."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    plan = {"id": PLAN_ID, "revision": PIN, "inventory": str(checkout / "ansible/inventory/hosts.yml"),
            "status": "pending"}
    with patch.object(fleet_rollout, "latest_unfinished", return_value=plan), \
         patch.object(fleet_rollout, "run_rollout",
                      side_effect=BlockingIOError(11, "Resource temporarily unavailable")), \
         patch.object(fleet_autoupdate, "fleet_update",
                      return_value={"ok": True, "revision": "d" * 40, "steps": {}}):
        assert fleet_autoupdate.main() == 0  # the run stays green
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pi_rollout"]["status"] == "skipped"
    assert "holds the lock" in out["pi_rollout"]["reason"]
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "updated"


def test_daily_unit_keeps_controller_update_when_rollout_drain_errors(checkout, monkeypatch, capsys):
    """A drain error goes red but never discards the successful controller update (#844)."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    with patch.object(fleet_rollout, "latest_unfinished",
                      side_effect=ValueError("corrupt rollout record")), \
         patch.object(fleet_autoupdate, "fleet_update",
                      return_value={"ok": True, "revision": "d" * 40, "steps": {}}):
        assert fleet_autoupdate.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False  # the drain error turns the run red
    assert out["revision"] == "d" * 40  # ...but the controller update is preserved
    assert out["pi_rollout"]["status"] == "error"
    assert "corrupt rollout record" in out["pi_rollout"]["reason"]
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "failed"
    assert recorded["revision"] == "d" * 40
    assert "pi rollout step failed" in recorded["reason"]


def test_daily_unit_fails_closed_on_broken_pin(checkout, monkeypatch, capsys):
    """A mangled pin drains nothing; the run goes red but the update's revision survives."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", "not-a-sha")
    with patch.object(fleet_rollout, "read_pin",
                      side_effect=ValueError("HERDR_PI_ROLLOUT_REVISION must be a full lowercase 40-character commit SHA")):
        with patch.object(fleet_autoupdate, "fleet_update",
                          return_value={"ok": True, "revision": "d" * 40, "steps": {}}):
            assert fleet_autoupdate.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["revision"] == "d" * 40  # the controller update is preserved, not discarded
    assert out["pi_rollout"]["status"] == "error"
    assert "40-character" in out["pi_rollout"]["reason"]
    recorded = fleet_autoupdate.read_state()
    assert recorded["outcome"] == "failed"
    assert recorded["revision"] == "d" * 40
    assert "pi rollout step failed" in recorded["reason"]


@pytest.mark.parametrize("settled_status", ["complete", "abandoned"])
def test_daily_unit_never_remints_a_settled_pinned_revision(checkout, monkeypatch, capsys,
                                                            settled_status):
    """Night 2 after convergence must be a reported skip, not a nightly re-rollout (#844)."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    settled = {"id": PLAN_ID, "revision": PIN, "status": settled_status,
               "inventory": str(checkout / "ansible/inventory/hosts.yml"),
               "createdAt": "2026-11-01T00:00:00+00:00", "hosts": {"bender": {}}}
    with patch.object(fleet_rollout, "latest_unfinished", return_value=None), \
         patch.object(fleet_rollout, "list_rollouts", return_value=[settled]), \
         patch.object(fleet_rollout, "inventory_targets", return_value=[{"host": "bender"}]), \
         patch.object(fleet_rollout, "run_rollout") as run, \
         patch.object(fleet_rollout, "create_rollout") as create, \
         patch.object(fleet_rollout, "prune_settled") as prune:
        with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True, "steps": {}}):
            assert fleet_autoupdate.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pi_rollout"]["status"] == "skipped"
    assert out["pi_rollout"]["id"] == PLAN_ID
    assert settled_status in out["pi_rollout"]["reason"]
    run.assert_not_called()
    create.assert_not_called()
    prune.assert_not_called()  # nothing drained, nothing to prune


def test_daily_unit_keeps_drain_result_when_prune_is_locked(checkout, monkeypatch, capsys):
    """A busy rollout lock at prune time must not discard the pass that just succeeded."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", PIN)
    plan = {"id": PLAN_ID, "revision": PIN, "inventory": str(checkout / "ansible/inventory/hosts.yml"),
            "status": "complete"}
    with patch.object(fleet_rollout, "latest_unfinished", return_value=plan), \
         patch.object(fleet_rollout, "run_rollout",
                      return_value={"id": PLAN_ID, "status": "complete",
                                    "runner": {"status": "complete"}}), \
         patch.object(fleet_rollout, "prune_settled",
                      side_effect=BlockingIOError("another rollout driver holds the lock")):
        with patch.object(fleet_autoupdate, "fleet_update", return_value={"ok": True, "steps": {}}):
            assert fleet_autoupdate.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pi_rollout"]["status"] == "complete"
    assert "lock" in out["pi_rollout"]["prunedError"]


def test_daily_unit_mints_a_delta_plan_for_a_host_added_after_the_plan_settled(
        checkout, monkeypatch, tmp_path):
    """A settled plan never covers a host added to the inventory later; only that host drains."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    store = fleet_rollout.RolloutStore(tmp_path / "rollouts")
    old = [{"host": "bender", "sshTarget": "bender", "port": 22, "local": False}]
    settled = fleet_rollout.create_rollout(store, PIN, old, inventory=checkout / "ansible/inventory/hosts.yml")
    settled["status"] = "complete"
    store.write(settled)
    new = {"host": "newbox", "sshTarget": "newbox", "port": 22, "local": False}
    ran = []
    with patch.object(fleet_rollout, "inventory_targets", return_value=[*old, new]), \
         patch.object(fleet_rollout, "run_rollout",
                      side_effect=lambda s, rid, **kw: ran.append(rid) or {"status": "pending"}):
        first = fleet_autoupdate._drain_pinned_rollout(checkout, store, PIN)
    delta = store.read(ran[0])
    assert list(delta["hosts"]) == ["newbox"] and delta["id"] != settled["id"]
    assert first["id"] == delta["id"]
    delta["status"] = "complete"
    store.write(delta)
    with patch.object(fleet_rollout, "inventory_targets", return_value=[*old, new]):
        again = fleet_autoupdate._drain_pinned_rollout(checkout, store, PIN)
    assert again["status"] == "skipped"


def _targets(*hosts):
    return [{"host": h, "sshTarget": h, "port": 22, "local": False} for h in hosts]


def test_daily_unit_mints_a_delta_plan_even_when_the_newest_plan_was_abandoned(
        checkout, monkeypatch, tmp_path):
    """The newest settled plan's status must not decide whether a new host is covered."""
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    store = fleet_rollout.RolloutStore(tmp_path / "rollouts")
    full = fleet_rollout.create_rollout(store, PIN, _targets("bender", "beast"),
                                        inventory=checkout / "ansible/inventory/hosts.yml")
    full["status"] = "complete"
    full["createdAt"] = "2026-11-01T00:00:00+00:00"
    store.write(full)
    dropped = fleet_rollout.create_rollout(store, PIN, _targets("old"),
                                           inventory=checkout / "ansible/inventory/hosts.yml")
    dropped.update(status="abandoned", createdAt="2026-11-10T00:00:00+00:00")
    store.write(dropped)
    inventory = _targets("bender", "beast", "old", "newbox")
    ran = []
    with patch.object(fleet_rollout, "inventory_targets", return_value=inventory), \
         patch.object(fleet_rollout, "run_rollout",
                      side_effect=lambda s, rid, **kw: ran.append(rid) or {"status": "pending"}):
        report = fleet_autoupdate._drain_pinned_rollout(checkout, store, PIN)
    assert report["status"] == "pending" and report["id"] == ran[0]
    # Only the host no settled plan ever named is rolled; the abandoned host stays retired.
    assert list(store.read(ran[0])["hosts"]) == ["newbox"]


def test_pruning_cannot_cause_a_full_fleet_reroll(checkout, monkeypatch, tmp_path):
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    store = fleet_rollout.RolloutStore(tmp_path / "rollouts")
    full = fleet_rollout.create_rollout(store, PIN, _targets("bender", "beast"),
                                        inventory=checkout / "ansible/inventory/hosts.yml")
    full.update(status="complete", createdAt="2020-01-01T00:00:00+00:00")
    store.write(full)
    inventory = _targets("bender", "beast", "newbox")

    def finish(s, rid, **kw):
        plan = s.read(rid)
        plan["status"] = "complete"
        s.write(plan)
        return {"status": "complete", "runner": {"status": "complete"}}

    with patch.object(fleet_rollout, "inventory_targets", return_value=inventory), \
         patch.object(fleet_rollout, "run_rollout", side_effect=finish):
        first = fleet_autoupdate._drain_pinned_rollout(checkout, store, PIN)
    assert first["status"] == "complete"
    # The 2020 full plan is far past the horizon, yet it survived the prune that just ran.
    assert (store.root / (full["id"] + ".json")).exists()
    with patch.object(fleet_rollout, "inventory_targets", return_value=inventory):
        second = fleet_autoupdate._drain_pinned_rollout(checkout, store, PIN)
    assert second["status"] == "skipped"


ANSIBLE_OUT = (
    "TASK [Create dir] ****\nok: [mac]\nok: [beast]\n\n"
    "TASK [Install/enable the agent service from the refreshed checkout] ****\n"
    'fatal: [mac]: FAILED! => {"msg": "The command exited with a non-zero return code.", "rc": 1}\n'
    "changed: [beast]\n\nPLAY RECAP ****\nmac : ok=11 changed=2 failed=1\nbeast : ok=77 failed=0\n"
)


def test_failed_ansible_tasks_survive_a_long_run_and_name_host_and_task():
    from herdr_engineering.fleet import failed_ansible_tasks

    long_out = "ok: [beast]\n" * 2000 + ANSIBLE_OUT + "ok: [beast]\n" * 2000
    assert failed_ansible_tasks(long_out) == [
        "mac: Install/enable the agent service from the refreshed checkout: "
        "The command exited with a non-zero return code."]
    assert failed_ansible_tasks("ok: [beast]\n") == []


def test_a_fleet_sync_failure_is_reported_as_fleet_sync_not_parity():
    from herdr_engineering.fleet_autoupdate import failure_reason

    report = {"ok": False, "steps": {
        "fleet_sync": {"ok": False, "rc": 2, "failed_tasks": ["mac: Install agent: boom"]},
        "revision_parity": {"ok": True}}}
    assert failure_reason(report) == "fleet sync failed: mac: Install agent: boom"
    report["steps"]["fleet_sync"].pop("failed_tasks")
    assert failure_reason(report) == "fleet sync failed (ansible rc=2, no failed task recorded)"


def test_missing_inventory_is_actionable_skip(checkout, capsys):
    from herdr_engineering import fleet_autoupdate

    (checkout / "ansible/inventory/hosts.yml").unlink(missing_ok=True)
    assert fleet_autoupdate.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["skipped"] and "hosts.example.yml" in result["reason"]
    assert fleet_autoupdate.read_state()["outcome"] == "skipped"


@pytest.mark.parametrize("mac", [False, True])
def test_external_inventory_refresh(tmp_path, mac):
    import plistlib


    root = Path(__file__).resolve().parents[1]
    path = tmp_path / "O'Neil & <team> 90%.yaml"
    path.touch()
    env = dict(os.environ, HERDR_ENG_PYTHON=sys.executable, HERDR_ENGINEERING_REPO=str(root),
               XDG_CONFIG_HOME=str(tmp_path), HERDR_LAUNCH_AGENT_DIR=str(tmp_path),
               HERDR_ENG_LABEL="test.updater")
    args = ["bash", "scripts/fleet-auto-update-macos.sh", "install", "--no-load"] if mac else [
        "bash", "scripts/fleet-auto-update.sh", "--no-enable"]
    for value in ("relative", str(path), None):
        with patch.dict(env, FLEET_INVENTORY=value or ""):
            if value is None:
                del env["FLEET_INVENTORY"]
            result = subprocess.run(args, cwd=root, env=env, capture_output=True, text=True)
        if value == "relative":
            assert result.returncode != 0
            continue
        assert result.returncode == 0, result.stderr
        if mac:
            installed = plistlib.loads((tmp_path / "test.updater.plist").read_bytes())
            assert installed["EnvironmentVariables"]["FLEET_INVENTORY"] == str(path)
        else:
            unit = tmp_path / "systemd/user/herdr-eng-fleet-update.service"
            assert "FLEET_INVENTORY=" + str(path).replace("%", "%%") in unit.read_text()


def test_missing_external_inventory_preserves_default(checkout, capsys, monkeypatch):
    from herdr_engineering import fleet_autoupdate

    external = checkout.parent / "missing.yml"
    monkeypatch.setenv("FLEET_INVENTORY", str(external))
    assert fleet_autoupdate.controller_inventory(checkout) == external
    assert fleet_autoupdate.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["skipped"] and "hosts.example.yml" not in result["reason"]
    assert str(external) in result["reason"]


def test_changed_inventory_cannot_resume_prior_rollout(tmp_path, monkeypatch):
    from herdr_engineering import fleet_autoupdate, fleet_rollout

    store = fleet_rollout.RolloutStore(tmp_path / "rollouts")
    plan = fleet_rollout.create_rollout(store, PIN, _targets("bender"), inventory=tmp_path / "old.yml")
    monkeypatch.setenv("FLEET_INVENTORY", str(tmp_path / "new.yml"))
    assert fleet_autoupdate.inventory_conflict(plan, tmp_path)
    monkeypatch.setenv("FLEET_INVENTORY", str(tmp_path / "old.yml"))
    assert not fleet_autoupdate.inventory_conflict(plan, tmp_path)


def test_settled_hosts_are_scoped_to_their_inventory(tmp_path):
    from herdr_engineering import fleet_rollout

    store = fleet_rollout.RolloutStore(tmp_path / "rollouts")
    hosts = _targets("bender")
    path = tmp_path / "old.yml"
    old = fleet_rollout.create_rollout(store, PIN, hosts, inventory=path)
    old["status"] = "complete"
    store.write(old)
    assert fleet_rollout.delta_targets(store, PIN, hosts, inventory=path) == []
    assert fleet_rollout.delta_targets(store, PIN, hosts, inventory=tmp_path / "new.yml") == hosts
