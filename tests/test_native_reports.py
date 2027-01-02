"""Actual assistant records and private on-disk exports with no live account data."""

import json
import os
import subprocess

import pytest

from herdr_engineering.control_plane.assistant import AssistantRoutine
from herdr_engineering.native_reports import read_report, review_changes
from herdr_engineering.terminal_gateway import parse_config


def save(path):
    routine = AssistantRoutine(
        "d1",
        "a",
        "tenant",
        "owner",
        "Weekly review",
        "daily",
        {"time": "09:15", "days": ["mon"], "secret": "never export"},
    )
    data = {
        "owner": "operator",
        "projects": {"d1": "Garden"},
        "routines": [routine.as_dict()],
        "accounts": [
            {
                "provider": "demo",
                "account": "work",
                "secret": "never export",
                "days": [
                    {"date": "2026-12-20", "input": 100, "output": 2, "prompt": "never export"}
                ],
            }
        ],
    }
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def test_read_only_scoped_export(tmp_path):
    path = tmp_path / "report"
    save(path)
    cfg = parse_config(
        {"bind": "100.64.0.8", "users": ["operator"], "native_report": str(path)},
        state_dir=tmp_path,
    )
    data = read_report(cfg.native_report, "operator")
    assert data["schedules"] == [
        {
            "id": "d1",
            "project": "Garden",
            "name": "Weekly review",
            "schedule": "mon 09:15",
            "timezone": "UTC",
            "enabled": True,
            "next_at": None,
        }
    ]
    assert data["accounts"][0]["days"][0]["input"] == 100
    assert "never export" not in json.dumps(data)
    assert read_report(path, "other") == {}
    assert read_report(None, "operator") == {}
    link = tmp_path / "link"
    link.symlink_to(path)
    assert read_report(link, "operator") == {}
    path.chmod(0o644)
    assert read_report(path, "operator") == {}


def test_missing_mapping_and_corrupt_data(tmp_path):
    path = tmp_path / "report"
    save(path)
    data = json.loads(path.read_text())
    data["projects"] = {}
    data["accounts"][0]["account"] = "private@example.invalid"
    path.write_text(json.dumps(data))
    assert read_report(path, "operator") == {"schedules": []}
    path.write_text("not json")
    assert read_report(path, "operator") == {}


def test_read_only_repo_and_revision(tmp_path):
    def git(*args):
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"},
        )

    git("init", "-b", "feat/synthetic")
    file = tmp_path / "notes.txt"
    file.write_text("before\n")
    git("add", "notes.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Start")
    file.write_text("after\n")
    report = review_changes(tmp_path, (tmp_path,), "session")
    assert report["branch"] == "feat/synthetic"
    assert "+after" in report["changes"]
    assert report["session_key"] == "session"
    assert file.read_text() == "after\n"
    file.write_text("latest\n")
    assert report["revision"] != review_changes(tmp_path, (tmp_path,), "session")["revision"]
    with pytest.raises(ValueError):
        review_changes(tmp_path, (), "session")
    with pytest.raises(ValueError):
        review_changes(tmp_path, (tmp_path.parent,), "session")

    (tmp_path / ".gitattributes").write_text("notes.txt filter=record\n")
    for kind in ("clean", "process"):
        key = f"filter.record.{kind}"
        git("config", key, "touch .git/filter-ran; exit 1")
        with pytest.raises(ValueError, match="filter"):
            review_changes(tmp_path, (tmp_path,), "session")
        assert not (tmp_path / ".git/filter-ran").exists()
        git("config", "--unset", key)


def test_launch_requires_supported_profile_and_exact_context(tmp_path):
    from herdr_engineering.native_launch import prepare

    raw = {
        "bind": "100.64.0.8",
        "users": ["operator"],
        "worktree_roots": [str(tmp_path)],
        "launch_profiles": {"pi": {"approval": ["--offline", "--no-tools"]}},
    }
    cfg = parse_config(raw, state_dir=tmp_path)
    source = {"pane_id": "p", "terminal_id": "t", "workspace_id": "w", "cwd": str(tmp_path)}
    body = {
        "agent": "pi",
        "action": "newWorkspace",
        "permission": "approval",
        "checkout": "new_worktree",
        "from_pane": "p",
        "tab_id": None,
        "cwd": str(tmp_path),
        "terminal_id": "t",
        "workspace_id": "w",
        "session_key": None,
    }
    options = prepare(cfg, body, source, None)
    assert options.argv == ("--offline", "--no-tools")
    assert options.checkout == tmp_path
    for edit in (
        {"terminal_id": "new"},
        {"permission": "full"},
        {"session_key": "stale"},
        {"action": "splitDown"},
        {"argv": ["--override"]},
        {"checkout": "/outside"},
    ):
        with pytest.raises(ValueError):
            prepare(cfg, {**body, **edit}, source, None)
    with pytest.raises(ValueError):
        prepare(cfg, body, {**source, "cwd": str(tmp_path.parent)}, None)


def test_interval_redaction_and_limits(tmp_path):
    path = tmp_path / "data"
    save(path)
    data = json.loads(path.read_text())
    data["routines"][0].update(trigger_type="interval", trigger_spec={"amount": 3, "every": "days"})
    account = data["accounts"][0]
    account.update(session_remaining_percent=40, weekly_remaining_percent=20)
    account["days"][0]["estimated_usd"] = 0.035
    path.write_text(json.dumps(data))
    output = read_report(path, "operator")
    assert output["schedules"][0]["schedule"] == "Every 3 days"
    assert output["accounts"][0]["weekly_remaining_percent"] == 20
    assert output["accounts"][0]["days"][0]["estimated_usd"] == 0.035
    data["routines"][0]["trigger_spec"]["amount"] = -1
    account["days"].append(account["days"][0])
    path.write_text(json.dumps(data))
    assert read_report(path, "operator") == {}
    path.write_bytes(b"x" * 1_000_001)
    assert read_report(path, "operator") == {}


@pytest.mark.parametrize(
    "bad",
    [
        {"native_report": "relative"},
        {"review_roots": [1]},
        {"worktree_roots": ["relative"]},
        {"launch_profiles": {"pi": {"approval": "--unsafe"}}},
        {"launch_profiles": {"other": {}}},
        {"launch_profiles": {"pi": {"full": ["line\nbreak"]}}},
        {"native_report": "/data", "ssh_host": "remote"},
    ],
)
def test_invalid_config_rejected(tmp_path, bad):
    from herdr_engineering.terminal_gateway import GatewayConfigError

    with pytest.raises(GatewayConfigError):
        parse_config({"bind": "100.64.0.8", "users": ["operator"], **bad}, state_dir=tmp_path)


def test_invalid_trigger_does_not_hide_valid_usage(tmp_path):
    path = tmp_path / "report"
    save(path)
    raw = json.loads(path.read_text())
    raw["routines"][0]["trigger_spec"] = None
    path.write_text(json.dumps(raw))
    assert set(read_report(path, "operator")) == {"accounts"}


def test_closed_stdout_before_process_exit_is_a_review_refusal():
    import sys
    import time

    from herdr_engineering.native_reports import _wait_for_exit

    with subprocess.Popen(
        [sys.executable, "-c", "import os; os.close(1); os.read(0,1)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdout.read() == b""
            with pytest.raises(ValueError):
                _wait_for_exit(process, time.monotonic() + 0.5)
        finally:
            process.kill()
