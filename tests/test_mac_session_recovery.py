"""Local recovery must never guess a conversation or replace a live binding."""

import os
import plistlib
from pathlib import Path
from uuid import uuid4

from scripts.mac_session_recovery import candidate, jobs, unique_thread


def test_only_unbound_codex_panes():
    assert candidate("codex", None)
    assert not candidate("codex", {"kind": "id"})
    assert not candidate("claude", None)
    assert not candidate(None, None)


def test_require_unambiguous_primary_session():
    one, two = str(uuid4()), str(uuid4())
    assert unique_thread([one, one]) == one
    assert unique_thread([one, two]) is None
    assert unique_thread([]) is None
    assert unique_thread(["--last"]) is None


def test_login_starts_once_and_audit_never_starts_a_server():
    for label, job in jobs(Path.home(), Path("/usr/bin/python3")).items():
        assert plistlib.loads(plistlib.dumps(job))["Label"] == label
        assert job["RunAtLoad"]
        assert not job.get("KeepAlive")
        assert os.path.isabs(job["ProgramArguments"][0])
        if "StartInterval" in job:
            assert job["ProgramArguments"][-1] == "audit"
            assert job["StartInterval"] >= 60
        else:
            assert job["ProgramArguments"][-1] == "login"


def test_installed_jobs_are_pinned_to_private_home(tmp_path):
    import subprocess
    import sys

    from scripts import mac_session_recovery

    script = Path(mac_session_recovery.__file__)
    env = {"HOME": str(tmp_path), "PATH": os.defpath}
    for _ in range(2):
        subprocess.run([sys.executable, "-I", script, "install"], env=env, check=True)
    agents = tmp_path / "Library/LaunchAgents"
    assert len(list(agents.glob("*.plist"))) == 2
    for path in agents.glob("*.plist"):
        assert path.stat().st_mode & 0o077 == 0
        installed = Path(plistlib.loads(path.read_bytes())["ProgramArguments"][2])
        assert installed.is_relative_to(tmp_path)
        assert installed.read_bytes() == script.read_bytes()


def test_unindexed_conversation_blocks_repair(tmp_path):
    import json
    import sqlite3

    from scripts.mac_session_recovery import identity

    root = tmp_path / ".codex"
    (root / "sessions").mkdir(parents=True)
    primary, unknown = str(uuid4()), str(uuid4())
    path = root / "sessions/primary.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": primary}}))
    with sqlite3.connect(root / "state_5.sqlite") as state:
        state.execute(
            "CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT, archived INT, source TEXT)"
        )
        state.execute(
            "INSERT INTO threads VALUES(?,?,?,0,'cli')", (primary, str(tmp_path), str(path))
        )
    with sqlite3.connect(root / "logs_2.sqlite") as logs:
        logs.execute("CREATE TABLE logs(process_uuid TEXT,thread_id TEXT, ts INTEGER)")
        logs.execute("INSERT INTO logs VALUES('pid:42:first',?,100)", (primary,))
        logs.commit()
        assert identity(42, 100, tmp_path, home=tmp_path) == primary
        assert identity(42, 101, tmp_path, home=tmp_path) is None
        logs.execute("INSERT INTO logs VALUES('pid:42:first',?,101)", (unknown,))
        logs.commit()
        assert identity(42, 100, tmp_path, home=tmp_path) is None
        logs.execute("DELETE FROM logs WHERE thread_id=?", (unknown,))
        logs.commit()
        with sqlite3.connect(root / "state_5.sqlite") as state:
            for bad in ("", "."):
                state.execute("UPDATE threads SET cwd=?", (bad,))
                state.commit()
                assert identity(42, 100, Path.cwd(), home=tmp_path) is None
            state.execute("UPDATE threads SET cwd=?", (str(tmp_path / "missing" / ".."),))
            state.commit()
            assert identity(42, 100, tmp_path, home=tmp_path) is None
            state.execute("UPDATE threads SET cwd=?", (str(tmp_path),))
        path.write_text("[]")
        assert identity(42, 100, tmp_path, home=tmp_path) is None


def test_login_decision_requires_stopped_default_and_saved_layout(tmp_path):
    from scripts.mac_session_recovery import should_start

    layout = tmp_path / "session.json"
    assert not should_start("login", False, layout)
    layout.write_text("{}")
    assert should_start("login", False, layout)
    for action in ("audit", "check", "login"):
        assert not should_start(action, True, layout)
    assert not should_start("audit", False, layout)
