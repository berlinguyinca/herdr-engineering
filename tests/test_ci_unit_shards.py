"""Sharded unit gate: scripts/ci/unit-shard.py, the shard wiring in pytest-parallel.sh / pytest-rerun.sh / unit-gates.sh, the
.woodpecker/unit-gates-shard-N.yml workflows, the aggregate `unit-gates` workflow and scripts/ci/main-moved-check.sh.

Real pytest runs in throwaway projects and real git repositories; nothing is mocked.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SHARD = ROOT / "scripts" / "ci" / "unit-shard.py"
PARALLEL = ROOT / "scripts" / "ci" / "pytest-parallel.sh"
RERUN = ROOT / "scripts" / "ci" / "pytest-rerun.sh"
GATE = (ROOT / "scripts" / "ci" / "unit-gates.sh").read_text()
RECHECK = ROOT / "scripts" / "ci" / "main-moved-check.sh"
WOODPECKER = ROOT / ".woodpecker"
MANIFEST = ROOT / "scripts" / "ci" / "unit-shard-weights.json"
SHARDS = 3  # keep in step with the number of .woodpecker/unit-gates-shard-N.yml files

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def shard_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SHARD), *args], cwd=cwd, capture_output=True, text=True)


def listed(cwd: Path, *args: str) -> list[str]:
    done = shard_cli(cwd, *args)
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


# ------------------------------------------------------------------ the partition over the real suite --------------------------------

def test_the_shards_partition_every_test_file_of_the_real_suite() -> None:
    every = sorted(str(p.relative_to(ROOT)) for pat in ("test_*.py", "*_test.py") for p in (ROOT / "tests").rglob(pat))
    assert len(every) > 200, "the discovery found no suite"
    seen: list[str] = []
    for i in range(1, SHARDS + 1):
        files = listed(ROOT, "files", f"{i}/{SHARDS}")
        assert files, f"shard {i} is empty"
        seen += files
    split = set(json.loads(MANIFEST.read_text())["split"])
    whole = [f for f in seen if f not in split]
    assert sorted(whole) == sorted(set(every) - split), "a test file is in no shard or in two shards"
    assert len(whole) == len(set(whole))
    for f in split:   # a split file goes to every shard; which tests each runs is proven by the node-id test below
        assert seen.count(f) == SHARDS, f


def test_the_check_command_proves_the_partition_and_a_slow_file_exists() -> None:
    done = shard_cli(ROOT, "check", str(SHARDS))
    assert done.returncode == 0, done.stderr
    assert "partition ok" in done.stdout


def test_the_shards_are_reasonably_balanced() -> None:
    sizes = [len(listed(ROOT, "files", f"{i}/{SHARDS}")) for i in range(1, SHARDS + 1)]
    assert max(sizes) <= 1.5 * min(sizes), sizes


def test_the_slow_file_runs_in_exactly_one_shard() -> None:
    owners = [i for i in range(1, SHARDS + 1) if listed(ROOT, "slow-files", f"{i}/{SHARDS}")]
    assert len(owners) == 1
    assert "tests/control_plane/test_postgres_recovery.py" in listed(ROOT, "slow-files", f"{owners[0]}/{SHARDS}")


def test_the_assignment_is_deterministic_and_independent_of_the_working_order(tmp_path: Path) -> None:
    assert listed(ROOT, "files", f"2/{SHARDS}") == listed(ROOT, "files", f"2/{SHARDS}")
    proj = tmp_path / "p"
    (proj / "tests" / "sub").mkdir(parents=True)
    for name in ("a", "b", "c", "d", "e"):
        (proj / "tests" / f"test_{name}.py").write_text("def test_x():\n    pass\n")
    (proj / "tests" / "sub" / "test_f.py").write_text("def test_x():\n    pass\n")
    (proj / "tests" / "helper.py").write_text("")
    first = [listed(proj, "files", f"{i}/2") for i in (1, 2)]
    assert sorted(first[0] + first[1]) == sorted(str(p.relative_to(proj)) for p in (proj / "tests").rglob("test_*.py"))
    assert not set(first[0]) & set(first[1])


@pytest.mark.parametrize("bad", ["0/3", "4/3", "x/3", "1/0", "1", "1/3/5", ""])
def test_a_bad_shard_spec_is_an_error_not_an_empty_shard(bad: str) -> None:
    done = shard_cli(ROOT, "files", bad)
    assert done.returncode == 2 and "shard" in done.stderr


def test_a_shard_with_a_missing_tests_directory_fails_loudly(tmp_path: Path) -> None:
    assert shard_cli(tmp_path, "files", "1/2").returncode == 2


# ------------------------------------------------------------------ real pytest runs under the shard wiring --------------------------

# enough files that every one of the three shards owns fast tests (a shard with none would exit 5, nothing collected)
FAST_NAMES = ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j")


def project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "pytest.ini").write_text("[pytest]\nmarkers =\n    slow\n")
    for name in FAST_NAMES:
        (proj / "tests" / f"test_{name}.py").write_text(f"def test_{name}():\n    open(__file__ + '.ran', 'w').write('x')\n")
    (proj / "tests" / "test_slowpoke.py").write_text("import pytest\n\n@pytest.mark.slow\ndef test_slowpoke():\n    open(__file__ + '.ran', 'w').write('x')\n")
    return proj


def gate(proj: Path, shard: str | None, **env: str) -> subprocess.CompletedProcess[str]:
    exports = f"export HERDR_UNIT_SHARD={shard}; " if shard else ""
    script = (f'set -uo pipefail; {exports}. "{PARALLEL}"; . "{RERUN}"; herdr_pytest_parallel_load; herdr_pytest_shard_load || exit 9; '
              f'herdr_pytest_run_gate env env "{{FAST}}" "{{SLOW}}"; echo "gate-status=$?"').replace("{FAST}", "not slow").replace("{SLOW}", "slow")
    return subprocess.run(["bash", "-c", script], cwd=proj, capture_output=True, text=True, timeout=300,
                          env={**{k: v for k, v in os.environ.items() if k != "HERDR_UNIT_SHARD"},   # a shard's own CI env must not leak into the inner run
                               "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
                               "HERDR_PYTEST_WORKERS": "2", "HERDR_PYTEST_RETRY": "0", "HERDR_PYTEST_RETRIED_FILE": "", **env})


def ran(proj: Path) -> set[str]:
    """Names of the tests that really executed (each writes a marker next to its file), then clears the markers."""
    marks = sorted((proj / "tests").glob("*.ran"))
    names = {m.name.removeprefix("test_").removesuffix(".py.ran") for m in marks}
    for m in marks:
        m.unlink()
    return names


def test_every_test_runs_in_exactly_one_shard_and_the_tail_only_where_the_slow_file_lives(tmp_path: Path) -> None:
    proj = project(tmp_path)
    per_shard = []
    for i in (1, 2, 3):
        done = gate(proj, f"{i}/3", HERDR_PYTEST_SLOW_CONCURRENT="0")
        assert "gate-status=0" in done.stdout, done.stdout + done.stderr
        per_shard.append(ran(proj))
    assert set().union(*per_shard) == {*FAST_NAMES, "slowpoke"}
    assert sum(len(s) for s in per_shard) == len(FAST_NAMES) + 1, per_shard


def test_a_shard_without_slow_tests_does_not_fail_on_the_empty_tail(tmp_path: Path) -> None:
    proj = project(tmp_path)
    for i in (1, 2, 3):
        slow_here = bool(listed(proj, "slow-files", f"{i}/3"))
        done = gate(proj, f"{i}/3")
        assert "gate-status=0" in done.stdout, done.stdout + done.stderr
        assert ("slowpoke" in ran(proj)) == slow_here


def test_without_a_shard_the_gate_still_runs_everything(tmp_path: Path) -> None:
    proj = project(tmp_path)
    done = gate(proj, None)
    assert "gate-status=0" in done.stdout, done.stdout + done.stderr
    assert ran(proj) == {*FAST_NAMES, "slowpoke"}


def test_a_failing_test_in_a_shard_fails_that_shard(tmp_path: Path) -> None:
    proj = project(tmp_path)
    owner = next(i for i in (1, 2, 3) if "tests/test_a.py" in listed(proj, "files", f"{i}/3"))
    (proj / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n")
    done = gate(proj, f"{owner}/3")
    assert "gate-status=0" not in done.stdout


def test_a_bad_shard_variable_fails_the_gate_loudly(tmp_path: Path) -> None:
    done = gate(project(tmp_path), "7/3")
    assert done.returncode == 9


def test_the_gate_script_loads_the_shard_and_runs_the_client_tests_in_shard_one_only() -> None:
    assert "herdr_pytest_shard_load" in GATE
    assert GATE.index("herdr_pytest_parallel_load") < GATE.index("herdr_pytest_shard_load") < GATE.index("herdr_pytest_run_gate")
    assert re.search(r"HERDR_UNIT_SHARD", GATE) and "client tests" in GATE


# ------------------------------------------------------------------ the Woodpecker workflows ----------------------------------------

def doc(name: str) -> dict:
    return yaml.safe_load((WOODPECKER / name).read_text())


@pytest.mark.parametrize("i", range(1, SHARDS + 1))
def test_each_shard_workflow_has_the_full_pr_pipeline_for_its_slice(i: int) -> None:
    d = doc(f"unit-gates-shard-{i}.yml")
    assert d["labels"] == {"egress": "whiteale", "cluster": "hive-heavy", "cpus": "7", "mem": "31G"}
    assert {"event": "pull_request"} in d["when"] and {"event": "manual"} in d["when"]
    assert d["concurrency"]["group"] == "${CI_WORKFLOW_NAME}-${CI_COMMIT_SOURCE_BRANCH}"
    names = [s["name"] for s in d["steps"]]
    assert names[:5] == ["checkout", "freshness", "integrate-main", "applicability", "unit-gates"]
    assert names[5:] == ["main-moved-check", "publish-verdict", "publish-failed"]
    assert next(s for s in d["steps"] if s["name"] == "integrate-main")["environment"]["HERDR_PIN_GROUP"] == "unit"
    assert next(s for s in d["steps"] if s["name"] == "publish-failed")["when"] == [{"status": "failure"}]
    gate_step = next(s for s in d["steps"] if s["name"] == "unit-gates")
    assert gate_step["environment"]["HERDR_UNIT_SHARD"] == f"{i}/{SHARDS}"
    assert "bash scripts/ci/unit-gates.sh" in "\n".join(gate_step["commands"])
    assert ".ci-unit-gates-not-applicable" in "\n".join(gate_step["commands"])


def test_there_are_exactly_as_many_shard_workflows_as_the_constant_says() -> None:
    assert sorted(p.name for p in WOODPECKER.glob("unit-gates-shard-*.yml")) == [f"unit-gates-shard-{i}.yml" for i in range(1, SHARDS + 1)]


def test_the_aggregate_keeps_the_one_required_context_name_and_waits_for_every_shard() -> None:
    d = doc("unit-gates.yml")
    assert (WOODPECKER / "unit-gates.yml").exists(), "the required status context ci/woodpecker/pr/unit-gates is named after this file"
    assert d["depends_on"] == [f"unit-gates-shard-{i}" for i in range(1, SHARDS + 1)]
    assert {"event": "pull_request"} in d["when"]
    assert not [t for t in d["when"] if "path" in t or "include" in t], "a path filter would make the required context never report"
    assert d["runs_on"] == ["success", "failure"], "must run after a red shard too, or the required context stays pending forever"
    assert [s["name"] for s in d["steps"]] == ["checkout", "unit-gates", "verify-shards", "exchange-cleanup"]


def run_aggregate(states: dict[str, str] | None, tmp_path: Path, *updates: dict[str, str], malformed_response: bool = False, slow_response: bool = False) -> subprocess.CompletedProcess[str]:
    """Run the aggregate's real step against a real local HTTP server serving the Woodpecker pipeline JSON (None = nothing listening)."""
    import http.server
    import json
    import threading
    import time

    script = next(s for s in doc("unit-gates.yml")["steps"] if s["name"] == "unit-gates")["commands"][0]
    port = 1
    server = None
    if states is not None:
        snapshots = iter((states, *updates))
        current = states

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                assert self.path == "/api/repos/120/pipelines/7"
                nonlocal current, malformed_response
                if malformed_response:
                    malformed_response = False
                    self.wfile.write(b"invalid HTTP status line\r\n")
                    self.close_connection = True
                    return
                current = next(snapshots, current)
                body = json.dumps({"workflows": [{"name": n, "state": st} for n, st in current.items()]}).encode()
                self.send_response(200)
                self.end_headers()
                if slow_response:
                    for offset in range(0, len(body), 65):
                        self.wfile.write(body[offset:offset + 65])
                        self.wfile.flush()
                        time.sleep(0.6)
                else:
                    self.wfile.write(body)

            def log_message(self, *a: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "CI_SYSTEM_URL": f"http://127.0.0.1:{port}", "CI_REPO_ID": "120", "CI_PIPELINE_NUMBER": "7",
               "HERDR_SHARD_WAIT_SECONDS": "1", "HERDR_SHARD_POLL_SECONDS": "0.05"}
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, cwd=tmp_path, timeout=20)
    finally:
        if server:
            server.shutdown()
            server.server_close()


