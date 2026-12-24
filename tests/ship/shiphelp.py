"""Shared helpers for the `ship` command tests: the recording `gh` stand-in (owner-approved), the CLI runner and
the real-bare-origin helpers."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip()


def commit(repo: Path, name: str, text: str = "x\n") -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


STAND_IN = r"""#!__PY__
import json, os, sys
state_path, log_path = os.environ["STAND_IN_STATE"], os.environ["STAND_IN_LOG"]
argv = sys.argv[1:]
data = sys.stdin.read() if "--input" in argv else ""
open(log_path, "a").write(json.dumps({"argv": argv, "stdin": data}) + "\n")
st = json.load(open(state_path))
def save(): json.dump(st, open(state_path, "w"))
def out(o): sys.stdout.write(json.dumps(o))
method = "GET"; rest = []; i = 1
while i < len(argv):
    if argv[i] == "-X": method = argv[i + 1]; i += 2
    elif argv[i] == "--input": i += 2
    else: rest.append(argv[i]); i += 1
if argv[0] != "api" or os.environ.get("STAND_IN_FAIL") == argv[-1]:
    sys.stderr.write("stand-in gh: refused " + " ".join(argv)); sys.exit(1)
path, _, query = rest[0].partition("?")
parts = path.split("/")
body = json.loads(data) if data else {}
page = int(query.split("page=")[-1]) if "page=" in query else 1
if path == "user":
    out({"login": st["login"]})
elif path == "graphql":
    # the REAL way to arm auto-merge: the enablePullRequestAutoMerge mutation, by node id
    if "enablePullRequestAutoMerge" not in body.get("query", ""):
        sys.stderr.write("stand-in gh: unhandled graphql " + body.get("query", "")); sys.exit(2)
    if os.environ.get("STAND_IN_FAIL_AUTO_MERGE") == "1":
        sys.stderr.write("stand-in gh: auto-merge refused (test)\n"); sys.exit(1)
    for p in st["prs"]:
        if p["node_id"] == body["variables"]["id"]:
            if os.environ.get("STAND_IN_AUTO_MERGE_NOOP") != "1":
                p["auto_merge"] = {"merge_method": "squash"}
            save(); out({"data": {"enablePullRequestAutoMerge": {"pullRequest": {"number": p["number"]}}}})
elif method == "GET" and parts[3] == "commits" and parts[-1] == "status":
    # the REAL combined endpoint: the latest entry per context, and no `creator` on the items
    latest = {}
    for s in st["statuses"].get(parts[4], []):
        latest.setdefault(s.get("context"), {k: v for k, v in s.items() if k != "creator"})
    out({"state": "pending", "statuses": list(latest.values())[(page - 1) * 100 : page * 100]})
elif method == "GET" and parts[3] == "commits" and parts[-1] == "statuses":
    # the REAL list endpoint: every entry, newest first, WITH `creator`, paginated
    out(st["statuses"].get(parts[4], [])[(page - 1) * 100 : page * 100])
elif method == "POST" and parts[3] == "statuses":
    st["statuses"].setdefault(parts[4], []).insert(0, {**body, "creator": {"login": st["login"]}}); save(); out({})
elif method == "GET" and parts[3] == "pulls" and len(parts) == 5:
    out(next(p for p in st["prs"] if p["number"] == int(parts[4])))
elif method == "GET" and parts[3] == "pulls":
    head = query.split("head=")[1].split("&")[0].replace("%3A", ":")
    out([p for p in st["prs"] if p["head"]["label"] == head and p["state"] == "open"])
elif method == "POST" and parts[3] == "pulls":
    pr = {"number": 40 + len(st["prs"]), "node_id": "PR_node_%d" % (40 + len(st["prs"])), "auto_merge": None,
          "state": "open", "title": body["title"], "body": body["body"],
          "base": {"ref": body["base"]}, "head": {"label": REPO_OWNER + ":" + body["head"]}}
    st["prs"].append(pr); save()
    if os.environ.get("STAND_IN_EMPTY_POST") != "1": out(pr)
elif method == "PATCH" and parts[3] == "pulls":
    for p in st["prs"]:
        if p["number"] == int(parts[4]):
            if "title" in body: p["title"] = body["title"]
            if "body" in body: p["body"] = body["body"]
            if "base" in body: p["base"] = {"ref": body["base"]}
            # like the REAL endpoint, an `enabled` field is accepted and ignored: REST cannot arm auto-merge
            save(); out(p)
elif method == "GET" and parts[3] == "issues":
    cs = [c for c in st["comments"] if c["issue"] == int(parts[4])]
    out(cs[(page - 1) * 100 : page * 100])
elif method == "POST" and parts[3] == "issues":
    c = {"id": 1000 + len(st["comments"]), "issue": int(parts[4]), "body": body["body"], "user": {"login": st["login"]}}
    st["comments"].append(c); save(); out(c)
elif method == "PATCH" and parts[3] == "issues":
    for c in st["comments"]:
        if c["id"] == int(parts[5]): c["body"] = body["body"]; save(); out(c)
else:
    sys.stderr.write("stand-in gh: unhandled " + " ".join(argv)); sys.exit(2)
""".replace("REPO_OWNER", "'acme'")


class Gh:
    def __init__(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        self.script = tmp_path / "gh-stand-in"
        self.script.write_text(STAND_IN.replace("__PY__", sys.executable).replace("'acme'", "'o'"))
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)
        self.state = tmp_path / "gh-state.json"
        self.state.write_text(
            json.dumps({"login": "dev", "statuses": {}, "prs": [], "comments": []})
        )
        self.log = tmp_path / "gh-log.jsonl"
        self.env = {"STAND_IN_STATE": str(self.state), "STAND_IN_LOG": str(self.log)}

    def calls(self) -> list[dict]:
        return (
            [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
        )

    def data(self) -> dict:
        return json.loads(self.state.read_text())


def ship(
    repo: Path,
    claude: Path,
    gh: Gh,
    *extra: str,
    codex: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    argv = [
        sys.executable, "-m", "herdr_engineering.cli", "ship",
        "--claude-cmd", str(claude), "--gh-cmd", str(gh.script),
    ]  # fmt: skip
    if codex is not None:
        argv += ["--codex-cmd", str(codex)]
    return subprocess.run(
        argv + list(extra),
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT), **gh.env, **(env or {})},
    )


def origin_tip(repo: Path, branch: str = "feat/x") -> str:
    return git(repo.parent / "origin.git", "rev-parse", f"refs/heads/{branch}")
