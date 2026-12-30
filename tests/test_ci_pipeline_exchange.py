"""The sharded unit gates decide PR applicability ONCE per pipeline (scripts/ci/pipeline_exchange.py).

Real git repositories, real shell scripts, real concurrent processes; nothing is mocked. The thing being guaranteed is agreement between
workflows that run at different moments in separate checkouts, so each "shard" here is its own checkout of a shared bare origin.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
EXCHANGE = ROOT / "scripts" / "ci" / "pipeline_exchange.py"
APPLICABLE = ROOT / "scripts" / "ci" / "unit-gates-applicable.sh"
INTEGRATE = ROOT / "scripts" / "ci" / "integrate-main.sh"
WOODPECKER = ROOT / ".woodpecker"
SHARDS = ["unit-gates-shard-1", "unit-gates-shard-2", "unit-gates-shard-3"]
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True)
    assert out.returncode == 0, f"git {' '.join(args)}: {out.stderr}"
    return out.stdout.strip()


def commit(work: Path, path: str, text: str) -> str:
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-qm", f"touch {path}")
    return git(work, "rev-parse", "HEAD")


class Env:
    """A bare origin with main (a.py, docs/r.md) plus helpers to build PR branches and per-workflow checkouts."""

    def __init__(self, tmp: Path) -> None:
        self.tmp, self.bare, self.seed = tmp, tmp / "origin.git", tmp / "seed"
        self.exchange = tmp / "exchange"
        self.exchange.mkdir()
        git(tmp, "init", "-q", "--bare", "-b", "main", str(self.bare))
        git(tmp, "clone", "-q", str(self.bare), str(self.seed))
        git(self.seed, "checkout", "-q", "-b", "main")
        commit(self.seed, "a.py", "a = 1\n")
        commit(self.seed, "docs/r.md", "r\n")
        git(self.seed, "push", "-q", "origin", "main")
        self.main_base = git(self.seed, "rev-parse", "HEAD")
        self.n = 0

    def pr(self, path: str, branch: str = "feat") -> str:
        git(self.seed, "checkout", "-q", "-b", branch, self.main_base)
        sha = commit(self.seed, path, "changed\n")
        git(self.seed, "push", "-q", "origin", branch)
        git(self.seed, "checkout", "-q", "main")
        return sha

    def main_moves(self, path: str = "later.py") -> str:
        git(self.seed, "checkout", "-q", "main")
        sha = commit(self.seed, path, "later\n")
        git(self.seed, "push", "-q", "origin", "main")
        return sha

    def checkout(self, sha: str) -> Path:
        self.n += 1
        ws = self.tmp / f"ws{self.n}"
        ws.mkdir()
        git(ws, "init", "-q", "-b", "feat")
        git(ws, "remote", "add", "origin", f"file://{self.bare}")
        git(ws, "fetch", "-q", "--no-tags", "origin", sha)
        git(ws, "checkout", "-q", "FETCH_HEAD")
        return ws

    def env(self, sha: str, pipeline: str = "7", **extra: str) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith(("CI_", "HERDR_"))}
        return {**base, **GIT_ENV, "CI_PIPELINE_EVENT": "pull_request", "CI_COMMIT_SHA": sha, "CI_TARGET_BRANCH": "main",
                "CI_PIPELINE_NUMBER": pipeline, "CI_REPO": "acme/widgets", "HERDR_CI_EXCHANGE": str(self.exchange),
                "HERDR_EXCHANGE_WAIT_SECONDS": "0", **extra}

    def pdir(self, pipeline: str = "7") -> Path:
        return self.exchange / "acme" / "widgets" / pipeline


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def sh(script: Path, ws: Path, e: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(script), *args], cwd=ws, env=e, capture_output=True, text=True)


def ex(e: dict[str, str], *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXCHANGE), *args], env=e, capture_output=True, text=True, input=stdin)


def applicability(env: Env, sha: str, ws: Path | None = None, gate: str = "unit", pipeline: str = "7", **extra: str):
    ws = ws or env.checkout(sha)
    return sh(APPLICABLE, ws, env.env(sha, pipeline, **extra), gate)


def record(env: Env, gate: str = "unit", pipeline: str = "7") -> dict:
    return json.loads((env.pdir(pipeline) / f"{gate}-scope.json").read_text())


# --------------------------------------------------------------------------- one decision, many consumers

def test_docs_only_pr_is_exempt_for_every_shard_with_one_id(env: Env) -> None:
    sha = env.pr("docs/new.md")
    results = [applicability(env, sha) for _ in SHARDS]
    assert [r.returncode for r in results] == [3, 3, 3], [r.stdout + r.stderr for r in results]
    ids = {r.stdout.rsplit("[decision ", 1)[1].split("]")[0] for r in results}
    assert ids == {record(env)["id"]}
    rec = record(env)
    assert rec["verdict"] == "exempt" and rec["files"] == ["docs/new.md"] and rec["headSha"] == sha
    assert rec["baseSha"] == env.main_base and rec["targetSha"] == env.main_base and rec["targetBranch"] == "main"


def test_code_pr_runs_for_every_shard_with_one_id(env: Env) -> None:
    sha = env.pr("a.py")
    assert [applicability(env, sha).returncode for _ in SHARDS] == [0, 0, 0]
    assert record(env)["verdict"] == "run" and record(env)["files"] == ["a.py"]


def test_the_target_moving_between_consumers_cannot_change_the_decision(env: Env) -> None:
    sha = env.pr("docs/new.md")
    assert applicability(env, sha).returncode == 3          # shard 1 decides: docs only
    # main is rewritten under the pipeline (force push / a different merge base): a fresh diff would now see the whole history.
    git(env.seed, "checkout", "-q", "--orphan", "rewritten")
    git(env.seed, "rm", "-rfq", ".")
    commit(env.seed, "other.py", "x\n")
    git(env.seed, "push", "-fq", "origin", "rewritten:main")
    late = env.checkout(sha)
    fresh = sh(APPLICABLE, late, env.env(sha, "99"))         # a different pipeline, i.e. no record: it has to compute for itself
    assert fresh.returncode == 0 and "no merge base" in fresh.stderr, "control: recomputing against the moved target gives a different answer"
    again = sh(APPLICABLE, late, env.env(sha))
    assert again.returncode == 3, again.stdout + again.stderr
    assert "decision" in again.stdout


def test_a_run_decision_is_not_turned_into_an_exemption_by_a_later_consumer(env: Env) -> None:
    sha = env.pr("a.py")
    assert applicability(env, sha).returncode == 0
    # even if a later consumer's own base would say docs only (here: a base that is the PR head itself), the record wins
    late = applicability(env, sha, HERDR_APPLICABILITY_BASE=sha)
    assert late.returncode == 0 and "decision" in late.stdout


def test_a_record_is_per_pipeline_and_per_gate(env: Env) -> None:
    sha = env.pr("docs/new.md")
    assert applicability(env, sha, pipeline="7").returncode == 3
    code = env.pr("a.py", branch="feat2")
    assert applicability(env, code, pipeline="8").returncode == 0
    assert record(env, pipeline="7")["verdict"] == "exempt" and record(env, pipeline="8")["verdict"] == "run"
    assert applicability(env, sha, gate="ui").returncode == 3          # the ui gate has its own list and its own record
    assert (env.pdir() / "ui-scope.json").exists() and (env.pdir() / "unit-scope.json").exists()


def test_a_broken_or_tampered_record_runs_the_suite_never_exempts(env: Env) -> None:
    sha = env.pr("docs/new.md")
    assert applicability(env, sha).returncode == 3
    path = env.pdir() / "unit-scope.json"
    rec = json.loads(path.read_text())
    rec["files"] = ["docs/other.md"]                     # content no longer matches its id
    path.write_text(json.dumps(rec))
    r = applicability(env, sha)
    assert r.returncode == 0 and "fail open" in r.stderr
    path.write_text("not json")
    assert applicability(env, sha).returncode == 0


def test_an_unusable_exchange_runs_the_suite(env: Env) -> None:
    sha = env.pr("docs/new.md")
    blocker = env.tmp / "blocker"
    blocker.write_text("a file, so nothing can be created below it")
    r = applicability(env, sha, HERDR_CI_EXCHANGE=str(blocker / "x"))
    assert r.returncode == 0 and "fail open" in r.stderr


def test_pushes_and_manual_runs_always_run_and_record_nothing(env: Env) -> None:
    sha = env.pr("docs/new.md")
    for event in ("push", "manual"):
        r = sh(APPLICABLE, env.checkout(sha), env.env(sha, CI_PIPELINE_EVENT=event))
        assert r.returncode == 0 and "always runs" in r.stdout
    assert not env.pdir().exists()


def test_no_pipeline_number_decides_locally_and_records_nothing(env: Env) -> None:
    sha = env.pr("docs/new.md")
    e = env.env(sha)
    del e["CI_PIPELINE_NUMBER"]
    assert sh(APPLICABLE, env.checkout(sha), e).returncode == 3
    assert not env.pdir().exists()


# --------------------------------------------------------------------------- the atomic record

def test_concurrent_writers_leave_exactly_one_record_and_everyone_reads_it(env: Env) -> None:
    e = env.env("h" * 40)
    procs = [subprocess.Popen([sys.executable, str(EXCHANGE), "scope-decide", "unit", "main", "t" * 40, "b" * 40, "h" * 40,
                               "run" if i % 2 else "exempt", f"writer {i}"], env=e, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
             for i in range(12)]
    outs = [p.communicate(f"file{i}\n")[0] for i, p in enumerate(procs)]
    assert all(p.returncode == 0 for p in procs)
    assert len(set(outs)) == 1, "every writer must be handed the winner's record"
    assert [p.name for p in env.pdir().iterdir()] == ["unit-scope.json"], "no temp files left behind"
    assert outs[0].split("\n")[1] == record(env)["id"]


def test_the_id_is_a_content_hash(env: Env) -> None:
    e = env.env("h" * 40)
    a = ex(e, "scope-decide", "unit", "main", "t" * 40, "b" * 40, "h" * 40, "run", "r", stdin="x\n").stdout
    ex(e, "cleanup", "unit")
    b = ex(e, "scope-decide", "unit", "main", "t" * 40, "b" * 40, "h" * 40, "run", "r", stdin="x\n").stdout
    ex(e, "cleanup", "unit")
    c = ex(e, "scope-decide", "unit", "main", "t" * 40, "b" * 40, "h" * 40, "run", "r", stdin="y\n").stdout
    assert a == b and a.split("\n")[1] != c.split("\n")[1]


def test_scope_get_exits_4_when_there_is_no_record(env: Env) -> None:
    assert ex(env.env("0" * 40), "scope-get", "unit").returncode == 4


def test_the_exchange_refuses_to_work_without_a_pipeline_number_or_with_path_tricks(env: Env) -> None:
    e = env.env("0" * 40)
    no_number = {k: v for k, v in e.items() if k != "CI_PIPELINE_NUMBER"}
    assert ex(no_number, "scope-get", "unit").returncode == 1
    assert ex({**e, "CI_PIPELINE_NUMBER": "../x"}, "scope-get", "unit").returncode == 1
    assert ex({**e, "CI_REPO": "../evil/x"}, "scope-get", "unit").returncode == 1
    assert ex(e, "scope-get", "../unit").returncode == 1


# --------------------------------------------------------------------------- shard verdicts and the aggregate

def publish_all(env: Env, sha: str, status: str, workflows: list[str] = SHARDS) -> None:
    for wf in workflows:
        r = ex(env.env(sha, CI_WORKFLOW_NAME=wf), "publish", "unit", wf, status)
        assert r.returncode == 0, r.stderr


def verify(env: Env, sha: str, workflows: list[str] = SHARDS, **extra: str) -> subprocess.CompletedProcess[str]:
    return ex(env.env(sha, **extra), "verify", "unit", *workflows)


def test_docs_only_pipeline_all_shards_exempt_same_id_and_the_aggregate_passes(env: Env) -> None:
    sha = env.pr("docs/new.md")
    for _ in SHARDS:
        assert applicability(env, sha).returncode == 3
    publish_all(env, sha, "exempt")
    r = verify(env, sha)
    assert r.returncode == 0, r.stderr
    assert f"decision {record(env)['id']}" in r.stdout


def test_code_pipeline_all_shards_ran_same_id_and_the_aggregate_passes(env: Env) -> None:
    sha = env.pr("a.py")
    for _ in SHARDS:
        assert applicability(env, sha).returncode == 0
    publish_all(env, sha, "ok")
    assert verify(env, sha).returncode == 0


def test_the_aggregate_fails_when_a_shard_never_published(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok", SHARDS[:2])
    r = verify(env, sha)
    assert r.returncode == 1 and "unit-gates-shard-3: published no verdict" in r.stderr


def test_the_aggregate_fails_when_a_shard_failed(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok", SHARDS[:2])
    publish_all(env, sha, "failed", SHARDS[2:])
    r = verify(env, sha)
    assert r.returncode == 1 and "unit-gates-shard-3: failed" in r.stderr


def test_the_aggregate_fails_when_a_shard_ran_under_a_different_decision_id(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok", SHARDS[:2])
    # shard 3 saw another record (e.g. it decided for itself against a moved main)
    ex(env.env(sha), "cleanup", "unit")
    ex(env.env(sha), "scope-decide", "unit", "main", "f" * 40, "e" * 40, sha, "run", "a different decision", stdin="a.py\nb.py\n")
    publish_all(env, sha, "ok", SHARDS[2:])
    r = verify(env, sha)
    assert r.returncode == 1 and "ran under decision" in r.stderr


def test_the_aggregate_fails_a_shard_that_ran_when_the_decision_exempts_or_the_reverse(env: Env) -> None:
    docs = env.pr("docs/new.md")
    applicability(env, docs)
    publish_all(env, docs, "ok")
    r = verify(env, docs)
    assert r.returncode == 0 and "fail-open fallback" in r.stdout, "a shard that ran anyway is harmless, never a spurious red"
    code = env.pr("a.py", branch="feat2")
    applicability(env, code, pipeline="8")
    refused = ex(env.env(code, "8"), "publish", "unit", SHARDS[0], "exempt")
    assert refused.returncode == 1, "an exemption can only be published against an exempt decision"
    forged = env.pdir("8") / SHARDS[0]
    forged.mkdir()
    (forged / "verdict.json").write_text(json.dumps({"status": "exempt", "decision": record(env, pipeline="8")["id"], "headSha": code}))
    publish_all(env, code, "ok", SHARDS[1:])
    r = verify(env, code, pipeline="8")
    assert r.returncode == 1 and "exempted although" in r.stderr


def test_a_shard_that_could_not_read_the_decision_ran_everything_so_it_never_turns_the_aggregate_red(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok", SHARDS[:2])
    broken = (env.pdir() / "unit-scope.json")
    saved = broken.read_text()
    broken.write_text("garbage")
    publish_all(env, sha, "ok", SHARDS[2:])
    broken.write_text(saved)
    r = verify(env, sha)
    assert r.returncode == 0 and "fail-open fallback" in r.stdout
    # but a shard that FAILED without a decision id is still red, and a shard under another real id still is
    broken.write_text("garbage")
    publish_all(env, sha, "failed", SHARDS[2:])
    broken.write_text(saved)
    assert verify(env, sha).returncode == 1


def test_push_pipelines_need_no_record_and_pass_when_every_shard_ran(env: Env) -> None:
    sha = env.pr("a.py")
    push = {"CI_PIPELINE_EVENT": "push", "CI_COMMIT_BRANCH": "main"}
    for wf in SHARDS:
        assert ex(env.env(sha, **push), "publish", "unit", wf, "ok").returncode == 0
    assert ex(env.env(sha, **push), "verify", "unit", *SHARDS).returncode == 0
    assert ex(env.env(sha, **push), "publish", "unit", SHARDS[0], "exempt").returncode == 1
    ex(env.env(sha, **push), "publish", "unit", SHARDS[0], "failed")
    assert ex(env.env(sha, **push), "verify", "unit", *SHARDS).returncode == 1


def test_cleanup_removes_only_this_pipelines_own_files_by_exact_path(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha, pipeline="7")
    applicability(env, sha, pipeline="8")
    applicability(env, sha, pipeline="7", gate="ui")
    publish_all(env, sha, "ok")
    (env.pdir() / "unrelated.txt").write_text("keep")
    assert ex(env.env(sha), "cleanup", "unit", *SHARDS).returncode == 0
    assert sorted(p.name for p in env.pdir().iterdir()) == ["ui-scope.json", "unrelated.txt"]
    assert (env.pdir("8") / "unit-scope.json").exists(), "another pipeline's record is never touched"
    (env.pdir() / "unrelated.txt").unlink()
    ex(env.env(sha), "cleanup", "ui")
    assert not env.pdir().exists(), "an emptied pipeline directory is removed (never recursively)"


# --------------------------------------------------------------------------- integrate-main pins main for the pipeline

def test_every_workflow_of_a_pipeline_merges_the_same_pinned_main(env: Env) -> None:
    sha = env.pr("a.py")
    pinned = git(env.seed, "rev-parse", "origin/main")
    first = env.checkout(sha)
    e = env.env(sha, HERDR_PIN_GROUP="unit", CI_COMMIT_SOURCE_BRANCH="feat")
    r1 = sh(INTEGRATE, first, e)
    assert r1.returncode == 0 and "pinned" in r1.stdout, r1.stdout + r1.stderr
    moved = env.main_moves()
    second = env.checkout(sha)
    r2 = sh(INTEGRATE, second, e)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert git(second, "rev-parse", "origin/main") == pinned != moved
    assert subprocess.run(["git", "merge-base", "--is-ancestor", moved, "HEAD"], cwd=second).returncode == 1, "the moved main is not merged"
    # without a pin group (or outside CI) nothing changes: the tip is merged
    third = env.checkout(sha)
    r3 = sh(INTEGRATE, third, env.env(sha, CI_COMMIT_SOURCE_BRANCH="feat"))
    assert r3.returncode == 0 and subprocess.run(["git", "merge-base", "--is-ancestor", moved, "HEAD"], cwd=third).returncode == 0


# --------------------------------------------------------------------------- workflow wiring

def load(name: str) -> dict:
    return yaml.safe_load((WOODPECKER / name).read_text())


@pytest.mark.parametrize("i", [1, 2, 3])
def test_each_shard_publishes_ok_exempt_or_failed_under_its_own_name(i: int) -> None:
    steps = {s["name"]: s for s in load(f"unit-gates-shard-{i}.yml")["steps"]}
    ok = "\n".join(steps["publish-verdict"]["commands"])
    assert 'publish unit "${CI_WORKFLOW_NAME}" "$st"' in ok and "st=exempt" in ok and "st=ok" in ok
    assert "publish unit \"${CI_WORKFLOW_NAME}\" failed" in "\n".join(steps["publish-failed"]["commands"])
    assert steps["publish-failed"]["when"] == [{"status": "failure"}]
    assert steps["integrate-main"]["environment"] == {"HERDR_PIN_GROUP": "unit"}


def test_the_aggregate_verifies_all_three_shards_after_the_api_says_green_and_keeps_its_name() -> None:
    d = load("unit-gates.yml")
    steps = {s["name"]: s for s in d["steps"]}
    assert list(steps) == ["checkout", "unit-gates", "verify-shards", "exchange-cleanup"]
    cmds = "\n".join(steps["verify-shards"]["commands"])
    assert "pipeline_exchange.py verify unit unit-gates-shard-1 unit-gates-shard-2 unit-gates-shard-3" in cmds
    assert steps["exchange-cleanup"]["when"] == [{"status": ["success", "failure"]}]
    cmds = "\n".join(steps["exchange-cleanup"]["commands"])
    assert "pipeline_exchange.py cleanup unit unit-gates-shard-1 unit-gates-shard-2 unit-gates-shard-3" in cmds
    assert d["depends_on"] == SHARDS and d["runs_on"] == ["success", "failure"]


def test_ui_gates_records_its_decision_and_cleans_up_after_itself() -> None:
    steps = {s["name"]: s for s in load("ui-gates.yml")["steps"]}
    assert steps["integrate-main"]["environment"] == {"HERDR_PIN_GROUP": "ui"}
    assert steps["scope-cleanup"]["when"] == [{"status": ["success", "failure"]}]
    assert "pipeline_exchange.py cleanup ui" in "\n".join(steps["scope-cleanup"]["commands"])


def test_a_record_planted_for_another_commit_is_not_believed(env: Env) -> None:
    """The store is writable by PR jobs: an exempt record planted under a future pipeline number must not exempt that pipeline's commit."""
    real = env.pr("a.py")
    planted = env.env("p" * 40, pipeline="31")
    assert ex(planted, "scope-decide", "unit", "main", "t" * 40, "b" * 40, "p" * 40, "exempt", "planted", stdin="docs/x.md\n").returncode == 0
    r = applicability(env, real, pipeline="31")
    assert r.returncode == 0 and "fail open" in r.stderr, r.stdout + r.stderr
    assert ex(env.env(real, pipeline="31"), "publish", "unit", SHARDS[0], "exempt").returncode == 1