GREEN = {f"unit-gates-shard-{i}": "success" for i in range(1, SHARDS + 1)}


def test_the_aggregate_passes_only_when_every_shard_succeeded(tmp_path: Path) -> None:
    out = run_aggregate({**GREEN, "ui-gates": "failure"}, tmp_path)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("state", ["failure", "killed", "error", "skipped"])
def test_the_aggregate_fails_when_any_shard_is_not_green(state: str, tmp_path: Path) -> None:
    out = run_aggregate({**GREEN, "unit-gates-shard-2": state}, tmp_path)
    assert out.returncode != 0 and "unit-gates-shard-2" in out.stderr


@pytest.mark.parametrize("state", ["pending", "running"])
def test_the_aggregate_waits_for_a_shard_to_succeed(state: str, tmp_path: Path) -> None:
    out = run_aggregate({**GREEN, "unit-gates-shard-2": state}, tmp_path, GREEN)
    assert out.returncode == 0, out.stderr


def test_the_aggregate_reports_a_failure_after_waiting(tmp_path: Path) -> None:
    out = run_aggregate(
        {**GREEN, "unit-gates-shard-2": "running"}, tmp_path,
        {**GREEN, "unit-gates-shard-2": "failure"},
    )
    assert out.returncode != 0 and "shards not green" in out.stderr
    assert "'unit-gates-shard-2': 'failure'" in out.stderr


