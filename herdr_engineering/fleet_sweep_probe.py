"""Per-host probe for ``herdr-eng sweep``: read-only git/gh facts for a list of directories.

This file is shipped as stdin to ``python3 -`` on each host (locally or over ssh), so it is standalone: stdlib
only, no imports from this package, and valid on the Python 3.9 that macOS ships. Do not use bash here: the first
hand-written probe used bash 4 associative arrays and died on macOS bash 3.2. The runner appends two lines,
``PARAMS_JSON = '<json>'`` and ``main(PARAMS_JSON)`` (after this file, so ``from __future__`` stays first); the probe
prints one JSON document on stdout.

It never pulls, merges, checks out or resets. The only write it makes is ``git fetch --all --prune`` (remote
refs), which is skipped with ``fetch: false``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PROBE_VERSION = 3
DEFAULT_EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin"]   # non-interactive ssh has a bare PATH on macOS
FAILURE = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
MAX_FILES = 400
PENDING = {"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}


# ---- pure helpers (unit-tested in the main package) ---------------------------------------------------------
def summarize_checks(rollup):
    """``success`` / ``failure`` / ``pending`` / ``none`` from gh's statusCheckRollup (CheckRun and StatusContext entries)."""
    failed = pending = seen = False
    for entry in rollup or []:
        seen = True
        status = str(entry.get("status") or "").upper()
        verdict = str(entry.get("conclusion") or entry.get("state") or "").upper()
        if verdict in FAILURE:
            failed = True
        elif status and status != "COMPLETED":
            pending = True
        elif verdict in PENDING:
            pending = True
    if failed:
        return "failure"
    if pending:
        return "pending"
    return "success" if seen else "none"


def parse_pr_list(text):
    """The branch's PR from ``gh pr list --json ...``: an open one first, else the highest number; None when there is none."""
    items = json.loads(text or "[]")
    if not items:
        return None
    open_ones = [p for p in items if str(p.get("state")).upper() == "OPEN"]
    pick = max(open_ones or items, key=lambda p: p.get("number") or 0)
    return {"number": pick.get("number"), "state": str(pick.get("state") or "").upper(),
            "is_draft": bool(pick.get("isDraft")), "merge_state": str(pick.get("mergeStateStatus") or "").upper(),
            "checks": summarize_checks(pick.get("statusCheckRollup")), "base": pick.get("baseRefName") or None,
            "head_sha": pick.get("headRefOid") or None}


def strip_url_credentials(url):
    """A remote URL without any ``user:token@`` part, so a credential in a remote never leaves the host."""
    return re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1", url or "", flags=re.IGNORECASE)


def classify_gh_error(stderr):
    low = (stderr or "").lower()
    if "gh auth login" in low or "bad credentials" in low or "401" in low or "authentication" in low or "gh_token" in low:
        return "unauthenticated"
    return "error"


# ---- subprocess plumbing -----------------------------------------------------------------------------------
def _run(cmd, cwd, timeout, env):
    try:
        done = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return None, "", "timeout"
    except OSError as exc:
        return None, "", str(exc)
    return done.returncode, done.stdout.decode("utf-8", "replace").strip(), done.stderr.decode("utf-8", "replace").strip()


def _git(top, env, *args, timeout=30):
    rc, out, err = _run(["git", "--no-optional-locks", *args], top, timeout, env)
    return out if rc == 0 else None


def _counts(top, env, left, right):
    out = _git(top, env, "rev-list", "--left-right", "--count", left + "..." + right)
    parts = (out or "").split()
    return (int(parts[0]), int(parts[1])) if len(parts) == 2 else (None, None)