def test_no_readable_decision_passes_only_when_every_shard_really_ran(env: Env) -> None:
    sha = env.pr("a.py")
    broken = env.pdir() / "unit-scope.json"
    env.pdir().mkdir(parents=True)
    broken.write_text("garbage")
    publish_all(env, sha, "ok")
    r = verify(env, sha)
    assert r.returncode == 0 and "every shard must have run" in r.stdout
    publish_all(env, sha, "failed", SHARDS[:1])
    assert verify(env, sha).returncode == 1
    (env.pdir() / SHARDS[1] / "verdict.json").unlink()
    assert "published no verdict" in verify(env, sha).stderr


def test_cleanup_racing_writers_never_makes_a_write_fail(env: Env) -> None:
    import threading
    e = env.env("h" * 40)
    stop = threading.Event()
    failures: list[str] = []

    def cleaner() -> None:
        while not stop.is_set():
            ex(e, "cleanup", "ui")

    t = threading.Thread(target=cleaner)
    t.start()
    try:
        for i in range(25):
            r = ex(e, "scope-decide", "unit", "main", "t" * 40, "b" * 40, "h" * 40, "run", f"r{i}", stdin="x\n")
            if r.returncode != 0:
                failures.append(r.stderr)
            ex(e, "cleanup", "unit")
    finally:
        stop.set()
        t.join()
    assert failures == []