def test_the_aggregate_times_out_if_a_shard_stays_running(tmp_path: Path) -> None:
    out = run_aggregate({**GREEN, "unit-gates-shard-2": "running"}, tmp_path)
    assert out.returncode != 0 and "timed out" in out.stderr
    assert "'unit-gates-shard-2': 'running'" in out.stderr


def test_the_aggregate_fails_when_a_shard_is_missing(tmp_path: Path) -> None:
    out = run_aggregate({k: v for k, v in GREEN.items() if k != "unit-gates-shard-3"}, tmp_path)
    assert out.returncode != 0 and "missing" in out.stderr


def test_the_aggregate_rejects_a_green_response_after_the_deadline(tmp_path: Path) -> None:
    out = run_aggregate(GREEN, tmp_path, slow_response=True)
    assert out.returncode != 0 and "timed out" in out.stderr


def test_the_aggregate_retries_a_malformed_http_response(tmp_path: Path) -> None:
    out = run_aggregate(GREEN, tmp_path, malformed_response=True)
    assert out.returncode == 0, out.stderr
    assert "cannot read" in out.stdout


def test_the_aggregate_fails_closed_when_the_api_is_unreachable(tmp_path: Path) -> None:
    out = run_aggregate(None, tmp_path)
    assert out.returncode != 0 and "failing closed" in out.stderr
    assert out.stdout.count("cannot read") == 5