def _default_branch(top, env):
    ref = _git(top, env, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref and ref.startswith("origin/"):
        return ref[len("origin/"):]
    for name in ("main", "master"):
        if _git(top, env, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/" + name):
            return name
    return None


def _pr(top, env, branch, gh_timeout):
    if shutil.which("gh", path=env.get("PATH")) is None:
        return "missing", None
    rc, out, err = _run(["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "10", "--json",
                         "number,state,isDraft,mergeStateStatus,statusCheckRollup,baseRefName,headRefOid"], top, gh_timeout, env)
    if rc is None:
        return ("timeout" if err == "timeout" else "error"), None
    if rc != 0:
        return classify_gh_error(err), None
    try:
        return "ok", parse_pr_list(out)
    except (ValueError, AttributeError):
        return "error", None


def inspect_repo(top, params, env):
    fetch = {"ran": False, "ok": None, "error": ""}
    if params.get("fetch", True):
        rc, out, err = _run(["git", "fetch", "--all", "--prune", "--quiet"], top, params.get("fetch_timeout", 60), env)
        fetch = {"ran": True, "ok": rc == 0, "error": (err or out)[:200] if rc != 0 else ""}
    branch = _git(top, env, "symbolic-ref", "--short", "-q", "HEAD") or None
    upstream = _git(top, env, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") or None
    ahead_u, behind_u = _counts(top, env, "HEAD", "@{u}") if upstream else (None, None)
    default = _default_branch(top, env)
    ahead_d, behind_d = _counts(top, env, "HEAD", "refs/remotes/origin/" + default) if default else (None, None)
    head_in_default = None
    if default and branch and branch != default:
        # exit status only: 0 means every commit of HEAD is already on the default branch (merged, or a fresh empty branch)
        rc, _, _ = _run(["git", "--no-optional-locks", "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/" + default],
                        top, 30, env)
        head_in_default = None if rc is None or rc > 1 else rc == 0
    # a configured upstream whose remote branch is gone: the usual trace of a merged-and-deleted branch
    configured = branch and _git(top, env, "config", "--get", "branch." + branch + ".merge")
    upstream_gone = bool(configured) and not upstream
    common = _git(top, env, "rev-parse", "--path-format=absolute", "--git-common-dir")
    status = _git(top, env, "status", "--porcelain")
    last = (_git(top, env, "log", "-1", "--format=%h%x00%ct%x00%s") or "").split("\x00")
    last_commit = None
    if len(last) == 3 and last[1].isdigit():
        last_commit = {"sha": last[0], "age_s": max(0, int(time.time()) - int(last[1])), "subject": last[2][:120]}
    gh_state, pr = "skipped", None
    if params.get("gh", True) and branch and branch != default:
        gh_state, pr = _pr(top, env, branch, params.get("gh_timeout", 20))
        if pr and pr.get("base") and pr["base"] != default:
            # a stacked PR whose base branch has left the remote: the earlier PR of the stack was merged and its branch deleted
            pr["base_gone"] = not _git(top, env, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/" + pr["base"])
    on_feature = bool(default and branch and branch != default)
    files = _git(top, env, "diff", "--name-only", "refs/remotes/origin/" + default + "...HEAD") if on_feature else None
    added = _git(top, env, "diff", "--name-only", "--diff-filter=A", "refs/remotes/origin/" + default + "...HEAD") if on_feature else None
    stamps = [int(x) for x in (_git(top, env, "log", "HEAD", "--not", "--remotes", "--format=%ct") or "").split() if x.isdigit()]
    patch_merged = None
    if on_feature and (ahead_d or 0) > 0:
        cherry = _git(top, env, "cherry", "refs/remotes/origin/" + default, "HEAD")
        patch_merged = None if cherry is None else not any(ln.startswith("+") for ln in cherry.splitlines())
    return {"toplevel": top, "branch": branch, "upstream": upstream, "ahead_upstream": ahead_u, "behind_upstream": behind_u,
            "common_dir": os.path.realpath(common) if common else None, "head_in_default": head_in_default, "upstream_gone": upstream_gone,
            "default_branch": default, "ahead_default": ahead_d, "behind_default": behind_d,
            "dirty": len([ln for ln in (status or "").splitlines() if ln.strip()]), "last_commit": last_commit,
            "fetch": fetch, "gh_state": gh_state, "pr": pr, "head_sha": _git(top, env, "rev-parse", "HEAD"),
            "origin_url": strip_url_credentials(_git(top, env, "config", "--get", "remote.origin.url")),
            "files_changed": (files or "").splitlines()[:MAX_FILES], "added_files": (added or "").splitlines()[:MAX_FILES],
            "unpushed_count": len(stamps), "unpushed_oldest_age_s": max(0, int(time.time()) - min(stamps)) if stamps else None,
            "patch_merged": patch_merged}


def classify_dir(raw, env):
    path = os.path.expanduser(raw)
    home = os.path.expanduser("~")
    if not os.path.isdir(path):
        return {"dir": raw, "kind": "missing", "toplevel": None}
    if os.path.realpath(path) == os.path.realpath(home):
        return {"dir": raw, "kind": "home", "toplevel": None}
    top = _git(path, env, "rev-parse", "--show-toplevel")
    if not top:
        return {"dir": raw, "kind": "not_git", "toplevel": None}
    return {"dir": raw, "kind": "repo", "toplevel": os.path.realpath(top)}


def probe(params):
    env = dict(os.environ)
    base = params.get("path") if params.get("path") is not None else env.get("PATH", "")
    extra = [os.path.expanduser(p) for p in params.get("extra_path", DEFAULT_EXTRA_PATH)]
    env["PATH"] = os.pathsep.join([p for p in [base] + extra if p])
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=20")
    dirs = [classify_dir(d, env) for d in params.get("dirs", [])]
    tops = sorted({d["toplevel"] for d in dirs if d["toplevel"]})
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(tops)))) as pool:
        repos = dict(zip(tops, pool.map(lambda t: inspect_repo(t, params, env), tops)))
    return {"probe_version": PROBE_VERSION, "python": sys.version.split()[0], "dirs": dirs, "repos": repos}


def main(params_json):
    print(json.dumps(probe(json.loads(params_json))))