def test_a_planted_main_pin_is_ignored_unless_it_is_ancestry_of_real_main_for_this_commit(env: Env) -> None:
    sha = env.pr("a.py")
    foreign = git(env.seed, "commit-tree", "-m", "foreign", git(env.seed, "rev-parse", "main^{tree}"))
    git(env.seed, "push", "-q", "origin", f"{foreign}:refs/heads/foreign")
    tip = env.main_moves()
    # pin planted for ANOTHER commit: ignored, the tip is merged
    planted = env.env("p" * 40, HERDR_PIN_GROUP="unit")
    assert ex(planted, "pin-main", "unit", "main", foreign).returncode == 0
    ws = env.checkout(sha)
    r = sh(INTEGRATE, ws, env.env(sha, HERDR_PIN_GROUP="unit", CI_COMMIT_SOURCE_BRANCH="feat"))
    assert r.returncode == 0 and "fail open" in r.stderr and git(ws, "rev-parse", "origin/main") == tip
    # pin for the right commit but not part of main's history: also ignored
    ex(env.env(sha), "cleanup", "unit")
    assert ex(env.env(sha), "pin-main", "unit", "main", foreign).returncode == 0
    ws = env.checkout(sha)
    r = sh(INTEGRATE, ws, env.env(sha, HERDR_PIN_GROUP="unit", CI_COMMIT_SOURCE_BRANCH="feat"))
    assert r.returncode == 0 and "not an ancestor" in r.stderr and git(ws, "rev-parse", "origin/main") == tip