# ------------------------------------------------------------------ the mid-run freshness re-check -----------------------------------

def git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True)
    assert out.returncode == 0, f"git {' '.join(args)}: {out.stderr}"
    return out.stdout.strip()


def commit(work: Path, path: str, text: str) -> str:
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-qm", f"edit {path}")
    return git(work, "rev-parse", "HEAD")


@pytest.fixture
def pr(tmp_path: Path) -> dict[str, Path]:
    """A bare origin, a seed clone that moves main, and `ws`: a CI workspace holding a PR head that integrate-main already merged."""
    bare, seed, ws = tmp_path / "o.git", tmp_path / "seed", tmp_path / "ws"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(tmp_path, "clone", "-q", str(bare), str(seed))
    git(seed, "checkout", "-q", "-b", "main")
    commit(seed, "herdr_engineering/a.py", "a = 1\n")
    commit(seed, "docs/r.md", "r\n")
    git(seed, "push", "-q", "origin", "main")
    git(seed, "checkout", "-q", "-b", "feat")
    head = commit(seed, "herdr_engineering/feat.py", "f = 1\n")
    git(seed, "push", "-q", "origin", "feat")
    git(seed, "checkout", "-q", "main")
    ws.mkdir()
    git(ws, "init", "-q", "-b", "feat")
    git(ws, "remote", "add", "origin", str(bare))
    git(ws, "fetch", "-q", "--no-tags", "origin", head)
    git(ws, "checkout", "-q", head)
    git(ws, "fetch", "-q", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return {"seed": seed, "ws": ws, "head": Path(head)}


def recheck(ws: Path, head: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("CI_", "HERDR_"))}
    return subprocess.run(["bash", str(RECHECK)], cwd=ws, capture_output=True, text=True,
                          env={**base, **GIT_ENV, "CI_PIPELINE_EVENT": "pull_request", "CI_COMMIT_SHA": str(head), **env})


