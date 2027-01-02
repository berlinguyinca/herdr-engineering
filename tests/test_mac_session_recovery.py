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