def test_a_verdict_stamped_for_another_commit_is_not_believed(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok")
    path = env.pdir() / SHARDS[0] / "verdict.json"
    v = json.loads(path.read_text())
    v["headSha"] = "f" * 40
    path.write_text(json.dumps(v))
    r = verify(env, sha)
    assert r.returncode == 1 and "published for commit" in r.stderr


def test_json_that_is_not_an_object_is_unusable_not_a_traceback(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    (env.pdir() / "unit-scope.json").write_text("[]")
    r = applicability(env, sha)
    assert r.returncode == 0 and "fail open" in r.stderr and "Traceback" not in r.stderr
    publish_all(env, sha, "ok")
    for wf in SHARDS:
        (env.pdir() / wf / "verdict.json").write_text("[]")
    r = verify(env, sha)
    assert r.returncode == 1 and "Traceback" not in r.stderr


def test_main_moved_check_asks_its_own_question_and_never_reads_the_pipeline_record(env: Env) -> None:
    sha = env.pr("docs/new.md")
    assert applicability(env, sha).returncode == 3           # the pipeline's record says exempt
    ws = env.checkout(sha)
    e = env.env(sha, CI_COMMIT_SOURCE_BRANCH="feat", CI_COMMIT_BRANCH="main")
    assert sh(INTEGRATE, ws, e).returncode == 0
    env.main_moves("docs/later.md")                          # main gains an uncovered file after the merge
    r = subprocess.run(["bash", str(ROOT / "scripts/ci/main-moved-check.sh")], cwd=ws, env=e, capture_output=True, text=True)
    out = r.stdout + r.stderr
    assert r.returncode == 0 and "no covered path changed" in out, "the check must diff old main..new main itself, not read the PR record: " + out


def test_a_stacked_pr_is_diffed_against_its_own_target_branch_not_main(env: Env) -> None:
    """Woodpecker exports CI_COMMIT_TARGET_BRANCH for a PR; a PR stacked on another branch must not inherit the parent's files."""
    parent = env.pr("a.py", branch="parent")
    git(env.seed, "checkout", "-q", "-b", "child", parent)
    child = commit(env.seed, "docs/child.md", "x\n")
    git(env.seed, "push", "-q", "origin", "child")
    ws = env.checkout(child)
    e = env.env(child, CI_COMMIT_TARGET_BRANCH="parent")
    e.pop("CI_TARGET_BRANCH")
    e.pop("HERDR_APPLICABILITY_BASE", None)
    r = sh(APPLICABLE, ws, e)
    assert r.returncode == 3, r.stdout + r.stderr
    assert record(env)["files"] == ["docs/child.md"] and record(env)["targetBranch"] == "parent"


def test_verify_waits_for_a_verdict_that_another_host_writes_late(env: Env) -> None:
    import threading
    import time
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok", SHARDS[:2])

    def late() -> None:
        time.sleep(2)
        publish_all(env, sha, "ok", SHARDS[2:])

    t = threading.Thread(target=late)
    t.start()
    r = ex(env.env(sha, HERDR_EXCHANGE_WAIT_SECONDS="30", HERDR_EXCHANGE_POLL_SECONDS="1"), "verify", "unit", *SHARDS)
    t.join()
    assert r.returncode == 0 and "re-reading" in r.stderr, r.stderr
    # a verdict that never arrives is still red once the grace period is over, and the directory is listed for diagnosis
    (env.pdir() / SHARDS[2] / "verdict.json").unlink()
    r = ex(env.env(sha, HERDR_EXCHANGE_WAIT_SECONDS="2", HERDR_EXCHANGE_POLL_SECONDS="1"), "verify", "unit", *SHARDS)
    assert r.returncode == 1 and "published no verdict" in r.stderr and "unit-scope.json" in r.stderr


# --------------------------------------------------------------------------- bounded retention (prune)

DAY = 86400


def _age(path: Path, days: float) -> None:
    """Backdate a path (without following a symlink) and, for a directory, everything under it."""
    t = time.time() - days * DAY
    targets = [path] + (sorted(path.rglob("*")) if path.is_dir() and not path.is_symlink() else [])
    for p in reversed(targets):
        os.utime(p, (t, t), follow_symlinks=False)


def _pdir(env: Env, owner: str, repo: str, name: str, age: float = 9, files: tuple[str, ...] = ("unit-scope.json", "shard/verdict.json")) -> Path:
    d = env.exchange / owner / repo / name
    for f in files:
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_text("x\n")
    _age(d, age)
    return d


def _prune(env: Env, **extra: str) -> subprocess.CompletedProcess[str]:
    return ex(env.env("a" * 40, "900", **extra), "prune")


def test_prune_removes_only_this_repos_old_numeric_pipeline_dirs(env: Env) -> None:
    old = _pdir(env, "acme", "widgets", "10", age=9)
    young = _pdir(env, "acme", "widgets", "11", age=2)
    one_fresh = _pdir(env, "acme", "widgets", "12", age=9)
    (one_fresh / "shard" / "verdict.json").touch()                       # one fresh file keeps the whole directory
    current = _pdir(env, "acme", "widgets", "900", age=30)
    odd = [_pdir(env, "acme", "widgets", n, age=30) for n in ("notanumber", "13x", "-5", "1.5", "0x10")]
    other_repo = _pdir(env, "acme", "gadgets", "10", age=30)
    other_owner = _pdir(env, "evil", "widgets", "10", age=30)
    outside = _pdir(env, "acme", "elsewhere", "target-outside", age=30)
    (env.exchange / "acme" / "widgets" / "14").symlink_to(outside)        # a symlink to a stale directory
    plain = env.exchange / "acme" / "widgets" / "15"
    plain.write_text("f")
    _age(plain, 30)

    r = _prune(env)
    assert r.returncode == 0, r.stderr
    assert "pruned 1 stale pipeline dir(s) older than 7 day(s)" in r.stdout, r.stdout
    assert not old.exists()
    for keep in (young, one_fresh, current, *odd, other_repo, other_owner, outside, plain):
        assert keep.exists(), f"{keep} must survive"
    assert (env.exchange / "acme" / "widgets" / "14").is_symlink()
    assert (outside / "unit-scope.json").exists(), "a symlink was followed"


def test_prune_never_follows_a_symlink_inside_a_stale_dir(env: Env) -> None:
    target = _pdir(env, "acme", "elsewhere", "1", age=30)
    stale = _pdir(env, "acme", "widgets", "20", age=9)
    (stale / "link").symlink_to(target)
    _age(stale / "link", 9)
    _age(stale, 9)
    assert _prune(env).returncode == 0
    assert not stale.exists()
    assert (target / "unit-scope.json").exists()


def test_prune_does_not_walk_through_a_symlinked_repo_or_owner_dir(env: Env) -> None:
    real = _pdir(env, "real", "widgets", "30", age=30)
    (env.exchange / "acme").mkdir()
    (env.exchange / "acme" / "widgets").symlink_to(real.parent)
    assert _prune(env).returncode == 0
    assert real.exists()


def test_prune_retention_is_configurable_and_bad_values_refuse(env: Env) -> None:
    two_days = _pdir(env, "acme", "widgets", "40", age=2)
    ancient = _pdir(env, "acme", "widgets", "41", age=400)
    for bad in ("0", "-1", "abc", "1.5", "07", "99999999999999999999"):
        r = _prune(env, HERDR_EXCHANGE_RETENTION_DAYS=bad)
        assert r.returncode == 0, bad
        assert "not pruning" in r.stderr, (bad, r.stderr)
        assert ancient.exists(), f"bad value {bad!r} deleted something"
    assert _prune(env, HERDR_EXCHANGE_PRUNE_MAX="many").returncode == 0 and ancient.exists()
    assert _prune(env, HERDR_EXCHANGE_RETENTION_DAYS="1").returncode == 0
    assert not two_days.exists() and not ancient.exists()


def test_prune_is_bounded_per_run(env: Env) -> None:
    for n in range(50, 55):
        _pdir(env, "acme", "widgets", str(n), age=40)
    r = _prune(env, HERDR_EXCHANGE_PRUNE_MAX="2")
    assert r.returncode == 0 and "pruned 2 stale pipeline dir(s)" in r.stdout and "per-run cap of 2" in r.stdout, r.stdout
    assert len([p for p in (env.exchange / "acme" / "widgets").iterdir()]) == 3


def test_prune_without_a_pipeline_context_refuses_and_exits_zero(env: Env) -> None:
    old = _pdir(env, "acme", "widgets", "60", age=40)
    e = env.env("a" * 40)
    e.pop("CI_PIPELINE_NUMBER")
    r = ex(e, "prune")
    assert r.returncode == 0 and "not pruning" in r.stderr
    assert old.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_prune_errors_only_warn_and_never_fail_the_run(env: Env) -> None:
    stuck = _pdir(env, "acme", "widgets", "70", age=40)
    hidden = _pdir(env, "acme", "widgets", "71", age=40)
    os.chmod(stuck / "shard", 0o500)        # its entries cannot be unlinked
    os.chmod(hidden / "shard", 0o000)       # its mtimes cannot be read: age unknown, so it is kept
    try:
        r = _prune(env)
        assert r.returncode == 0, r.stderr
        assert f"could not remove {stuck}" in r.stderr
        assert f"kept {hidden}" in r.stderr
        assert hidden.exists()
    finally:
        os.chmod(stuck / "shard", 0o700)
        os.chmod(hidden / "shard", 0o700)


def test_the_unit_gates_aggregate_prunes_after_verifying_and_only_best_effort() -> None:
    wf = yaml.safe_load((WOODPECKER / "unit-gates.yml").read_text())
    steps = [s["name"] for s in wf["steps"]]
    assert steps.index("verify-shards") < steps.index("exchange-cleanup")
    cleanup = next(s for s in wf["steps"] if s["name"] == "exchange-cleanup")
    prune_lines = [c for c in cleanup["commands"] if "pipeline_exchange.py prune" in c]
    assert prune_lines and all(c.rstrip().endswith("|| true") for c in prune_lines)
    assert cleanup["when"] == [{"status": ["success", "failure"]}]


# --------------------------------------------------------------------------- one cluster per pipeline, and saying where

def test_a_missing_verdict_names_the_readers_host_cluster_store_and_exact_path(env: Env) -> None:
    """Pipelines 164/205: a shard on whiteale published to BeeGFS, the aggregate on hive read Quobyte. The error must say so."""
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok", SHARDS[:2])
    r = subprocess.run([sys.executable, str(EXCHANGE), "verify", "unit", *SHARDS], capture_output=True, text=True,
                       env=env.env(sha, SLURM_CLUSTER_NAME="hive", SLURM_JOB_ID="26698248"))
    assert r.returncode == 1
    expected = env.pdir() / "unit-gates-shard-3" / "verdict.json"
    line = next(row for row in r.stderr.splitlines() if "unit-gates-shard-3: published no verdict" in row)
    assert str(expected) in line and "cluster=hive" in line and f"host={socket.gethostname().split('.')[0]}" in line
    assert "store=" in line and "another cluster" in line
    assert f"verify: reading {env.pdir()} from host=" in r.stdout


def test_every_verdict_records_the_host_and_cluster_that_wrote_it(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    r = ex(env.env(sha, SLURM_CLUSTER_NAME="whiteale", SLURM_JOB_ID="19847"), "publish", "unit", SHARDS[0], "ok")
    assert r.returncode == 0 and "cluster=whiteale" in r.stdout
    v = json.loads((env.pdir() / SHARDS[0] / "verdict.json").read_text())
    assert v["writer"]["cluster"] == "whiteale" and v["writer"]["slurmJob"] == "19847"
    assert v["writer"]["host"] == socket.gethostname().split(".")[0] and v["writer"]["store"]
    publish_all(env, sha, "ok", SHARDS[1:])
    r = verify(env, sha)
    assert r.returncode == 0 and "written by host=" in r.stdout and "cluster=whiteale" in r.stdout


@pytest.mark.skipif(not Path("/proc/self/mountinfo").exists(), reason="needs Linux /proc/self/mountinfo")
def test_the_store_is_the_filesystem_type_and_source_under_the_path(tmp_path: Path) -> None:
    sys.path.insert(0, str(EXCHANGE.parent))
    try:
        import pipeline_exchange as pe
    finally:
        sys.path.pop(0)
    if not shutil.which("findmnt"):
        pytest.skip("findmnt unavailable")
    out = subprocess.run(["findmnt", "-n", "--nofsroot", "-o", "FSTYPE,SOURCE", "--target", str(tmp_path)], capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip("findmnt unavailable")
    # Stacked mounts at one point (a container's /tmp bind over the host's) print one line each; the last is the visible one.
    assert pe._mount_of(tmp_path).split() == out.stdout.strip().splitlines()[-1].split()


def test_every_workflow_of_the_unit_exchange_runs_on_one_cluster() -> None:
    """egress=whiteale is advertised only by whiteale pools: all four unit workflows land on one filesystem."""
    for name in [*SHARDS, "unit-gates"]:
        labels = load(f"{name}.yml")["labels"]
        assert labels.get("egress") == "whiteale", name


def test_a_planted_writer_that_is_not_an_object_is_reported_not_a_traceback(env: Env) -> None:
    sha = env.pr("a.py")
    applicability(env, sha)
    publish_all(env, sha, "ok")
    f = env.pdir() / SHARDS[0] / "verdict.json"
    v = json.loads(f.read_text())
    v["writer"] = "planted"
    f.write_text(json.dumps(v))
    r = verify(env, sha)
    assert r.returncode == 0 and "Traceback" not in r.stderr and "written by host=unknown" in r.stdout


def test_worker_metadata_is_bounded_and_single_line():
    from scripts.ci.pipeline_exchange import describe, where

    assert describe({"host":"first\nsecond","cluster":{"nested":"value"},"store":"x"*4096}) == (
        "host=unknown cluster=unknown store=unknown")
    facts = where(env={"SLURM_CLUSTER_NAME":"one\ntwo","SLURM_JOB_ID":"wrong value"})
    assert facts["cluster"]=="unknown" and not facts["slurmJob"]