def test_recheck_is_a_cheap_no_op_when_main_did_not_move(pr) -> None:
    done = recheck(pr["ws"], pr["head"])
    assert done.returncode == 0 and "main unchanged" in done.stdout


def test_recheck_is_skipped_outside_a_pull_request(pr) -> None:
    done = recheck(pr["ws"], pr["head"], CI_PIPELINE_EVENT="push")
    assert done.returncode == 0 and "not a pull request" in done.stdout


def test_recheck_passes_when_main_moved_only_in_paths_the_suite_does_not_cover(pr) -> None:
    commit(pr["seed"], "docs/new.md", "x\n")
    git(pr["seed"], "push", "-q", "origin", "main")
    done = recheck(pr["ws"], pr["head"])
    assert done.returncode == 0 and "no covered path" in done.stdout


def test_recheck_warns_loudly_when_covered_paths_moved_but_the_merge_is_clean(pr) -> None:
    commit(pr["seed"], "herdr_engineering/other.py", "o = 1\n")
    git(pr["seed"], "push", "-q", "origin", "main")
    done = recheck(pr["ws"], pr["head"])
    assert done.returncode == 0
    assert "WARNING" in done.stdout and "push-to-main run" in done.stdout


def test_recheck_fails_on_covered_movement_when_the_policy_says_fail(pr) -> None:
    commit(pr["seed"], "herdr_engineering/other.py", "o = 1\n")
    git(pr["seed"], "push", "-q", "origin", "main")
    done = recheck(pr["ws"], pr["head"], HERDR_MAIN_MOVED_POLICY="fail")
    assert done.returncode == 1 and "main moved" in done.stderr


def test_recheck_always_fails_when_main_moved_into_a_conflict(pr) -> None:
    commit(pr["seed"], "herdr_engineering/feat.py", "f = 2\n")
    git(pr["seed"], "push", "-q", "origin", "main")
    done = recheck(pr["ws"], pr["head"])
    assert done.returncode == 1
    assert "no longer merges cleanly" in done.stderr and "herdr_engineering/feat.py" in done.stderr


