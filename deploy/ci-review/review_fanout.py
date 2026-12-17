"""review_fanout.py -- reviewer accounts, where a review runs (this host or whiteale Slurm), the out-of-usage outage,
and the poll summary, for always-on-review.py (which loads this file by path, after ai-review.py).

Accounts (`accounts:` in the YAML; empty = the host's own `claude` login, exactly as before):
  {name, kind: login | oauth_token | api_key, secret: NAME, daily_budget_usd, enabled}
  - login: the claude login of the host that runs the review (only with `executor.kind: local`);
  - oauth_token: a `claude setup-token` token, fed as CLAUDE_CODE_OAUTH_TOKEN;
  - api_key: an Anthropic API key, fed as ANTHROPIC_API_KEY, normally with `daily_budget_usd`.
  The secret is read by NAME from ~/.config/herdr-engineering/secrets/NAME (on whichever host runs the reviewer) and
  reaches only that reviewer's environment. An account that reports a usage limit is skipped for
  `usage.retry_minutes`, and the same review goes on with the next one (`usage.strategy`: failover = config order,
  round_robin = least recently used first). Only when every account is out does the review raise UsageLimit.

Executors (`executor:`):
  - local: the reviewer runs here (run_reviewer, as before); `workers` parallel reviews per poll run;
  - slurm: the PR head is pushed into a mirror on the cluster and the reviewer runs as a Slurm job, through the
    forced-command gate of review-worker.py; `workers` jobs at once. A job is recorded (claimed) in
    state_dir/fanout.json before it is submitted, so a coordinator that dies mid-wait adopts the job on its next run
    instead of starting a second one; a claim past its deadline is cancelled.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ai = sys.modules["ai_review"]
R = ai.load_ship_module("reviewer")
Refused, ReviewFailed, UsageLimit = ai.Refused, R.ReviewFailed, R.UsageLimit

KINDS = ("login", "oauth_token", "api_key")
ENV_FOR = {"oauth_token": "CLAUDE_CODE_OAUTH_TOKEN", "api_key": "ANTHROPIC_API_KEY"}
EXECUTORS = ("local", "slurm")
STRATEGIES = ("failover", "round_robin")
SECRET_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
SECRETS_DIR = "~/.config/herdr-engineering/secrets"
OUTAGE_PREFIX = "Reviewer out of usage since"
WORKERS_MAX = 64

DEFAULTS: dict = {
    "accounts": [],
    "executor": {"kind": "local", "workers": 1,
                 "slurm": {"ssh": ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30"], "host": "",
                           "cpus": 2, "mem_mib": 4096, "queue_timeout_s": 1800, "poll_s": 10.0,
                           "connect_timeout_s": 120, "max_time_s": 7200}},
    "usage": {"retry_minutes": 0, "strategy": "failover"},
    "alerts": {"herdr_toast": False, "command": []},
}


class CapacityWait(ReviewFailed):
    """No worker took the job in time, or the cluster could not be reached: nothing is wrong with the PR, so it is no
    strike against it (no cooldown); the head is retried on a later poll."""


# ---------------- configuration ----------------

@dataclasses.dataclass(frozen=True)
class Account:
    name: str
    kind: str
    secret: str = ""
    daily_budget_usd: float | None = None
    enabled: bool = True


IMPLICIT = Account("login", "login")


def check_config(cfg: dict) -> None:
    e, s, u, a = cfg["executor"], cfg["executor"]["slurm"], cfg["usage"], cfg["alerts"]
    if e["kind"] not in EXECUTORS:
        raise Refused(f"config: executor.kind must be one of {', '.join(EXECUTORS)}")
    if isinstance(e["workers"], bool) or not isinstance(e["workers"], int) or not 1 <= e["workers"] <= WORKERS_MAX:
        raise Refused(f"config: executor.workers must be an integer in 1..{WORKERS_MAX}")
    if u["strategy"] not in STRATEGIES:
        raise Refused(f"config: usage.strategy must be one of {', '.join(STRATEGIES)}")
    if not _num(u["retry_minutes"], 0):
        raise Refused("config: usage.retry_minutes must be a number >= 0")
    if not isinstance(a["herdr_toast"], bool):
        raise Refused("config: alerts.herdr_toast must be true or false")
    if not isinstance(a["command"], list) or not all(isinstance(x, str) and x for x in a["command"]):
        raise Refused("config: alerts.command must be a list of strings (an argv)")
    if not isinstance(cfg["accounts"], list):
        raise Refused("config: accounts must be a list")
    names = []
    for i, raw in enumerate(cfg["accounts"]):
        acc = account(raw, f"accounts[{i}]")
        if acc.kind == "login" and e["kind"] == "slurm":
            raise Refused(f"config: accounts[{i}] kind login is this host's own claude login; it cannot run on "
                          "Slurm (use oauth_token or api_key)")
        names.append(acc.name)
    if len(set(names)) != len(names):
        raise Refused("config: account names must differ")
    if e["kind"] == "slurm":
        if not cfg["accounts"]:
            raise Refused("config: executor.kind slurm needs accounts (oauth_token or api_key): the host's own "
                          "login is never sent to the cluster")
        if not isinstance(s["host"], str) or not re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9.-]+", s["host"]):
            raise Refused("config: executor.slurm.host must be [user@]host")
        if not isinstance(s["ssh"], list) or not s["ssh"] or not all(isinstance(x, str) and x for x in s["ssh"]):
            raise Refused("config: executor.slurm.ssh must be a non-empty argv")
        for k, lo in (("cpus", 1), ("mem_mib", 256), ("queue_timeout_s", 10), ("connect_timeout_s", 5)):
            if isinstance(s[k], bool) or not isinstance(s[k], int) or s[k] < lo:
                raise Refused(f"config: executor.slurm.{k} must be an integer >= {lo}")
        if not _num(s["poll_s"], 0.01):
            raise Refused("config: executor.slurm.poll_s must be a positive number")
        if isinstance(s["max_time_s"], bool) or not isinstance(s["max_time_s"], int) or s["max_time_s"] < 60:
            raise Refused("config: executor.slurm.max_time_s must be an integer >= 60")
        for name, t in cfg["tiers"].items():
            if (isinstance(t, dict) and t.get("enabled") and t.get("backend") == "claude"
                    and _num(t.get("time_cap_s"), 0) and t["time_cap_s"] > s["max_time_s"]):
                raise Refused(f"config: tiers.{name}.time_cap_s ({t['time_cap_s']}) is above "
                              f"executor.slurm.max_time_s ({s['max_time_s']}), the longest job the cluster accepts "
                              "(review_workers_max_time_s); every Slurm review would be refused")


def _num(v, lo: float) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) and v >= lo


def account(raw: object, where: str) -> Account:
    if not isinstance(raw, dict):
        raise Refused(f"config: {where} must be a mapping")
    unknown = set(raw) - {"name", "kind", "secret", "daily_budget_usd", "enabled"}
    if unknown:
        raise Refused(f"config: {where}: unknown key {sorted(unknown)[0]}")
    name, kind = raw.get("name"), raw.get("kind")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise Refused(f"config: {where}.name must match {NAME_RE.pattern}")
    if kind not in KINDS:
        raise Refused(f"config: {where}.kind must be one of {', '.join(KINDS)}")
    secret = raw.get("secret", "")
    if kind == "login" and secret:
        raise Refused(f"config: {where}: kind login takes no secret")
    if kind != "login" and (not isinstance(secret, str) or not SECRET_RE.fullmatch(secret)):
        raise Refused(f"config: {where}.secret must be a secret NAME ([A-Z][A-Z0-9_]*)")
    budget = raw.get("daily_budget_usd")
    if budget is not None and not (_num(budget, 0) and budget > 0):
        raise Refused(f"config: {where}.daily_budget_usd must be a positive number")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise Refused(f"config: {where}.enabled must be true or false")
    return Account(name, kind, secret, budget, enabled)


def accounts(cfg: dict) -> list[Account]:
    return [account(a, f"accounts[{i}]") for i, a in enumerate(cfg["accounts"])] or [IMPLICIT]


# ---------------- state ----------------

def now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """state_dir/fanout.json: account marks, job claims, the outage. Every change is a read-modify-write under a file
    lock, so the threads of one poll and a second process never lose each other's keys."""

    def __init__(self, cfg: dict):
        self.dir = ai.expand(cfg["state_dir"])
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.dir / "fanout.json"

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return d if isinstance(d, dict) else {}

    @contextlib.contextmanager
    def _locked(self):
        with open(self.dir / "fanout.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            d = self._load()
            yield d
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(d))
            tmp.replace(self.path)

    def get(self, key: str) -> dict:
        v = self._load().get(key)
        return v if isinstance(v, dict) else {}

    def put(self, key: str, **kv) -> None:
        with self._locked() as d:
            d[key] = {**(d.get(key) if isinstance(d.get(key), dict) else {}), **kv}

    def put_if_absent(self, key: str, **kv) -> bool:
        with self._locked() as d:
            if isinstance(d.get(key), dict) and d[key]:
                return False
            d[key] = kv
            return True

    def drop(self, key: str) -> dict:
        with self._locked() as d:
            old = d.pop(key, None)
        return old if isinstance(old, dict) else {}


