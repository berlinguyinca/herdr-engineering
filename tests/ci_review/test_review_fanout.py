"""Reviewer accounts, parallel workers, the whiteale Slurm fan-out and the out-of-usage outage
(deploy/ci-review/review_fanout.py, deploy/ci-review/review-worker.py, always-on-review.py `poll`).

Same real fixtures as test_always_on_review.py: a temp git origin and clone, the stand-in `gh`. The code under test runs
for real, including review-worker.py (the gate, the git mirror it receives pushes into, and the job it runs). Only the
external processes are stand-ins at the process boundary: `claude` (answers from a JSON script and logs what it saw),
and for the cluster `ssh` (runs the gate locally with SSH_ORIGINAL_COMMAND, as sshd's forced command does), `sbatch`
(starts the --wrap command detached with SLURM_JOB_ID, as a compute node would), `squeue`, `sacct` and `scancel`.
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "deploy/ci-review/review-worker.py"
REPO = "acme/widget"
TOKEN_A = "sk-ant-oat01-AAAAAAAAAAAAAAAAtokenA"
TOKEN_B = "sk-ant-oat01-BBBBBBBBBBBBBBBBtokenB"
API_KEY = "sk-ant-api03-CCCCCCCCCCCCCCCCapikey"

FAKE_CLAUDE = r'''#!@PYTHON@
import json, os, re, sys, time
d = os.path.dirname(os.path.abspath(__file__))
cfg = json.load(open(os.path.join(d, "claude.json")))
argv = sys.argv[1:]
system = argv[argv.index("--append-system-prompt") + 1]
sha = re.search(r"at commit ([0-9a-f]{40})", system).group(1)
cred = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY") or ""
tag = cred[-6:] if cred else "login"
start = time.time()
time.sleep(cfg.get("sleep", 0))
entry = {"tag": tag, "sha": sha, "cwd": os.getcwd(), "env": sorted(os.environ), "start": start, "end": time.time(),
         "kind": "oauth" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else "api" if os.environ.get("ANTHROPIC_API_KEY") else "login",
         "git": os.path.exists(".git"), "link_is_symlink": os.path.islink("src/link"),
         "link_text": open("src/link").read() if os.path.lexists("src/link") and not os.path.islink("src/link") else None,
         "home": os.environ.get("HOME"), "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}
with open(os.path.join(d, "claude-calls.log"), "a") as fh:
    fh.write(json.dumps(entry) + "\n")
if tag in cfg.get("limited", []):
    sys.stdout.write(json.dumps({"is_error": True, "result": "You've hit your limit", "subtype": "error",
                                  "error": "Claude AI usage limit reached"}))
    sys.exit(1)
why = cfg.get("why", "fine").replace("@CRED", cred)
ans = {"head_sha": sha, "verdict": "approve", "checked": ["code", "security", "tests"],
        "findings": [{"file": "src/a.py", "line": 2, "severity": "note", "category": "code", "why": why}]}
sys.stdout.write(json.dumps({"is_error": False, "result": json.dumps(ans), "structured_output": ans,
                              "total_cost_usd": cfg.get("cost", 0.5), "usage": {"input_tokens": 10, "output_tokens": 5},
                              "modelUsage": {"claude-opus-5-5": {}}}))
'''

FAKE_SSH = r'''#!@PYTHON@
import json, os, sys
d = os.path.dirname(os.path.abspath(__file__))
args, i = sys.argv[1:], 0
while i < len(args) and args[i].startswith("-"):
    i += 2 if args[i] in ("-o", "-i", "-p", "-l", "-F", "-E", "-J") else 1
host, words = args[i], args[i + 1:]
cmd = " ".join(words)
with open(os.path.join(d, "ssh.log"), "a") as fh:
    fh.write(json.dumps({"host": host, "cmd": cmd}) + "\n")
env = dict(os.environ, SSH_ORIGINAL_COMMAND=cmd)
os.execve(@PYTHON_R@, [@PYTHON_R@, @WORKER_R@, "--config", os.path.join(d, "worker.json"), "gate"], env)
'''

FAKE_SBATCH = r'''#!@PYTHON@
import json, os, subprocess, sys
d = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(d, "sbatch.log"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
n_path = os.path.join(d, "slurm-next")
n = int(open(n_path).read()) if os.path.exists(n_path) else 1000
open(n_path, "w").write(str(n + 1))
out = argv[argv.index("--output") + 1]
wrap = argv[argv.index("--wrap") + 1]
# --export NONE: the job starts with SLURM_* only (and the PATH a node gives a batch shell)
p = subprocess.Popen(["/bin/sh", "-c", wrap], cwd=argv[argv.index("--chdir") + 1], start_new_session=True,
                     env={"SLURM_JOB_ID": str(n), "PATH": "/usr/bin:/bin"}, stdout=open(out, "w"), stderr=subprocess.STDOUT)
os.makedirs(os.path.join(d, "jobs"), exist_ok=True)
open(os.path.join(d, "jobs", str(n)), "w").write(str(p.pid))
print(n)
'''

FAKE_SQUEUE = r'''#!@PYTHON@
import os, sys
d = os.path.dirname(os.path.abspath(__file__))
def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:                                      # a zombie (exited, not yet reaped) is finished
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return True
jobs = os.path.join(d, "jobs")
ids = sorted(os.listdir(jobs)) if os.path.isdir(jobs) else []
live = [j for j in ids if alive(int(open(os.path.join(jobs, j)).read()))]
argv = sys.argv[1:]
if "-j" in argv:
    j = argv[argv.index("-j") + 1]
    print("RUNNING" if j in live else "")
else:
    print("\n".join(live))
'''

FAKE_SACCT = "#!/bin/sh\necho COMPLETED\n"
FAKE_SCANCEL = r'''#!@PYTHON@
import os, signal, sys
d = os.path.dirname(os.path.abspath(__file__))
open(os.path.join(d, "scancel.log"), "a").write(" ".join(sys.argv[1:]) + "\n")
p = os.path.join(d, "jobs", sys.argv[1])
if os.path.exists(p):
    try:
        os.killpg(int(open(p).read()), signal.SIGKILL)
    except OSError:
        pass
'''


def write_exe(path: Path, body: str, python: str = sys.executable, worker: str = str(WORKER)) -> None:
    path.write_text(body.replace("@PYTHON_R@", repr(python)).replace("@WORKER_R@", repr(worker))
                    .replace("@PYTHON@", python))
    path.chmod(0o755)


def set_secret(env, name: str, value: str) -> None:
    d = env.home / ".config/herdr-engineering/secrets"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    (d / name).write_text(value + "\n")
    (d / name).chmod(0o600)


def claude(env, **cfg) -> None:
    (env.bin / "claude.json").write_text(json.dumps(cfg))


def calls(env) -> list[dict]:
    p = env.bin / "claude-calls.log"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def jsonl(env, name: str) -> list[dict]:
    p = env.tmp / "state" / name
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def add_pr(env, n: int, updated: str = "2026-12-16T00:00:00Z", symlink: bool = False) -> str:
    sh = sys.modules["conftest_test_always_on_review"].sh
    sh("git", "checkout", "-q", "-B", f"pr{n}", env.base, cwd=env.clone)
    (env.clone / "src/a.py").write_text(f"def f(x):\n    return eval(x) + {n}\n")
    if symlink:
        os.symlink("/etc/passwd", env.clone / "src/link")
        sh("git", "add", "src/link", cwd=env.clone)
    sh("git", "commit", "-qam", f"pr {n}", cwd=env.clone)
    head = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    sh("git", "push", "-q", "origin", f"+{head}:refs/pull/{n}/head", cwd=env.clone)
    diff = sh("git", "diff", f"{env.base}...{head}", cwd=env.clone) + "\n"
    st = env.gh_state()
    st["prs"][str(n)] = {"head": head, "diff": diff, "updated_at": updated}
    st["statuses"][head] = []
    env.write_gh(st)
    return head


def agent(env, sha: str) -> list[dict]:
    return [s for s in env.gh_state().get("statuses", {}).get(sha, []) if s["context"] == "Opus agent review"]


GH_SERIAL = r'''#!@PYTHON@
import fcntl, os, subprocess, sys
d = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(d, "gh.lock"), "a") as lk:      # the stand-in gh rewrites one JSON file: one call at a time
    fcntl.flock(lk, fcntl.LOCK_EX)
    sys.exit(subprocess.run([sys.executable, os.path.join(d, "gh-real"), *sys.argv[1:]]).returncode)
'''


@pytest.fixture
def env(review_env):
    (review_env.bin / "gh").rename(review_env.bin / "gh-real")
    write_exe(review_env.bin / "gh", GH_SERIAL)
    write_exe(review_env.bin / "claude", FAKE_CLAUDE, python=sys.executable)
    claude(review_env)
    review_env.update_gh(prs={}, statuses={}, check_runs={})
    return review_env


def base_cfg(extra: str = "") -> str:
    return "backfill: true\ntiers: {tier1: {enabled: false}}\n" + textwrap.dedent(extra)


ACCOUNTS_AB = """\
accounts:
  - {name: a, kind: oauth_token, secret: REVIEW_TOKEN_A}
  - {name: b, kind: oauth_token, secret: REVIEW_TOKEN_B}