def test_recheck_fails_when_origin_main_cannot_be_fetched(pr) -> None:
    git(pr["ws"], "remote", "set-url", "origin", "/nonexistent/origin.git")
    done = recheck(pr["ws"], pr["head"])
    assert done.returncode == 1 and "could not fetch" in done.stderr


def test_recheck_rejects_an_unknown_policy(pr) -> None:
    done = recheck(pr["ws"], pr["head"], HERDR_MAIN_MOVED_POLICY="maybe")
    assert done.returncode == 2


# ------------------------------------------------------------------ balance by measured duration, split files, main ------------------

def test_the_manifest_balances_shards_by_measured_seconds() -> None:
    """The committed pins are the longest-processing-time packing of the measured weights: re-planning changes nothing, and the planned
    load of the heaviest shard is within 5% of the lightest (the handicaps model the client tests and the slow tail)."""
    manifest = json.loads(MANIFEST.read_text())
    assert manifest["total"] == SHARDS
    done = shard_cli(ROOT, "plan", str(SHARDS))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == manifest["pins"], "pins are stale: run `python3 scripts/ci/unit-shard.py plan 3` and paste them in"
    spec = importlib.util.spec_from_file_location("unit_shard_under_test", SHARD)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    load = dict(tool.HANDICAP)
    load.setdefault(3, 0.0)
    for path, seconds in manifest["weights"].items():
        if path in manifest["split"]:
            for i in load:
                load[i] += seconds / SHARDS
        elif path in manifest["pins"]:
            load[manifest["pins"][path]] += seconds
    assert max(load.values()) <= 1.05 * min(load.values()), load


@pytest.mark.parametrize("seed", ["0", "30", "35", "39"])
def test_the_plan_does_not_depend_on_the_hash_seed(seed: str) -> None:
    """Adding float weights in set order made some hash seeds break a tie differently, which failed the pin check at random."""
    env = {**os.environ, "PYTHONHASHSEED": seed}
    done = subprocess.run([sys.executable, str(SHARD), "plan", str(SHARDS)], capture_output=True, text=True, env=env, check=True)
    assert json.loads(done.stdout) == json.loads(MANIFEST.read_text())["pins"]


def test_no_single_unsplit_file_is_longer_than_a_worker_can_afford() -> None:
    """--dist=loadfile pins a file to one worker, so one 30-minute file sets the shard's wall time however many CPUs it has."""
    manifest = json.loads(MANIFEST.read_text())
    unsplit = {f: s for f, s in manifest["weights"].items() if f not in manifest["split"]}
    assert max(unsplit.values()) <= 400, max(unsplit.items(), key=lambda kv: kv[1])
    for f in manifest["split"]:
        assert manifest["weights"][f] / SHARDS <= 700, f


def test_every_test_of_a_split_file_runs_in_exactly_one_shard() -> None:
    """Real collection of the split files under each shard's own environment: the union is the unsharded collection and no test repeats."""
    manifest = json.loads(MANIFEST.read_text())

    def collect(shard: str | None) -> list[str]:
        env = {k: v for k, v in os.environ.items() if k != "HERDR_UNIT_SHARD"}
        if shard:
            env["HERDR_UNIT_SHARD"] = shard
        done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *manifest["split"]],
                              cwd=ROOT, capture_output=True, text=True, env=env, timeout=600)
        assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
        return [line for line in done.stdout.splitlines() if "::" in line]

    baseline = collect(None)
    assert len(baseline) > 100
    parts = [collect(f"{i}/{SHARDS}") for i in range(1, SHARDS + 1)]
    flat = [n for part in parts for n in part]
    assert len(flat) == len(set(flat)), "a test would run in two shards"
    assert sorted(flat) == sorted(baseline), "a test belongs to no shard"
    assert all(parts), "a shard got none of the split tests"


