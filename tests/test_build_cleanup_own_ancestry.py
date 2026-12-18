"""The scanner's own wrapper chain never makes the process scan unreadable.

A CI job runs as ``slurm_script -> starter -> ... -> pytest``; the wrappers are non-dumpable (setuid helpers,
a credential change), so their ``/proc/<pid>/exe`` is closed to the same user. They are ancestors of whatever
scans, so they cannot be a build using a target: the scan skips them (keeping what their command line names).
Genuinely unknown processes, and unreadable ones that merely descend from Herdr, still fail closed.
Real processes and the real /proc; the foreign-ancestor case uses a proc tree on disk like test_build_cleanup.py."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from herdr_engineering import build_cleanup as cleanup

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs a real Linux /proc")

_NON_DUMPABLE = "import ctypes; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)"
# Runs inside the scanner process: reports instead of raising, so the test can read the verdict.
# The scan sees ONLY this test's own session: on a shared CI node (two unit-gate shards on one host, same uid) the real /proc also
# holds other tests' and other jobs' non-dumpable "herdr" processes, which the scanner rightly refuses on (fail closed) and which
# must not decide this test's verdict. A /proc view of symlinks to this session's pids keeps every process the test owns.
_SCAN = ("import json, os, shutil, sys, tempfile; from pathlib import Path; from herdr_engineering import build_cleanup as c\n"
         "view = Path(tempfile.mkdtemp(prefix='proc-view-'))\n"
         "sid = os.getsid(0)\n"
         "for n in os.listdir('/proc'):\n"
         "    if n.isdigit():\n"
         "        try:\n"
         "            if os.getsid(int(n)) == sid: (view / n).symlink_to('/proc/' + n)\n"
         "        except OSError: pass\n"
         "p = os.getpid()\n"
         "while p >= 1:\n"       # the scanner's own ancestors too: an ancestry walk must reach init, not a hole in the view
         "    try:\n"
         "        (view / str(p)).exists() or (view / str(p)).symlink_to('/proc/' + str(p))\n"
         "        p = int(open('/proc/%d/stat' % p).read().rsplit(')', 1)[1].split()[1])\n"
         "    except (OSError, ValueError, IndexError): break   # a hidepid host hides the job's root slurmstepd: the view ends there\n"
         "try:\n"
         "    print(json.dumps({'ok': len(c._scan(view, paths_only=sys.argv[1] == 'paths')), 'cmdline': [str(h[3]) for h in c._scan(view, paths_only=True)]}))\n"
         "except OSError as exc:\n"
         "    print(json.dumps({'error': type(exc).__name__ + ': ' + str(exc)}))\n"
         "finally:\n"
         "    shutil.rmtree(view, ignore_errors=True)\n")


def _stop(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, 9)
    except ProcessLookupError:
        pass
    proc.wait()


def _wrapper_code(*, scan: bool, mode: str = "paths") -> str:
    """A non-dumpable python wrapper that either runs the scanner as its child or sleeps beside it."""
    body = (f"import subprocess, sys; r = subprocess.run([sys.executable, '-c', {_SCAN!r}, {mode!r}], "
            "capture_output=True, text=True, cwd='/'); print(r.stdout.strip() or r.stderr[-300:], flush=True)"
            ) if scan else "import time; print('up', flush=True); time.sleep(120)"
    return f"{_NON_DUMPABLE}\n{body}"


def _herdr(tmp_path: Path) -> Path:
    herdr = tmp_path / "herdr"
    shutil.copy(shutil.which("sh"), herdr)  # a real process named herdr, as the ancestry check looks for
    return herdr


def _verdict(proc: subprocess.Popen) -> dict:
    assert proc.stdout is not None
    return json.loads(proc.stdout.readline())


def _env() -> dict[str, str]:
    root = str(Path(cleanup.__file__).resolve().parent.parent)
    return {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")]))}


@linux
def test_a_non_dumpable_ancestor_under_herdr_does_not_make_the_scan_unreadable(tmp_path):
    """herdr -> non-dumpable wrapper -> scanner: the wrapper is the scanner's own ancestor, whatever it descends from."""
    herdr = _herdr(tmp_path)
    code = _wrapper_code(scan=True)
    proc = subprocess.Popen([str(herdr), "-c", f"{sys.executable} -c \"$WRAPPER\"; true"], env={**_env(), "WRAPPER": code},
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert "error" not in _verdict(proc), "the scanner's own wrapper chain must not fail the scan"
    finally:
        _stop(proc)


@linux
def test_an_unreadable_process_under_herdr_that_is_not_an_ancestor_still_fails_closed(tmp_path):
    """The rule is structural: a non-dumpable sibling under the same Herdr is not on the scanner's ppid chain."""
    herdr = _herdr(tmp_path)
    sibling = _wrapper_code(scan=False)
    scanner = f"{sys.executable} -c \"$SCAN\" paths"
    script = f"{sys.executable} -c \"$SIBLING\" & sleep 1; {scanner}; kill %1"
    proc = subprocess.Popen([str(herdr), "-c", script], env={**_env(), "SIBLING": sibling, "SCAN": _SCAN},
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert "up" == proc.stdout.readline().strip()  # type: ignore[union-attr]
        answer = _verdict(proc)
        assert "Permission" in answer.get("error", ""), answer
    finally:
        _stop(proc)


@linux
def test_a_skipped_ancestor_still_contributes_what_its_command_line_names(tmp_path):
    """Unreadable is not blind: the wrapper's command line (here an absolute path argument) stays a hold."""
    marker = tmp_path / "workspace-marker"
    marker.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", _wrapper_code(scan=True), str(marker)], stdout=subprocess.PIPE, text=True, env=_env(),
                            start_new_session=True)
    try:
        answer = _verdict(proc)
        assert "error" not in answer and any(str(marker) in p for p in answer["cmdline"]), answer
    finally:
        _stop(proc)


@linux
def test_the_sweep_scan_ignores_the_ancestor_too(tmp_path):
    """The busy-check child scans without ``paths_only``; a non-dumpable ancestor never raised there, and still does not."""
    code = _wrapper_code(scan=True, mode="full")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=_env(),
                            start_new_session=True)
    try:
        assert "error" not in _verdict(proc)
    finally:
        _stop(proc)


