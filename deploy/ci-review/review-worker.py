#!/usr/bin/python3
"""review-worker.py -- the whiteale side of the always-on review fan-out (see always-on-review.py, executor: slurm).

Python 3.9, standard library only: it runs with the system python3 of the whiteale head and compute nodes. Installed
by the fiehnlab-slurm-cluster role `review_workers`, pinned by commit and sha256.

  review-worker.py --config FILE gate      the SSH forced command of the coordinator's key; reads SSH_ORIGINAL_COMMAND
  review-worker.py --config FILE run DIR   inside a Slurm job (sbatch starts it): one reviewer run, result to DIR
  review-worker.py --config FILE gc        cron: remove old job directories, mirror refs and cancel stale jobs

Gate commands (SSH_ORIGINAL_COMMAND), each answering one JSON object on stdout:
  ping                              {"ok": true, "jobs": N, "max_jobs": M}
  git-receive-pack '/OWNER__NAME.git'   the coordinator's `git push` of the PR head into this host's mirror; only
                                        refs/herdr-review/<id> may be written (a pre-receive hook enforces it)
  submit                            stdin: the job JSON (see submit()); sbatch's the job on the configured partition
  status ID / result ID / cancel ID / cleanup ID

The coordinator never sends a command line: this script builds the reviewer's argv itself (read-only claude, the same
flags as herdr_engineering/ship/reviewer.py claude_argv; a parity test holds them together), and it reads the account's
secret from the secrets directory by NAME on the compute node, only for an allowlisted NAME, into the reviewer's
environment only. The secret is never in the job script, the sbatch command line, slurm.out or the result.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

ID_RE = re.compile(r"[0-9a-f]{32}")
REPO_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}__[A-Za-z0-9_.-]{1,100}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
SECRET_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
KINDS = {"oauth_token": "CLAUDE_CODE_OAUTH_TOKEN", "api_key": "ANTHROPIC_API_KEY"}
SUBMIT_MAX = 32 * 1024 * 1024
SYSTEM_MAX = 512 * 1024
SCHEMA_MAX = 64 * 1024
OUTPUT_MAX = 8_000_000
TAIL_MAX = 4000
EXIT_BUSY = 3

# Paths must mean the same directory on the submit host and on the compute nodes. On whiteale they do not for `~`: the
# head's /home is its local disk while the nodes' /home is BeeGFS (seen from the head as /mnt/beegfs/home), so the
# Ansible role writes absolute /mnt/beegfs/home/... paths into the config. "~/" below is only a default for a cluster
# whose homes are shared.
DEFAULTS = {
    "jobs_dir": "~/.local/state/herdr-review-worker/jobs",
    "mirrors_dir": "~/.local/state/herdr-review-worker/mirrors",
    "scratch_dir": "/scratch",
    "secrets_dir": "~/.config/herdr-engineering/secrets",
    "allowed_secrets": [],
    "claude": "",
    "python": "/usr/bin/python3",
    "git": "/usr/bin/git",
    "sbatch": "/usr/bin/sbatch",
    "squeue": "/usr/bin/squeue",
    "sacct": "/usr/bin/sacct",
    "scancel": "/usr/bin/scancel",
    "partition": "low",
    "nice": 0,
    "job_name": "herdr-review",
    "extra_sbatch": [],
    "max_cpus": 4,
    "max_mem_mib": 8192,
    "max_time_s": 7200,
    "max_turns": 200,
    "max_jobs": 8,
    "forbidden_hosts": [],
    "keep_hours": 24,
}

# The read-only Claude Code invocation: herdr_engineering/ship/reviewer.py claude_argv, flag for flag.
DISALLOWED = ("WebFetch", "WebSearch", "Edit", "Write", "NotebookEdit", "Task")


def claude_argv(command: str, model: str, schema: str, system: str, max_turns: int) -> list:
    return [command, "-p", "--model", model, "--output-format", "json", "--json-schema", schema,
            "--tools", "Read,Grep,Glob", "--disallowedTools", *DISALLOWED, "--permission-mode", "dontAsk",
            "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
            "--max-turns", str(max_turns), "--append-system-prompt", system]


class Refused(Exception):
    pass


class Busy(Exception):
    pass


def home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)          # never $HOME: sbatch --export=NONE and sshd differ


def expand(p: str) -> Path:
    return home() / p[2:] if p.startswith("~/") else Path(p)


def load_config(path: str) -> dict:
    try:
        over = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Refused("config: cannot read %s: %s" % (path, type(e).__name__))
    if not isinstance(over, dict):
        raise Refused("config: must be a JSON object")
    unknown = set(over) - set(DEFAULTS)
    if unknown:
        raise Refused("config: unknown keys %s" % ", ".join(sorted(unknown)))
    cfg = dict(DEFAULTS, **over)
    if not all(isinstance(s, str) and SECRET_RE.fullmatch(s) for s in cfg["allowed_secrets"]):
        raise Refused("config: allowed_secrets must be secret NAMEs")
    return cfg


def out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def private_dir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(p, 0o700)
    return p


def write_private(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(str(tmp), str(p))


def job_dir(cfg: dict, jid: str) -> Path:
    if not ID_RE.fullmatch(jid or ""):
        raise Refused("bad job id")
    return expand(cfg["jobs_dir"]) / jid


def git(cfg: dict, args: list, env: dict = None, cwd: str = None) -> str:
    p = subprocess.run([cfg["git"], *args], capture_output=True, timeout=600, env=env or base_env(), cwd=cwd)
    if p.returncode != 0:
        raise Refused("git %s failed: %s" % (args[0] if args else "?",
                                             p.stderr.decode("utf-8", "replace")[-300:].strip()))
    return p.stdout.decode("utf-8", "replace").strip()


def base_env() -> dict:
    u = pwd.getpwuid(os.getuid())
    return {"PATH": "/usr/bin:/bin", "HOME": u.pw_dir, "USER": u.pw_name, "LOGNAME": u.pw_name, "LANG": "C.UTF-8"}


# ---------------- mirror (git push target) ----------------

PRE_RECEIVE = """#!/bin/sh
# review-worker: only refs/herdr-review/<32 hex> may be written here
while read old new ref; do
  case "$ref" in
    refs/herdr-review/*) id=${ref#refs/herdr-review/}
      echo "$id" | grep -Eq '^[0-9a-f]{32}$' || { echo "refused: $ref" >&2; exit 1; } ;;
    *) echo "refused: $ref" >&2; exit 1 ;;
  esac
done
"""


def mirror_path(cfg: dict, repo_key: str) -> Path:
    if not REPO_KEY_RE.fullmatch(repo_key) or ".." in repo_key:
        raise Refused("bad repository")
    return expand(cfg["mirrors_dir"]) / (repo_key + ".git")


def ensure_mirror(cfg: dict, repo_key: str) -> Path:
    path = mirror_path(cfg, repo_key)
    root = private_dir(path.parent)
    with open(str(root / (path.name + ".lock")), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if not (path / "HEAD").is_file():
            shutil.rmtree(str(path), ignore_errors=True)
            git(cfg, ["init", "--bare", "--quiet", str(path)])
            git(cfg, ["--git-dir", str(path), "config", "receive.denyNonFastForwards", "false"])
            git(cfg, ["--git-dir", str(path), "config", "gc.auto", "0"])
        hook = path / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(PRE_RECEIVE)
        os.chmod(str(hook), 0o700)
    return path


def receive_pack(cfg: dict, arg: str) -> None:
    name = arg.strip("'\"").lstrip("/")
    if not name.endswith(".git"):
        raise Refused("bad repository")
    path = ensure_mirror(cfg, name[:-4])
    os.execve(cfg["git"], [cfg["git"], "receive-pack", str(path)], base_env())


# ---------------- submit / status / result / cancel / cleanup ----------------

def live_jobs(cfg: dict) -> list:
    p = subprocess.run([cfg["squeue"], "-h", "--me", "-n", cfg["job_name"], "-o", "%i"], capture_output=True,
                       timeout=60, env=base_env())
    if p.returncode != 0:
        raise Refused("squeue failed")
    return p.stdout.decode().split()


def _int(d: dict, key: str, lo: int, hi: int) -> int:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Refused("%s must be an integer in %d..%d" % (key, lo, hi))
    return v


def _str(d: dict, key: str, limit: int) -> str:
    v = d.get(key)
    if not isinstance(v, str) or not v or len(v.encode()) > limit:
        raise Refused("%s must be a non-empty string of at most %d bytes" % (key, limit))
    return v


def validate_job(cfg: dict, job: dict) -> dict:
    if not isinstance(job, dict):
        raise Refused("job: not an object")
    allowed = {"id", "repo_key", "sha", "model", "max_turns", "schema", "system", "prompt", "time_cap_s", "cpus",
               "mem_mib", "account"}
    if set(job) - allowed:
        raise Refused("job: unknown keys %s" % ", ".join(sorted(set(job) - allowed)))
    if not ID_RE.fullmatch(str(job.get("id", ""))):
        raise Refused("job: bad id")
    mirror_path(cfg, str(job.get("repo_key", "")))
    if not SHA_RE.fullmatch(str(job.get("sha", ""))):
        raise Refused("job: bad sha")
    if not MODEL_RE.fullmatch(str(job.get("model", ""))):
        raise Refused("job: bad model")
    _int(job, "max_turns", 1, cfg["max_turns"])
    _int(job, "time_cap_s", 10, cfg["max_time_s"])
    _int(job, "cpus", 1, cfg["max_cpus"])
    _int(job, "mem_mib", 256, cfg["max_mem_mib"])
    try:
        if not isinstance(json.loads(_str(job, "schema", SCHEMA_MAX)), dict):
            raise ValueError
    except ValueError:
        raise Refused("job: schema must be a JSON object")
    _str(job, "system", SYSTEM_MAX)
    _str(job, "prompt", SUBMIT_MAX)
    acc = job.get("account")
    if not isinstance(acc, dict) or set(acc) != {"kind", "secret"} or acc["kind"] not in KINDS:
        raise Refused("job: account must be {kind: oauth_token|api_key, secret: NAME}")
    if acc["secret"] not in cfg["allowed_secrets"]:
        raise Refused("job: secret %s is not allowed on this cluster" % acc["secret"]
                      if SECRET_RE.fullmatch(str(acc["secret"])) else "job: bad secret name")
    return job


def submit(cfg: dict, raw: bytes) -> dict:
    if len(raw) > SUBMIT_MAX + SYSTEM_MAX + SCHEMA_MAX + 4096:
        raise Refused("job: too large")
    try:
        job = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("job: not JSON")
    job = validate_job(cfg, job)
    if not cfg["claude"] or not os.access(cfg["claude"], os.X_OK):
        raise Refused("the reviewer binary is not installed on this cluster")
    mirror = mirror_path(cfg, job["repo_key"])
    ref = "refs/herdr-review/" + job["id"]
    try:
        pushed = git(cfg, ["--git-dir", str(mirror), "rev-parse", "--verify", "--quiet", ref + "^{commit}"])
    except Refused:
        pushed = ""
    if pushed != job["sha"]:
        raise Refused("job: the mirror holds no %s at the pinned sha (push it first)" % ref)
    if len(live_jobs(cfg)) >= cfg["max_jobs"]:
        raise Busy("all %d review workers are busy" % cfg["max_jobs"])
    d = job_dir(cfg, job["id"])
    if d.exists():
        raise Refused("job: id already used")
    private_dir(d.parent)
    d.mkdir(mode=0o700)
    write_private(d / "job.json", json.dumps(job))
    minutes = (job["time_cap_s"] + 600 + 59) // 60
    argv = [cfg["sbatch"], "--parsable", "--partition", cfg["partition"], "--job-name", cfg["job_name"],
            "--cpus-per-task", str(job["cpus"]), "--mem", "%dM" % job["mem_mib"], "--time", str(minutes),
            "--output", str(d / "slurm.out"), "--export", "NONE", "--chdir", str(d),
            *(["--nice=%d" % cfg["nice"]] if cfg["nice"] else []), *cfg["extra_sbatch"],
            "--wrap", shlex.join([cfg["python"], str(Path(__file__).resolve()), "--config", CONFIG_PATH,
                                  "run", str(d)])]
    p = subprocess.run(argv, capture_output=True, timeout=120, env=base_env())
    if p.returncode != 0:
        shutil.rmtree(str(d), ignore_errors=True)
        raise Refused("sbatch failed: %s" % p.stderr.decode("utf-8", "replace")[-300:].strip())
    slurm_id = p.stdout.decode().strip().split(";")[0]
    if not slurm_id.isdigit():
        raise Refused("sbatch answered no job id")
    write_private(d / "slurm_job_id", slurm_id)
    return {"id": job["id"], "slurm_job": int(slurm_id)}


def slurm_state(cfg: dict, slurm_id: str) -> str:
    p = subprocess.run([cfg["squeue"], "-h", "-j", slurm_id, "-o", "%T"], capture_output=True, timeout=60,
                       env=base_env())
    st = p.stdout.decode().strip() if p.returncode == 0 else ""
    if st:
        return st
    p = subprocess.run([cfg["sacct"], "-n", "-X", "-P", "-j", slurm_id, "-o", "State"], capture_output=True,
                       timeout=60, env=base_env())
    st = (p.stdout.decode().strip().splitlines() or [""])[0].split()[0] if p.returncode == 0 and p.stdout.strip() \
        else ""
    return st or "UNKNOWN"


def status(cfg: dict, jid: str) -> dict:
    d = job_dir(cfg, jid)
    if (d / "result.json").is_file():
        return {"state": "done"}
    if not (d / "slurm_job_id").is_file():
        return {"state": "gone"}
    st = slurm_state(cfg, (d / "slurm_job_id").read_text().strip())
    if (d / "result.json").is_file():                       # finished between the two reads
        return {"state": "done"}
    if st in ("PENDING", "CONFIGURING", "REQUEUED", "RESIZING", "SUSPENDED"):
        return {"state": "pending", "slurm": st}
    if st in ("RUNNING", "COMPLETING"):
        return {"state": "running", "slurm": st}
    if st in ("COMPLETED", "UNKNOWN"):                      # the result file lands a moment after the step ends;
        return {"state": "finishing", "slurm": st}          # the coordinator gives that a short grace, then fails
    if st in ("PREEMPTED", "NODE_FAIL", "BOOT_FAIL", "CANCELLED", "DEADLINE", "REVOKED"):
        return {"state": "lost", "slurm": st}               # the cluster took the job away: capacity, not the PR
    return {"state": "failed", "slurm": st}


def result(cfg: dict, jid: str) -> dict:
    p = job_dir(cfg, jid) / "result.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        raise Refused("no result for this job")


def cancel(cfg: dict, jid: str) -> dict:
    d = job_dir(cfg, jid)
    f = d / "slurm_job_id"
    if f.is_file():
        subprocess.run([cfg["scancel"], f.read_text().strip()], capture_output=True, timeout=60, env=base_env())
    return {"ok": True}


def cleanup(cfg: dict, jid: str) -> dict:
    d = job_dir(cfg, jid)
    try:
        job = json.loads((d / "job.json").read_text())
        mirror = mirror_path(cfg, job["repo_key"])
        subprocess.run([cfg["git"], "--git-dir", str(mirror), "update-ref", "-d", "refs/herdr-review/" + jid],
                       capture_output=True, timeout=60, env=base_env())
    except (OSError, ValueError, KeyError, Refused):
        pass
    shutil.rmtree(str(d), ignore_errors=True)
    return {"ok": True}


# ---------------- run (inside the Slurm job) ----------------

def read_secret(cfg: dict, name: str) -> str:
    if name not in cfg["allowed_secrets"]:
        raise Refused("secret %s is not allowed" % name)
    p = expand(cfg["secrets_dir"]) / name
    try:
        st = os.stat(str(p))
    except OSError:
        raise Refused("secret %s is not set on this cluster" % name)
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise Refused("secret %s must be a 0600 file of this user" % name)
    v = p.read_text().rstrip("\n")
    if not v:
        raise Refused("secret %s is empty" % name)
    return v


def materialise(cfg: dict, mirror: Path, sha: str, scratch: Path) -> Path:
    """Exactly the files of the pinned commit, no .git, symlinks written as plain files holding their target
    (core.symlinks=false), submodules left out: the reviewer cannot follow a link out of its tree."""
    tree = private_dir(scratch / "tree")
    env = dict(base_env(), GIT_INDEX_FILE=str(scratch / "index"))
    git(cfg, ["--git-dir", str(mirror), "--work-tree", str(tree), "-c", "core.symlinks=false", "read-tree", sha],
        env=env)
    git(cfg, ["--git-dir", str(mirror), "--work-tree", str(tree), "-c", "core.symlinks=false", "checkout-index",
              "-a", "-f"], env=env, cwd=str(tree))
    return tree


def run(cfg: dict, d: Path) -> int:
    started = time.monotonic()
    host = socket.gethostname().split(".")[0]
    res = {"rc": None, "stdout": "", "stderr": "", "node": host, "duration_s": 0.0}
    secret = ""
    try:
        if not os.environ.get("SLURM_JOB_ID"):
            raise Refused("run only inside a Slurm job")
        if host in cfg["forbidden_hosts"]:
            raise Refused("refusing to run a review on %s" % host)
        job = validate_job(cfg, json.loads((d / "job.json").read_text()))
        scratch_root = Path(cfg["scratch_dir"])
        base = scratch_root if scratch_root.is_dir() and os.access(str(scratch_root), os.W_OK) else d
        scratch = private_dir(base / ("herdr-review-%s-%s" % (pwd.getpwuid(os.getuid()).pw_name, job["id"])))
        try:
            tree = materialise(cfg, mirror_path(cfg, job["repo_key"]), job["sha"], scratch)
            secret = read_secret(cfg, job["account"]["secret"])
            u = pwd.getpwuid(os.getuid())
            env = {"PATH": "/usr/bin:/bin", "HOME": str(private_dir(scratch / "home")), "USER": u.pw_name,
                   "LOGNAME": u.pw_name, "LANG": "C.UTF-8", "TMPDIR": str(private_dir(scratch / "tmp")),
                   "CLAUDE_CONFIG_DIR": str(private_dir(scratch / "claude")), "DISABLE_AUTOUPDATER": "1",
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", KINDS[job["account"]["kind"]]: secret}
            argv = claude_argv(cfg["claude"], job["model"], job["schema"], job["system"], job["max_turns"])
            p = subprocess.Popen(argv, cwd=str(tree), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, start_new_session=True)
            try:
                so, se = p.communicate(job["prompt"].encode(), timeout=job["time_cap_s"])
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                so, se = p.communicate()
                res["timed_out"] = True
            res["rc"] = p.returncode
            if len(so) > OUTPUT_MAX:
                res["too_large"], so = True, b""
            res["stdout"] = so.decode("utf-8", "replace")
            res["stderr"] = se.decode("utf-8", "replace")[-TAIL_MAX:]
        finally:
            shutil.rmtree(str(scratch), ignore_errors=True)
    except Exception as e:                                  # the coordinator reads why from the result
        res["job_error"] = "%s: %s" % (type(e).__name__, e)
    if secret:
        for k in ("stdout", "stderr", "job_error"):
            if isinstance(res.get(k), str):
                res[k] = res[k].replace(secret, "[REDACTED]")
    res["duration_s"] = round(time.monotonic() - started, 1)
    write_private(d / "result.json", json.dumps(res))
    return 0


# ---------------- gc ----------------

def gc(cfg: dict) -> int:
    root = expand(cfg["jobs_dir"])
    cutoff = time.time() - cfg["keep_hours"] * 3600
    for d in sorted(root.glob("*")) if root.is_dir() else []:
        if ID_RE.fullmatch(d.name) and d.stat().st_mtime < cutoff:
            cancel(cfg, d.name)
            cleanup(cfg, d.name)
    mroot = expand(cfg["mirrors_dir"])
    for m in sorted(mroot.glob("*.git")) if mroot.is_dir() else []:
        with open(str(mroot / (m.name + ".lock")), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            refs = subprocess.run([cfg["git"], "--git-dir", str(m), "for-each-ref", "--format=%(refname)",
                                   "refs/herdr-review/"], capture_output=True, timeout=600, env=base_env())
            for ref in refs.stdout.decode().split():    # a push whose job never started (or was cleaned up)
                jid = ref.rsplit("/", 1)[-1]
                if ID_RE.fullmatch(jid) and not (root / jid).exists():
                    subprocess.run([cfg["git"], "--git-dir", str(m), "update-ref", "-d", ref], capture_output=True,
                                   timeout=60, env=base_env())
            subprocess.run([cfg["git"], "--git-dir", str(m), "gc", "--quiet", "--prune=now"], capture_output=True,
                           timeout=3600, env=base_env())
    return 0


# ---------------- main ----------------

CONFIG_PATH = ""


def gate(cfg: dict) -> int:
    words = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if not words:
        raise Refused("no command")
    cmd, args = words[0], words[1:]
    if cmd == "git-receive-pack" and len(args) == 1:
        receive_pack(cfg, args[0])                          # does not return
    if cmd == "ping" and not args:
        out({"ok": True, "jobs": len(live_jobs(cfg)), "max_jobs": cfg["max_jobs"]})
    elif cmd == "submit" and not args:
        out(submit(cfg, sys.stdin.buffer.read(SUBMIT_MAX + SYSTEM_MAX + SCHEMA_MAX + 8192)))
    elif cmd in ("status", "result", "cancel", "cleanup") and len(args) == 1:
        out({"status": status, "result": result, "cancel": cancel, "cleanup": cleanup}[cmd](cfg, args[0]))
    else:
        raise Refused("unknown command")
    return 0


def main(argv: list = None) -> int:
    global CONFIG_PATH
    ap = argparse.ArgumentParser(prog="review-worker.py")
    ap.add_argument("--config", required=True)
    ap.add_argument("cmd", choices=["gate", "run", "gc"])
    ap.add_argument("dir", nargs="?")
    a = ap.parse_args(argv)
    CONFIG_PATH = str(Path(a.config).resolve())
    try:
        cfg = load_config(a.config)
        if a.cmd == "gate":
            return gate(cfg)
        if a.cmd == "run":
            if not a.dir:
                raise Refused("run needs the job directory")
            d = Path(a.dir).resolve()
            if d.parent != expand(cfg["jobs_dir"]).resolve() or not ID_RE.fullmatch(d.name):
                raise Refused("run: not a job directory of this worker")
            return run(cfg, d)
        return gc(cfg)
    except Busy as e:
        out({"error": "busy", "why": str(e)})
        return EXIT_BUSY
    except Refused as e:
        out({"error": "refused", "why": str(e)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