def test_a_file_outside_the_split_list_is_never_divided_by_node_id() -> None:
    spec = importlib.util.spec_from_file_location("unit_shard_under_test2", SHARD)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    manifest = {"total": 3, "pins": {}, "split": ["tests/big.py"], "weights": {}}
    assert all(tool.owns_node(f"tests/small.py::test_x[{n}]", "2/3", manifest) for n in range(20))
    owners = [sum(tool.owns_node(f"tests/big.py::test_x[{n}]", f"{i}/3", manifest) for i in (1, 2, 3)) for n in range(50)]
    assert owners == [1] * 50


def test_pins_are_ignored_for_another_shard_count() -> None:
    tool_spec = importlib.util.spec_from_file_location("unit_shard_under_test3", SHARD)
    tool = importlib.util.module_from_spec(tool_spec)
    tool_spec.loader.exec_module(tool)
    manifest = {"total": 3, "pins": {"tests/a.py": 3}, "split": [], "weights": {}}
    assert tool.shard_of("tests/a.py", 3, manifest) == 3
    assert tool.shard_of("tests/a.py", 4, manifest) == tool._hash_shard("tests/a.py", 4)


def test_pushes_to_main_use_the_same_three_shards_not_an_unsharded_job() -> None:
    assert not (WOODPECKER / "unit-gates-main.yml").exists(), "the unsharded 43-minute main job must be gone"
    for name in ["unit-gates.yml", *(f"unit-gates-shard-{i}.yml" for i in range(1, SHARDS + 1))]:
        doc = yaml.safe_load((WOODPECKER / name).read_text())
        assert {"event": "push", "branch": "main"} in doc["when"], name
    for i in range(1, SHARDS + 1):
        text = "\n".join(c for s in yaml.safe_load((WOODPECKER / f"unit-gates-shard-{i}.yml").read_text())["steps"] for c in s["commands"])
        assert ".ci-main-superseded" in text and "scripts/ci-pipeline-freshness.sh" in text
        supersession = [line for line in text.splitlines()
                        if "exit 0" in line and "[ -f .ci-main-superseded ]" in line]
        assert len(supersession) == 2
        assert all('"${CI_PIPELINE_EVENT:-}" = push' in line and
                   '"${CI_COMMIT_BRANCH:-}" = main' in line for line in supersession)



def test_each_shard_writes_its_own_journal_and_the_retry_history_names_the_workflow() -> None:
    assert 'ci_journal "unit-gates${HERDR_UNIT_SHARD:+-shard${HERDR_UNIT_SHARD%%/*}}"' in GATE
    plugin = (ROOT / "scripts" / "ci" / "herdr_flaky_plugin.py").read_text()
    assert "CI_WORKFLOW_NAME" in plugin


def test_two_shards_of_one_pipeline_keep_each_others_retry_history(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("flaky_under_test", ROOT / "scripts" / "ci" / "herdr_flaky_plugin.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["flaky_under_test"] = mod
    spec.loader.exec_module(mod)
    history = tmp_path / "history.jsonl"
    saved = {k: os.environ.get(k) for k in ("CI_PIPELINE_NUMBER", "CI_WORKFLOW_NAME")}
    try:
        os.environ["CI_PIPELINE_NUMBER"] = "77"
        for shard, nodeid in (("unit-gates-shard-1", "tests/a.py::t1"), ("unit-gates-shard-2", "tests/b.py::t2")):
            os.environ["CI_WORKFLOW_NAME"] = shard
            first, again, out = tmp_path / f"f-{shard}", tmp_path / f"a-{shard}", tmp_path / f"o-{shard}"
            first.write_text(json.dumps({"failed": [{"nodeid": nodeid, "summary": "boom"}], "passed": []}))
            again.write_text(json.dumps({"failed": [], "passed": [nodeid]}))
            mod.settle(str(first), str(again), str(out), history=str(history))
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    rows = [json.loads(line) for line in history.read_text().splitlines()]
    assert {r["nodeid"] for r in rows} == {"tests/a.py::t1", "tests/b.py::t2"}, rows


def test_shards_and_verifier_share_one_exchange_filesystem() -> None:
    aggregate = doc("unit-gates.yml")
    for workflow in [aggregate, *(doc(f"{name}.yml") for name in aggregate["depends_on"])]:
        assert workflow["labels"].get("egress") == "whiteale"