# ---------------- accounts ----------------

class AccountPool:
    def __init__(self, cfg: dict):
        self.cfg, self.store, self.accounts = cfg, Store(cfg), accounts(cfg)
        self.ledger = ai.expand(cfg["state_dir"]) / "accounts.jsonl"

    def spent_today(self, acc: Account) -> float:
        today, total = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d"), 0.0
        try:
            lines = self.ledger.read_text(errors="replace").splitlines()
        except OSError:
            return 0.0
        for raw in lines:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            c = e.get("cost_usd") if isinstance(e, dict) else None
            if (e.get("account") == acc.name and str(e.get("ts", "")).startswith(today) and _num(c, 0)):
                total += c
        return total

    def why_unavailable(self, acc: Account, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not acc.enabled:
            return "disabled"
        mark = self.store.get(f"account:{acc.name}")
        if float(mark.get("limited_until", 0)) > now:
            return f"out of usage until {dt.datetime.fromtimestamp(mark['limited_until'], dt.UTC):%H:%MZ}"
        if acc.daily_budget_usd is not None and (spent := self.spent_today(acc)) >= acc.daily_budget_usd:
            return f"daily budget used (${spent:.2f} of ${acc.daily_budget_usd:.2f})"
        return ""

    def candidates(self, now: float | None = None) -> list[Account]:
        ok = [a for a in self.accounts if not self.why_unavailable(a, now)]
        if self.cfg["usage"]["strategy"] == "round_robin":
            ok.sort(key=lambda a: float(self.store.get(f"account:{a.name}").get("last_used", 0)))   # stable
        return ok

    def with_claimed_first(self, claimed: str | None, now: float | None = None) -> list[Account]:
        """candidates(), with the account of a live job claim first even if it is marked out now: that job already runs
        on it, and adopting it under any other account would book its limit or spend to the wrong one."""
        ok = self.candidates(now)
        first = [a for a in self.accounts if a.name == claimed]
        return first + [a for a in ok if a.name != claimed]

    def mark_limited(self, acc: Account, why: str) -> None:
        now = time.time()
        self.store.put(f"account:{acc.name}", limited_at=now, why=ai.redact(why)[:200],
                       limited_until=now + float(self.cfg["usage"]["retry_minutes"]) * 60)
        ai.say(f"account {acc.name}: out of usage ({ai.redact(why)[:120]}); skipped for "
               f"{self.cfg['usage']['retry_minutes']} min")

    def record(self, acc: Account, cost_usd: object) -> None:
        self.store.put(f"account:{acc.name}", last_used=time.time(), limited_until=0)
        with open(self.ledger, "a") as fh:
            fh.write(json.dumps({"ts": now_iso(), "account": acc.name,
                                 "cost_usd": cost_usd if _num(cost_usd, 0) else None}) + "\n")

    def status(self) -> dict:
        return {a.name: (self.why_unavailable(a) or "available") for a in self.accounts}


def secret_value(name: str) -> str:
    """The secret NAME as herdr_engineering.secrets.read_secret finds it (env NAME, the file env NAME_FILE names, the
    secrets directory). It joins the redaction set; it is never printed."""
    v = os.environ.get(name, "")
    if not v and os.environ.get(f"{name}_FILE"):
        with contextlib.suppress(OSError):
            v = Path(os.environ[f"{name}_FILE"]).read_text().rstrip("\n")
    if not v:
        with contextlib.suppress(OSError):
            v = (ai.expand(SECRETS_DIR) / name).read_text().rstrip("\n")
    if not v:
        raise Refused(f"secret {name} is not set on this host: run `herdr-eng secret set {name}`")
    if len(v) >= 8:
        ai.REDACT.add(v)
    return v


def register_secrets(cfg: dict) -> None:
    """Before parallel reviews start: every local token account's secret joins the redaction set now, so no review
    thread grows the set while another iterates it (ai.redact). A missing secret is reported by the review that needs
    it, not here."""
    if cfg["executor"]["kind"] != "local":
        return
    for a in accounts(cfg):
        if a.kind != "login":
            with contextlib.suppress(Refused):
                secret_value(a.secret)


# ---------------- executors ----------------

@dataclasses.dataclass
class ClaudeCall:
    """One reviewer run: what both executors need. `claim` names the run for crash-safe adoption (Slurm)."""
    bcfg: dict
    model: str
    system: str
    stdin: str
    worktree: Path
    repo: str
    pr: int
    sha: str
    claim: str


def claimed(cfg: dict, repo: str, pr: int, sha: str) -> bool:
    """A live (unexpired) Slurm job claim exists for this head: a coordinator that died left it running, so the next
    pass must go on and adopt it, whatever pending status that coordinator posted."""
    if cfg["executor"]["kind"] != "slurm":
        return False
    prefix, now = f"job:{repo}#{pr}@{sha}/", time.time()
    return any(k.startswith(prefix) and isinstance(v, dict) and float(v.get("deadline", 0)) > now
               for k, v in Store(cfg)._load().items())


def claim_key(repo: str, pr: int, sha: str, model: str, focus: str, verify: bool) -> str:
    h = hashlib.sha256(f"{model}\0{focus}\0{verify}".encode()).hexdigest()[:12]
    return f"{repo}#{pr}@{sha}/{h}"


class LocalExecutor:
    name = "local"

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def claimed_account(self, call: ClaudeCall) -> str | None:
        return None                                     # a local run dies with its coordinator: nothing to adopt

    def run(self, call: ClaudeCall, acc: Account, cap: float) -> tuple[str, float, str]:
        argv = R.claude_argv(call.bcfg["command"], call.bcfg["wrapper"], call.model, call.system,
                             call.bcfg["max_turns"])
        if acc.kind == "login":                         # exactly the pre-accounts invocation
            out, took = R.run_reviewer(argv, call.worktree, call.stdin, cap, ai.redact)
            return out, took, ""
        tmp = ai.expand(self.cfg["state_dir"]) / "tmp"
        tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        conf = Path(tempfile.mkdtemp(prefix="claude-", dir=tmp))
        try:                                            # a private config dir: never the host's stored login
            out, took = R.run_reviewer(argv, call.worktree, call.stdin, cap, ai.redact,
                                       env_extra={ENV_FOR[acc.kind]: secret_value(acc.secret),
                                                  "CLAUDE_CONFIG_DIR": str(conf)})
        finally:
            shutil.rmtree(conf, ignore_errors=True)
        return out, took, ""


class JobGone(Exception):
    """The gate knows no such job (never submitted, or cleaned up)."""


class SlurmExecutor:
    name = "slurm"

    def __init__(self, cfg: dict):
        self.cfg, self.s, self.store = cfg, cfg["executor"]["slurm"], Store(cfg)

    def _ssh(self) -> list[str]:
        return [str(ai.expand(a)) if a.startswith("~/") else a for a in self.s["ssh"]]

    def remote(self, *words: str, stdin: bytes | None = None, timeout: float | None = None) -> dict:
        try:
            p = subprocess.run([*self._ssh(), self.s["host"], *words], input=stdin, capture_output=True,
                               timeout=timeout or self.s["connect_timeout_s"], env=R.child_env())
        except subprocess.TimeoutExpired:
            raise CapacityWait(f"the review gate did not answer `{words[0]}` in time") from None
        except OSError as e:
            raise CapacityWait(f"cannot run ssh: {type(e).__name__}") from None
        try:
            d = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {}
        why = ai.redact(str(d.get("why") or p.stderr.decode("utf-8", "replace")[-300:]).strip())[:300]
        if p.returncode == 255:                         # ssh itself failed: the cluster is unreachable
            raise CapacityWait(f"the review gate is unreachable: {why}")
        if p.returncode == 3 or d.get("error") == "busy":
            raise CapacityWait(f"no free review worker: {why}")
        if p.returncode != 0 or "error" in d:
            raise ReviewFailed(f"review gate `{words[0]}` failed: {why}")
        return d

    def push(self, call: ClaudeCall, jid: str) -> None:
        env = {**R.child_env(), "GIT_SSH_COMMAND": shlex.join(self._ssh()), "GIT_SSH_VARIANT": "ssh"}
        url = f"ssh://{self.s['host']}/{call.repo.replace('/', '__')}.git"
        p = subprocess.run(["git", "push", "--quiet", "--no-verify", url, f"+{call.sha}:refs/herdr-review/{jid}"],
                           cwd=call.worktree, capture_output=True, timeout=1800, env=env)
        if p.returncode != 0:
            raise CapacityWait(f"git push to the review mirror failed: "
                               f"{ai.redact(p.stderr.decode('utf-8', 'replace')[-300:]).strip()}")

    def _forget(self, jid: str) -> None:
        for cmd in ("cancel", "cleanup"):
            with contextlib.suppress(ReviewFailed):
                self.remote(cmd, jid)

    def claimed_account(self, call: ClaudeCall) -> str | None:
        """The account of a live claim for this run (a job an earlier, killed run submitted), so the review adopts the
        job under the account it really runs on: a usage limit or the spend is then booked to that account."""
        c = self.store.get(f"job:{call.claim}")
        live = c.get("sha") == call.sha and float(c.get("deadline", 0)) > time.time() and isinstance(c.get("id"), str)
        return str(c.get("account")) if live and c.get("account") else None

    def run(self, call: ClaudeCall, acc: Account, cap: float) -> tuple[str, float, str]:
        if acc.kind == "login":
            raise Refused("the host's own login is never sent to the cluster")
        key, now = f"job:{call.claim}", time.time()
        c, jid = self.store.get(key), None
        if (c.get("sha") == call.sha and float(c.get("deadline", 0)) > now and isinstance(c.get("id"), str)
                and c.get("account") == acc.name):
            jid = c["id"]
            ai.say(f"{call.repo}#{call.pr} @ {call.sha[:12]}: adopting review job {jid[:8]} a previous run started")
        elif c:
            ai.say(f"{call.repo}#{call.pr}: claim {str(c.get('id'))[:8]} expired or for another head; cancelled")
            if isinstance(c.get("id"), str):
                self._forget(c["id"])
            self.store.drop(key)
        if jid is None:
            jid = secrets.token_hex(16)
            self.store.put(key, id=jid, sha=call.sha, account=acc.name, submitted=now,
                           deadline=now + self.s["queue_timeout_s"] + cap + 900)
            job = {"id": jid, "repo_key": call.repo.replace("/", "__"), "sha": call.sha, "model": call.model,
                   "max_turns": int(call.bcfg["max_turns"]),
                   "schema": json.dumps(R.VERDICT_SCHEMA, separators=(",", ":")), "system": call.system,
                   "prompt": call.stdin, "time_cap_s": max(10, int(cap)), "cpus": self.s["cpus"],
                   "mem_mib": self.s["mem_mib"], "account": {"kind": acc.kind, "secret": acc.secret}}
            try:
                self.push(call, jid)
                got = self.remote("submit", stdin=json.dumps(job).encode(), timeout=max(120, self.s["connect_timeout_s"]))
            except Exception:
                self._forget(jid)
                self.store.drop(key)
                raise
            ai.say(f"{call.repo}#{call.pr} @ {call.sha[:12]}: Slurm review job {got.get('slurm_job')} "
                   f"({jid[:8]}, account {acc.name})")
        try:
            res = self.wait(jid, cap)
        except JobGone:
            self._forget(jid)
            self.store.drop(key)
            if c and c.get("id") == jid:                # an adopted claim whose submit never happened (killed between
                return self.run(call, acc, cap)         # the claim and the submit): submit it now, once
            raise ReviewFailed("the Slurm review job is gone") from None
        except Exception:
            self._forget(jid)
            self.store.drop(key)
            raise
        # BaseException (the coordinator being stopped) keeps the claim: the next run adopts the job
        with contextlib.suppress(ReviewFailed):
            self.remote("cleanup", jid)
        self.store.drop(key)
        return self.interpret(res, cap)

    def wait(self, jid: str, cap: float) -> dict:
        t0, running, finishing = time.monotonic(), None, None
        while True:
            st = self.remote("status", jid)
            state, now = st.get("state"), time.monotonic()
            if state == "done":
                return self.remote("result", jid, timeout=max(300, self.s["connect_timeout_s"]))
            if state == "pending" and now - t0 > self.s["queue_timeout_s"]:
                raise CapacityWait(f"no review worker started the job within {self.s['queue_timeout_s']}s")
            if state == "running":
                running = running or now
                if now - running > cap + 300:
                    raise ReviewFailed(f"the review took longer than the time cap ({cap:.0f}s); cancelled")
            if state == "finishing":
                finishing = finishing or now
                if now - finishing > 120:
                    raise ReviewFailed(f"the Slurm job ended ({st.get('slurm')}) without a result")
            if state == "gone":
                raise JobGone(jid)
            if state == "lost":                         # preempted, node failure, cancelled by an admin
                raise CapacityWait(f"the cluster lost the review job ({ai.redact(str(st.get('slurm', '')))[:40]})")
            if state == "failed":
                raise ReviewFailed(f"the Slurm review job {state} ({ai.redact(str(st.get('slurm', '')))[:40]})")
            time.sleep(float(self.s["poll_s"]))

    @staticmethod
    def interpret(res: dict, cap: float) -> tuple[str, float, str]:
        node = ai.redact(str(res.get("node", "")))[:64]
        if res.get("job_error"):
            raise ReviewFailed(f"review job on {node}: {ai.redact(str(res['job_error']))[:300]}")
        if res.get("timed_out"):
            raise ReviewFailed(f"the review took longer than the time cap ({cap:.0f}s); killed")
        if res.get("too_large"):
            raise ReviewFailed("the reviewer's output is larger than any verdict can be")
        rc, out, err = res.get("rc"), str(res.get("stdout", "")), str(res.get("stderr", ""))
        if not isinstance(rc, int) or isinstance(rc, bool):
            raise ReviewFailed("the review job reported no exit status")
        if rc != 0:
            raise R.with_stdout(R.exit_failure("claude", rc, out.encode(), err.encode(), ai.redact), out.encode())
        took = res.get("duration_s")
        return out, float(took) if _num(took, 0) else 0.0, node


def executor_from(cfg: dict):
    return SlurmExecutor(cfg) if cfg["executor"]["kind"] == "slurm" else LocalExecutor(cfg)


# ---------------- outage and alerts ----------------

def outage(cfg: dict) -> dict:
    o = Store(cfg).get("outage")
    return o if o.get("since") else {}


def outage_description(since: str) -> str:
    return f"{OUTAGE_PREFIX} {since[:16].replace('T', ' ')}Z, retrying"


def outage_start(cfg: dict, why: str) -> dict:
    """Idempotent: the first call of an outage records when it began and raises the alert, later calls change nothing."""
    store = Store(cfg)
    if store.put_if_absent("outage", since=now_iso(), why=ai.redact(why)[:200]):
        o = store.get("outage")
        alert(cfg, "reviewer_out_of_usage", "Opus reviewer out of usage",
              f"Every reviewer account is out of usage since {o['since']}; waiting pull requests show "
              f"'{outage_description(o['since'])}'. Accounts: {json.dumps(AccountPool(cfg).status())}")
    return store.get("outage")


def outage_end(cfg: dict) -> None:
    o = Store(cfg).drop("outage")
    if o.get("since"):
        alert(cfg, "reviewer_recovered", "Opus reviewer back", f"Reviews run again (out of usage since {o['since']}).")


def alert(cfg: dict, kind: str, title: str, body: str) -> None:
    """The alert path: a row in state_dir/alerts.jsonl always (and the log); a herdr toast (`herdr notification show`,
    the supervisor's HerdrSink) with alerts.herdr_toast; alerts.command gets the row as JSON on stdin. A sink that fails
    is logged and never stops the poll."""
    row = {"ts": now_iso(), "kind": kind, "title": title, "body": ai.redact(body)}
    with open(ai.expand(cfg["state_dir"]) / "alerts.jsonl", "a") as fh:
        fh.write(json.dumps(row) + "\n")
    ai.say(f"ALERT {title}: {row['body']}")
    a = cfg["alerts"]
    sinks = []
    if a["herdr_toast"] and shutil.which("herdr"):
        sinks.append((["herdr", "notification", "show", title, "--body", row["body"][:300], "--sound", "request"], None))
    if a["command"]:
        sinks.append((a["command"], json.dumps(row).encode()))
    for argv, data in sinks:
        try:
            p = subprocess.run(argv, input=data, capture_output=True, timeout=60, env=R.child_env())
            if p.returncode != 0:
                ai.say(f"alert sink {Path(argv[0]).name} exited {p.returncode}")
        except (OSError, subprocess.SubprocessError) as e:
            ai.say(f"alert sink {Path(argv[0]).name} failed: {type(e).__name__}")


# ---------------- observability ----------------

def summary(cfg: dict, **kv) -> None:
    """One line per poll run, in the log and in state_dir/poll.jsonl (the source a ci.mcp view can read)."""
    row = {"ts": now_iso(), **kv}
    ai.say("poll summary: " + " ".join(f"{k}={json.dumps(v) if isinstance(v, (dict, list)) else v}"
                                       for k, v in row.items() if k != "ts"))
    with open(ai.expand(cfg["state_dir"]) / "poll.jsonl", "a") as fh:
        fh.write(ai.redact(json.dumps(row)) + "\n")