def _foreign_pid() -> int:
    """Pid 1 when it belongs to someone else (the normal host case); otherwise the test cannot run."""
    try:
        os.kill(1, 0)
    except PermissionError:
        return 1
    except OSError:
        pass
    pytest.skip("pid 1 is this user's own process here (container, root): no foreign ancestor to point at")


def _tree(tmp_path: Path, parent: int) -> tuple[Path, Path]:
    proc = tmp_path / "proc"
    child = proc / "77777777"
    child.mkdir(parents=True)
    (child / "status").write_text(f"PPid:\t{parent}\n")
    (child / "cmdline").write_bytes(b"starter\0")
    return proc, child


@linux
def test_an_ancestor_that_belongs_to_another_user_ends_the_walk(tmp_path):
    """On a hidepid host the job's slurmstepd (root) has no entry for this user. A process of another uid cannot
    be this user's Herdr, so reaching one means the chain left the user: not herdr-managed, not unverifiable."""
    proc, child = _tree(tmp_path, _foreign_pid())
    assert cleanup._managed_process(child, proc) is False


@linux
def test_an_ancestor_that_vanished_still_fails_closed(tmp_path):
    proc, child = _tree(tmp_path, 2**22 - 3)  # no such process: could be a Herdr that just exited
    with pytest.raises(OSError, match="ancestry changed"):
        cleanup._managed_process(child, proc)


@linux
def test_an_unreadable_process_outside_herdr_is_skipped_not_an_error(tmp_path):
    """A non-dumpable process that does not descend from Herdr (another job's, a daemon) raises PermissionError on /proc/<pid>/exe;
    the scan skips it and still reports what the test's own wrapper holds."""
    pid, chain = os.getpid(), []
    while pid >= 1:    # under a Herdr pane the walk legitimately finds Herdr and fails closed; this case needs a host without one
        try:
            chain.append(Path(f"/proc/{pid}/comm").read_text().strip())
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break    # a hidepid host hides the job's root slurmstepd: nothing above it can be read
    if "herdr" in chain:
        pytest.skip("this test run descends from a herdr process")
    sibling = _wrapper_code(scan=False)
    scanner = f"{sys.executable} -c \"$SCAN\" paths"
    script = f"{sys.executable} -c \"$SIBLING\" & sleep 1; {scanner}; kill %1"
    proc = subprocess.Popen(["sh", "-c", script], env={**_env(), "SIBLING": sibling, "SCAN": _SCAN},
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert "up" == proc.stdout.readline().strip()  # type: ignore[union-attr]
        answer = _verdict(proc)
        assert "error" not in answer and answer["ok"] > 0, answer
    finally:
        _stop(proc)