"""


# ---------------- the worker script itself ----------------

def load_worker():
    import importlib.util
    spec = importlib.util.spec_from_file_location("review_worker", WORKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_worker_parses_as_python_3_9():
    ast.parse(WORKER.read_text(), feature_version=(3, 9))     # the system python3 on whiteale is 3.9


def test_worker_builds_exactly_the_read_only_claude_command_line(env):
    w, r = load_worker(), env.mod._reviewer
    schema = json.dumps(r.VERDICT_SCHEMA, separators=(",", ":"))
    assert w.claude_argv("/opt/claude", "opus", schema, "SYSTEM", 40) == \
        r.claude_argv("/opt/claude", [], "opus", "SYSTEM", 40)


# ---------------- configuration ----------------

@pytest.mark.parametrize("extra, why", [
    ("executor: {kind: slurm, slurm: {host: w@h}}\n", "needs accounts"),
    ("executor: {kind: slurm, slurm: {host: w@h}}\naccounts: [{name: me, kind: login}]\n", "cannot run on Slurm"),
    ("accounts: [{name: a, kind: oauth_token, secret: lower}]\n", "secret NAME"),
    ("accounts: [{name: a, kind: login, secret: X_Y}]\n", "takes no secret"),
    ("accounts: [{name: a, kind: api_key, secret: K1}, {name: a, kind: api_key, secret: K2}]\n", "must differ"),
    ("accounts: [{name: a, kind: magic}]\n", "kind must be"),
    ("accounts: [{name: a, kind: api_key, secret: K1, daily_budget_usd: 0}]\n", "positive"),
    ("executor: {workers: 0}\n", "workers"),
    ("usage: {strategy: random}\n", "strategy"),
    ("executor: {kind: slurm, slurm: {host: 'a b'}}\naccounts: [{name: a, kind: api_key, secret: K1}]\n", "host"),
    ("executor: {kind: slurm, slurm: {host: w@h, max_time_s: 600}}\naccounts: [{name: a, kind: api_key, secret: K1}]\n",
     "above executor.slurm.max_time_s"),
])
def test_bad_fanout_config_is_refused(env, extra, why, capsys):
    env.config(extra)
    assert env.run("show-command", "--tier", "tier2") == env.mod.REFUSED
    assert why in capsys.readouterr().err


# ---------------- accounts ----------------

def test_account_failover_in_one_review(env):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    head = add_pr(env, 7)
    env.config(base_cfg(ACCOUNTS_AB + "usage: {retry_minutes: 30}\n"), post=True, wait=False)
    claude(env, limited=[TOKEN_A[-6:]])
    assert env.review("tier2", post=True) == env.mod.OK
    got = calls(env)
    assert [c["tag"] for c in got] == [TOKEN_A[-6:], TOKEN_B[-6:]]          # A out of usage, B in the same review
    assert all(c["kind"] == "oauth" and c["config_dir"] and c["config_dir"] != c["home"] for c in got)
    assert "ANTHROPIC_API_KEY" not in got[1]["env"]                         # only the account's own variable
    assert agent(env, head)[0]["state"] == "success"
    assert [r["account"] for r in jsonl(env, "accounts.jsonl")] == ["b"]
    assert jsonl(env, "reviews.jsonl")[-1]["usage"]["account"] == "b"
    # A stays skipped for retry_minutes: a forced re-review goes straight to B
    assert env.review("tier2", "--force", post=True) == env.mod.OK
    assert [c["tag"] for c in calls(env)][2:] == [TOKEN_B[-6:]]


def test_round_robin_spreads_reviews_over_accounts(env):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    add_pr(env, 7)
    env.config(base_cfg(ACCOUNTS_AB + "usage: {strategy: round_robin}\n"), post=True, wait=False)
    for _ in range(3):
        assert env.review("tier2", "--force", post=True) == env.mod.OK
    assert [c["tag"] for c in calls(env)] == [TOKEN_A[-6:], TOKEN_B[-6:], TOKEN_A[-6:]]


def test_api_key_account_gets_only_its_key_and_stops_at_its_daily_cap(env, capsys):
    set_secret(env, "REVIEW_API_KEY", API_KEY)
    head = add_pr(env, 7)
    env.config(base_cfg("accounts: [{name: paid, kind: api_key, secret: REVIEW_API_KEY, daily_budget_usd: 0.9}]\n"),
               post=True, wait=False)
    claude(env, cost=0.5, why="leaked @CRED")                  # a reviewer that tries to leak its key into a note
    assert env.review("tier2", post=True) == env.mod.OK
    c = calls(env)[0]
    assert c["kind"] == "api" and c["tag"] == API_KEY[-6:] and "CLAUDE_CODE_OAUTH_TOKEN" not in c["env"]
    assert API_KEY not in json.dumps(env.gh_state()) and API_KEY not in (env.tmp / "state/reviews.jsonl").read_text()
    assert env.review("tier2", "--force", post=True) == env.mod.OK        # $0.50 of $0.90: still allowed
    assert env.review("tier2", "--force", post=True) == env.mod.FAILED    # $1.00: the cap holds, nothing runs
    assert len(calls(env)) == 2 and "daily budget used" in capsys.readouterr().err
    states = [(x["state"], x["description"][:30]) for x in agent(env, head)]
    assert states[0] == ("pending", "Reviewer out of usage since 20") and any(st == "success" for st, _ in states)


def test_a_missing_secret_is_named_not_guessed(env, capsys):
    add_pr(env, 7)
    env.config(base_cfg("accounts: [{name: a, kind: oauth_token, secret: REVIEW_TOKEN_MISSING}]\n"), post=True, wait=False)
    assert env.review("tier2", post=True) == env.mod.REFUSED
    assert "herdr-eng secret set REVIEW_TOKEN_MISSING" in capsys.readouterr().err and calls(env) == []


# ---------------- parallel workers ----------------

def test_parallel_poll_reviews_each_head_once(env):
    heads = [add_pr(env, n, f"2026-12-1{n - 5}T00:00:00Z") for n in (6, 7, 8)]
    env.config(base_cfg("executor: {workers: 2}\npoll: {max_per_run: 5}\n"), post=True, wait=False)
    claude(env, sleep=1.5)
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    got = calls(env)
    assert sorted(c["sha"] for c in got) == sorted(heads)                   # each head exactly one reviewer run
    for h in heads:
        assert [s["state"] for s in agent(env, h)] == ["success", "pending"]  # one claim, one terminal status
    first, second = sorted(got, key=lambda c: c["start"])[:2]
    assert second["start"] < first["end"]                                   # two ran at the same time
    s = jsonl(env, "poll.jsonl")[-1]
    assert s["workers"] == 2 and s["busy_max"] == 2 and s["reviewed"] == 3 and s["in_scope"] == 3
    # a second poll finds nothing to do: no head is reviewed twice
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert len(calls(env)) == 3


def test_parallel_poll_respects_max_per_run(env, capsys):
    for n in (6, 7, 8):
        add_pr(env, n, f"2026-12-1{n - 5}T00:00:00Z")
    env.config(base_cfg("executor: {workers: 2}\npoll: {max_per_run: 2}\n"), post=True, wait=False)
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert len(calls(env)) == 2 and "max_per_run reached; 1 head(s) wait" in capsys.readouterr().err
    assert jsonl(env, "poll.jsonl")[-1]["max_per_run_reached"] is True


# ---------------- out of usage: degrade, do not stop ----------------

def test_outage_status_alert_and_recovery(env):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A)
    h7, h8 = add_pr(env, 7, "2026-12-14T00:00:00Z"), add_pr(env, 8, "2026-12-15T00:00:00Z")
    alert_file = env.tmp / "alert.txt"
    env.config(base_cfg("accounts: [{name: a, kind: oauth_token, secret: REVIEW_TOKEN_A}]\n"
                        "usage: {retry_minutes: 30}\n"
                        f"alerts: {{command: [{sys.executable}, -c, 'import sys; open(sys.argv[1], \"a\").write("
                        f"sys.stdin.read() + chr(10))', {alert_file}]}}\n"), post=True, wait=False)
    claude(env, limited=[TOKEN_A[-6:]])
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.FAILED
    since = json.loads((env.tmp / "state/fanout.json").read_text())["outage"]["since"]
    desc = f"Reviewer out of usage since {since[:16].replace('T', ' ')}Z, retrying"
    for h in (h7, h8):                                  # the head that hit the limit and the one after it
        assert agent(env, h)[0]["state"] == "pending" and agent(env, h)[0]["description"] == desc
    assert len(calls(env)) == 1                         # no reviewer started after the limit
    assert [a["kind"] for a in jsonl(env, "alerts.jsonl")] == ["reviewer_out_of_usage"]
    assert "reviewer_out_of_usage" in alert_file.read_text()                 # the alert command got the row
    # still out (inside retry_minutes): nothing is tried, nothing posted twice, one alert per outage
    posted = len(env.statuses_posted())
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert len(calls(env)) == 1 and len(env.statuses_posted()) == posted
    assert [a["kind"] for a in jsonl(env, "alerts.jsonl")] == ["reviewer_out_of_usage"]
    s = jsonl(env, "poll.jsonl")[-1]
    assert s["out_of_usage_since"] == since and s["accounts"]["a"].startswith("out of usage until")
    # quota is back (the account's mark has run out): both waiting heads are reviewed despite the fresh pending
    claude(env)
    env.mod.fanout.Store(env.mod.load_config(str(env.cfg_path))).put("account:a", limited_until=0)
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert agent(env, h7)[0]["state"] == "success" and agent(env, h8)[0]["state"] == "success"
    assert [a["kind"] for a in jsonl(env, "alerts.jsonl")] == ["reviewer_out_of_usage", "reviewer_recovered"]
    assert jsonl(env, "poll.jsonl")[-1]["out_of_usage_since"] == ""


def test_marked_out_accounts_start_no_reviewer_but_the_local_gate_and_codex_still_decide(env, pipeline_helpers):
    P = pipeline_helpers
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A)
    h7 = add_pr(env, 7)
    sh = sys.modules["conftest_test_always_on_review"].sh
    sh("git", "checkout", "-q", "-B", "pr8", env.base, cwd=env.clone)                 # a risky head: deploy/**
    (env.clone / "deploy").mkdir(exist_ok=True)
    (env.clone / "deploy/x.sh").write_text("echo hi\n")
    sh("git", "add", ".", cwd=env.clone), sh("git", "commit", "-qm", "risky", cwd=env.clone)
    h8 = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    sh("git", "push", "-q", "origin", f"+{h8}:refs/pull/8/head", cwd=env.clone)
    st = env.gh_state()
    st["prs"]["8"] = {"head": h8, "diff": sh("git", "diff", f"{env.base}...{h8}", cwd=env.clone) + "\n",
                      "updated_at": "2026-12-16T00:00:00Z"}
    st["statuses"][h8] = []
    env.write_gh(st)
    P.set_base_file(env, P.ON)
    P.add_status(env, sha=h7), P.add_comment(env, sha=h7)
    P.add_status(env, sha=h8), P.add_comment(env, sha=h8)
    env.config(base_cfg("accounts: [{name: a, kind: oauth_token, secret: REVIEW_TOKEN_A}]\n"
                        "usage: {retry_minutes: 60}\n"), post=True, wait=False)
    env.mod.fanout.AccountPool(env.mod.load_config(str(env.cfg_path))).mark_limited(
        env.mod.fanout.Account("a", "oauth_token", "REVIEW_TOKEN_A"), "usage limit (setup)")
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert calls(env) == []                                                 # no reviewer while every account is out
    assert agent(env, h7)[0]["state"] == "success"                          # non-risky: the local result merges it
    # risky at mode on: Codex stands in for Opus exactly as it did before accounts existed (no claude run started)
    assert agent(env, h8)[0]["description"].startswith("Approved by Codex fallback: Opus out of usage")
    assert jsonl(env, "poll.jsonl")[-1]["accounts"]["a"].startswith("out of usage until")


# ---------------- the whiteale Slurm fan-out ----------------

class Cluster:
    """The stand-in cluster around the REAL review-worker.py: stand-in ssh/sbatch/squeue/sacct/scancel in env.bin, the
    worker's config, its mirrors, job directories and node scratch under the test's temp dir."""

    def __init__(self, env, allowed=("REVIEW_TOKEN_A", "REVIEW_TOKEN_B"), forbidden=()):
        self.env, b = env, env.bin
        for name, body in (("ssh", FAKE_SSH), ("sbatch", FAKE_SBATCH), ("squeue", FAKE_SQUEUE),
                           ("scancel", FAKE_SCANCEL)):
            write_exe(b / name, body, python=sys.executable, worker=str(WORKER))
        write_exe(b / "sacct", FAKE_SACCT)
        self.root = env.tmp / "cluster"
        (self.root / "scratch").mkdir(parents=True)
        (b / "worker.json").write_text(json.dumps({
            "jobs_dir": str(self.root / "jobs"), "mirrors_dir": str(self.root / "mirrors"),
            "scratch_dir": str(self.root / "scratch"), "secrets_dir": str(env.home / ".config/herdr-engineering/secrets"),
            "allowed_secrets": list(allowed), "claude": str(b / "claude"), "python": sys.executable,
            "git": subprocess.run(["sh", "-c", "command -v git"], capture_output=True, text=True).stdout.strip(),
            "sbatch": str(b / "sbatch"), "squeue": str(b / "squeue"), "sacct": str(b / "sacct"),
            "scancel": str(b / "scancel"), "max_jobs": 4, "forbidden_hosts": list(forbidden)}))

    def cfg(self, extra: str = "") -> str:
        return base_cfg(ACCOUNTS_AB + textwrap.dedent(f"""\
            executor:
              kind: slurm
              workers: 2
              slurm: {{ssh: [{self.env.bin / 'ssh'}], host: review@cluster, poll_s: 0.1, queue_timeout_s: 30}}
            """) + extra)

    def log(self, name: str) -> list:
        p = self.env.bin / name
        return [json.loads(x) if x.startswith(("{", "[")) else x for x in p.read_text().splitlines()] if p.exists() else []


def test_slurm_fanout_end_to_end(env):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    h6, h7 = add_pr(env, 6, "2026-12-10T00:00:00Z", symlink=True), add_pr(env, 7, "2026-12-11T00:00:00Z")
    env.config(c.cfg(), post=True, wait=False)
    claude(env, sleep=1.0, why="leaked @CRED")
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    got = sorted(calls(env), key=lambda x: x["start"])
    assert sorted(x["sha"] for x in got) == sorted([h6, h7]) and got[1]["start"] < got[0]["end"]   # 2 jobs at once
    for x in got:                                    # each job: its own scratch tree on the node, nothing shared
        assert x["cwd"].startswith(str(c.root / "scratch")) and not x["git"]
        assert x["home"].startswith(str(c.root / "scratch")) and x["config_dir"].startswith(str(c.root / "scratch"))
        assert set(x["env"]) <= {"PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "CLAUDE_CONFIG_DIR",
                                 "DISABLE_AUTOUPDATER", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                                 "CLAUDE_CODE_OAUTH_TOKEN", "__CF_USER_TEXT_ENCODING", "PWD", "SHLVL", "_"}
    six = next(x for x in got if x["sha"] == h6)
    assert six["link_is_symlink"] is False and six["link_text"] == "/etc/passwd"   # a link is a file, never followed
    assert len({x["cwd"] for x in got}) == 2
    for h in (h6, h7):
        assert agent(env, h)[0]["state"] == "success"
    # the secret: read on the node from the secrets dir, never on a command line, in the job JSON, in a log or result
    everything = json.dumps([c.log("ssh.log"), c.log("sbatch.log")]) + json.dumps(env.gh_state()) + \
        (env.tmp / "state/reviews.jsonl").read_text()
    assert TOKEN_A not in everything and TOKEN_B not in everything
    sb = c.log("sbatch.log")
    assert len(sb) == 2 and all(a[a.index("--partition") + 1] == "low" and "--mem" in a and a[a.index("--export") + 1]
                                == "NONE" for a in sb)
    assert not list((c.root / "scratch").iterdir()) and not list((c.root / "jobs").iterdir())   # cleaned up
    assert json.loads((env.tmp / "state/fanout.json").read_text()).keys() <= {"account:a", "account:b"}
    assert {r.get("usage", {}).get("node") for r in jsonl(env, "reviews.jsonl")} == {socket.gethostname().split(".")[0]}


def test_slurm_usage_limit_fails_over_to_the_next_account(env):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    claude(env, limited=[TOKEN_A[-6:]])
    assert env.review("tier2", post=True) == env.mod.OK
    assert [x["tag"] for x in calls(env)] == [TOKEN_A[-6:], TOKEN_B[-6:]]
    assert agent(env, head)[0]["state"] == "success" and len(c.log("sbatch.log")) == 2


def test_slurm_refuses_a_secret_the_cluster_does_not_allow(env, capsys):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A)
    c = Cluster(env, allowed=("REVIEW_TOKEN_B",))
    add_pr(env, 7)
    env.config(c.cfg().replace("  - {name: b, kind: oauth_token, secret: REVIEW_TOKEN_B}\n", ""), post=True, wait=False)
    assert env.review("tier2", post=True) == env.mod.FAILED
    assert "secret REVIEW_TOKEN_A is not allowed on this cluster" in capsys.readouterr().err
    assert c.log("sbatch.log") == [] and calls(env) == []


def test_slurm_job_refuses_the_head_node(env, capsys):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env, forbidden=(socket.gethostname().split(".")[0],))
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    assert env.review("tier2", post=True) == env.mod.FAILED
    assert "refusing to run a review on" in capsys.readouterr().err and calls(env) == []
    assert [s["state"] for s in agent(env, head)] == ["pending"]          # never success or failure by guesswork


def kill_coordinator_after_submit(env, c) -> None:
    """Start `review --post` in its own process group and SIGKILL it once its Slurm job is submitted."""
    code = ("import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('aor', {str(ROOT / 'deploy/ci-review/always-on-review.py')!r})\n"
            "m = importlib.util.module_from_spec(spec); sys.modules['aor'] = m; spec.loader.exec_module(m)\n"
            f"m.main(['review', '--repo', {REPO!r}, '--pr', '7', '--tier', 'tier2', '--config', {str(env.cfg_path)!r}, '--post'])\n")
    coord = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stderr=subprocess.DEVNULL)
    for _ in range(200):
        if c.log("sbatch.log"):
            break
        time.sleep(0.05)
    time.sleep(0.5)
    os.killpg(coord.pid, signal.SIGKILL)
    coord.wait()


def test_a_live_claim_is_adopted_not_resubmitted(env):
    """The coordinator is killed while its job runs; the next run adopts that job (one sbatch, one reviewer run)."""
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    claude(env, sleep=4)
    kill_coordinator_after_submit(env, c)
    claims = {k: v for k, v in json.loads((env.tmp / "state/fanout.json").read_text()).items() if k.startswith("job:")}
    assert len(claims) == 1 and next(iter(claims.values()))["sha"] == head
    assert env.review("tier2", post=True) == env.mod.OK                  # fresh "Review running" pending: still adopted
    assert len(c.log("sbatch.log")) == 1 and len(calls(env)) == 1
    assert agent(env, head)[0]["state"] == "success"


def test_an_expired_claim_is_cancelled_and_resubmitted(env):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    m = env.mod
    key = m.fanout.claim_key(REPO, 7, head, "opus", "", False)
    m.fanout.Store(m.load_config(str(env.cfg_path))).put(f"job:{key}", id="f" * 32, sha=head, deadline=time.time() - 1)
    assert env.review("tier2", post=True) == env.mod.OK
    cmds = [x["cmd"] for x in c.log("ssh.log")]
    assert f"cancel {'f' * 32}" in cmds and len(c.log("sbatch.log")) == 1
    assert agent(env, head)[0]["state"] == "success"


def test_a_busy_cluster_is_no_strike_against_the_pr(env, capsys):
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    w = json.loads((env.bin / "worker.json").read_text())
    (env.bin / "worker.json").write_text(json.dumps({**w, "max_jobs": 0}))
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    assert env.review("tier2", post=True) == env.mod.FAILED
    assert "no free review worker" in capsys.readouterr().err
    sp = env.tmp / "state/state.json"
    st = json.loads(sp.read_text()) if sp.exists() else {}
    assert not st.get(f"{REPO}#7#tier2", {}).get("failures")              # no cooldown strike
    assert not any(k.startswith("job:") for k in json.loads((env.tmp / "state/fanout.json").read_text()))
    assert agent(env, head)[0]["state"] == "pending"                     # its own "Review running" is still there,
    (env.bin / "worker.json").write_text(json.dumps({**w, "max_jobs": 4}))   # yet the next poll with a free worker
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK      # reviews it, not pending_stale_minutes later
    assert len(c.log("sbatch.log")) == 1 and agent(env, head)[0]["state"] == "success"


def test_an_adopted_job_is_booked_to_the_account_it_runs_on(env):
    """The killed run's job runs on account b (a was out then). a is available again when the next run adopts the job:
    the spend and usage.account name b, the account the job really used, not a, the first in failover order."""
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    head = add_pr(env, 7)
    env.config(c.cfg("usage: {retry_minutes: 60}\n"), post=True, wait=False)
    m = env.mod
    cfg = m.load_config(str(env.cfg_path))
    m.fanout.AccountPool(cfg).mark_limited(m.fanout.Account("a", "oauth_token", "REVIEW_TOKEN_A"), "usage limit (setup)")
    claude(env, sleep=4)
    kill_coordinator_after_submit(env, c)
    m.fanout.Store(cfg).put("account:a", limited_until=0)                # a is back before the job is adopted
    assert env.review("tier2", post=True) == env.mod.OK
    assert len(c.log("sbatch.log")) == 1 and [x["tag"] for x in calls(env)] == [TOKEN_B[-6:]]
    assert [r["account"] for r in jsonl(env, "accounts.jsonl")] == ["b"]
    assert jsonl(env, "reviews.jsonl")[-1]["usage"]["account"] == "b"
    assert agent(env, head)[0]["state"] == "success"


def test_a_claim_for_a_job_that_never_reached_the_cluster_is_resubmitted(env):
    """Killed between writing the claim and the submit: the gate knows no such job. The next run submits it afresh
    in the same review; nothing counts against the PR."""
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    m = env.mod
    key = m.fanout.claim_key(REPO, 7, head, "opus", "", False)
    m.fanout.Store(m.load_config(str(env.cfg_path))).put(f"job:{key}", id="e" * 32, sha=head, account="a",
                                                          deadline=time.time() + 3600)
    assert env.review("tier2", post=True) == env.mod.OK
    assert f"status {'e' * 32}" in [x["cmd"] for x in c.log("ssh.log")] and len(c.log("sbatch.log")) == 1
    assert agent(env, head)[0]["state"] == "success"


def test_replay_spends_no_reviewer_account_and_submits_no_slurm_job(env):
    """A replay's claude backend is the host's own one-run path, whatever executor and accounts the config has."""
    c = Cluster(env)
    env.config(c.cfg())
    m = env.mod
    cfg = m.load_config(str(env.cfg_path))
    assert m.make_backend(cfg, cfg["tiers"]["tier2"], fan_out=False).cfg is None
    assert m.make_backend(cfg, cfg["tiers"]["tier2"]).cfg is cfg
    assert "fan_out=False" in Path(ROOT / "deploy/ci-review/always-on-review.py").read_text().split("def replay(")[1] \
        .split("\ndef ")[0]


def test_a_preempted_job_is_no_strike_against_the_pr(env, capsys):
    """partition low may preempt: the job dies without a result and Slurm says PREEMPTED. That is capacity, retried on
    the next poll, never a cooldown strike."""
    import threading
    set_secret(env, "REVIEW_TOKEN_A", TOKEN_A), set_secret(env, "REVIEW_TOKEN_B", TOKEN_B)
    c = Cluster(env)
    write_exe(env.bin / "sacct", "#!/bin/sh\necho PREEMPTED\n")
    head = add_pr(env, 7)
    env.config(c.cfg(), post=True, wait=False)
    claude(env, sleep=30)

    def preempt():
        jobs = env.bin / "jobs"
        for _ in range(400):
            if jobs.is_dir() and list(jobs.iterdir()):
                break
            time.sleep(0.05)
        time.sleep(1.0)
        for j in jobs.iterdir():
            with contextlib.suppress(OSError):
                os.killpg(int(j.read_text()), signal.SIGKILL)

    t = threading.Thread(target=preempt)
    t.start()
    assert env.review("tier2", post=True) == env.mod.FAILED
    t.join()
    assert "the cluster lost the review job (PREEMPTED)" in capsys.readouterr().err
    sp = env.tmp / "state/state.json"
    st = json.loads(sp.read_text()) if sp.exists() else {}
    assert not st.get(f"{REPO}#7#tier2", {}).get("failures") and st[f"{REPO}#7#tier2"]["waiting_sha"] == head
