"""scripts/gh-app-shim: owner detection, read/write classification, and a live App token mint."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SHIM = Path(__file__).resolve().parents[1] / "scripts" / "gh-app-shim"


def _load():
    loader = importlib.machinery.SourceFileLoader("gh_app_shim", str(SHIM))
    spec = importlib.util.spec_from_loader("gh_app_shim", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


shim = _load()


@pytest.mark.parametrize("args,owner", [
    (["pr", "view", "12", "-R", "metabolomics-us/go-modules"], "metabolomics-us"),
    (["pr", "view", "--repo=InferWeave/inferweave"], "inferweave"),
    (["pr", "view", "-RInferWeave/inferweave"], "inferweave"),
    (["pr", "view", "https://github.com/berlinguyinca/agar/pull/221"], "berlinguyinca"),
    (["api", "repos/metabolomics-us/woodpecker-slurm/pulls"], "metabolomics-us"),
    (["api", "-X", "GET", "/orgs/codingsandmore/repos"], "codingsandmore"),
    (["api", "orgs/codingsandmore?per_page=1"], "codingsandmore"),
    (["api", "repos/InferWeave/x/issues?q={owner}"], "inferweave"),
    (["api", "repos/InferWeave/{repo}/pulls"], "inferweave"),
    (["api", "-it", "-R", "repos/InferWeave/x/pulls"], "inferweave"),  # -t takes "-R" as its template
    (["api", "repos/InferWeave/x/compare/{owner}:main...main"], "inferweave"),
    (["api", "-iX", "GET", "repos/InferWeave/x/pulls"], "inferweave"),
    (["api", "--jq", ".x", "repos/InferWeave/x/commits"], "inferweave"),
    (["repo", "view", "codingsandmore/site", "--json", "name"], "codingsandmore"),
    (["repo", "list", "InferWeave", "-L", "5"], "inferweave"),
    (["repo", "view", "--json", "name", "InferWeave/x"], "inferweave"),
    (["repo", "clone", "codingsandmore/site", "dir"], "codingsandmore"),
    (["repo", "list", "--language", "go", "metabolomics-us"], "metabolomics-us"),
    (["repo", "list", "--unknown-flag", "x", "metabolomics-us"], None),
    (["repo", "list", "-L5", "-lgo", "metabolomics-us"], "metabolomics-us"),
    (["repo", "list", "-L", "5", "--", "metabolomics-us"], "metabolomics-us"),
    (["pr", "view", "1", "-R", "metabolomics-us/x", "--repo", "InferWeave/y"], "inferweave"),
    (["pr", "view", "1", "--repo=metabolomics-us/x", "-RInferWeave/y"], "inferweave"),
])
def test_owner_from_arguments(args, owner, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    assert shim.owner_of(args, cwd="/") == owner


def test_comment_flag_link_is_not_a_target(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
                    "https://github.com/metabolomics-us/go-modules.git"], check=True)
    args = ["pr", "close", "5", "--comment", "https://github.com/InferWeave/x/pull/1"]
    assert shim.owner_of(args, cwd=str(tmp_path)) == "metabolomics-us"


def test_links_in_bodies_are_not_targets(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
                    "https://github.com/metabolomics-us/go-modules.git"], check=True)
    args = ["pr", "comment", "5", "-b", "see https://github.com/InferWeave/inferweave/pull/1"]
    assert shim.owner_of(args, cwd=str(tmp_path)) == "metabolomics-us"


def test_mixed_case_github_url_names_its_owner(monkeypatch, tmp_path):
    cfg = tmp_path / "gh"
    cfg.mkdir()
    (cfg / "hosts.yml").write_text("github.com:\n    user: someone\n")
    monkeypatch.setenv("GH_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.setenv("GH_REPO", "metabolomics-us/go-modules")
    assert shim.owner_of(["pr", "view", "https://GitHub.com/InferWeave/x/pull/3"], cwd="/") == "inferweave"
    assert shim.targets_github_com(["pr", "view", "https://GitHub.com/InferWeave/x/pull/3"])


def test_pr_url_beats_gh_repo(monkeypatch):
    monkeypatch.setenv("GH_REPO", "metabolomics-us/go-modules")
    assert shim.owner_of(["pr", "view", "https://github.com/InferWeave/x/pull/3"], cwd="/") == "inferweave"


def test_repo_list_owner_beats_gh_repo(monkeypatch):
    monkeypatch.setenv("GH_REPO", "metabolomics-us/go-modules")
    assert shim.owner_of(["repo", "list", "InferWeave"], cwd="/") == "inferweave"


def test_body_reading_dash_r_is_not_the_repo_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
                    "https://github.com/metabolomics-us/go-modules.git"], check=True)
    args = ["pr", "comment", "5", "-b", "-R", "InferWeave/x"]
    assert shim.owner_of(args, cwd=str(tmp_path)) == "metabolomics-us"


def test_real_gh_is_never_a_copy_of_the_shim(tmp_path, monkeypatch):
    copy = tmp_path / "bin" / "gh"
    copy.parent.mkdir()
    copy.write_bytes(SHIM.read_bytes())
    copy.chmod(0o755)
    # a known executable named gh (a link to /usr/bin/true), after the copy on PATH
    other = tmp_path / "real" / "gh"
    other.parent.mkdir()
    other.symlink_to("/usr/bin/true")
    monkeypatch.setenv("PATH", f"{copy.parent}{os.pathsep}{other.parent}")
    monkeypatch.setenv("HERDR_GH_REAL", str(copy))
    assert shim.real_gh() == str(other)


def test_raw_graphql_run_never_looks_up_a_token(tmp_path):
    """Runs the shim itself with the real gh (--help, so nothing reaches GitHub). A 0600 key that cannot sign makes
    every token lookup leave a log line; the control run proves a lookup is visible, the graphql run makes none."""
    gh = shim.real_gh()
    if gh is None:
        pytest.skip("gh is not installed")
    assert not shim._is_shim(gh)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://github.com/metabolomics-us/go-modules.git"], check=True)
    key = tmp_path / "k.pem"
    key.write_text("not a key")
    key.chmod(0o600)
    ghcfg = tmp_path / "ghcfg"
    ghcfg.mkdir()
    (ghcfg / "hosts.yml").write_text("github.com:\n    user: someone\n")

    def run(args, cache):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_TOKEN", "GITHUB_TOKEN", "HERDR_GH_APP", "GH_REPO", "GH_HOST")}
        env.update(HERDR_GH_APP_CACHE=str(cache), HERDR_GH_APP_KEY=str(key), HERDR_GH_REAL=gh,
                   GH_CONFIG_DIR=str(ghcfg))  # github.com only: the reviewer's own saved hosts do not matter
        out = subprocess.run([str(SHIM), *args, "--help"], cwd=repo, env=env, capture_output=True, text=True,
                             timeout=30)
        assert out.returncode == 0
        log = cache / "shim.log"
        return log.read_text() if log.exists() else ""

    control = run(["pr", "view", "1"], tmp_path / "c1")
    assert "owner=metabolomics-us" in control  # the lookup was attempted and logged
    graphql = run(["api", "graphql", "-f", 'query={ repository(owner: "a", name: "b") { id } }'], tmp_path / "c2")
    assert "owner=" not in graphql


def test_raw_graphql_never_uses_the_app(monkeypatch):
    monkeypatch.setenv("GH_REPO", "metabolomics-us/go-modules")
    args = ["api", "graphql", "-f", 'query={ repository(owner: "InferWeave", name: "x") { id } }']
    assert shim.owner_of(args, cwd="/") is None
    assert not shim.app_read(args)
    mutation = ["api", "graphql", "-f", 'query=mutation { addComment(input: {subjectId: "x", body: "y"}) { clientMutationId } }']
    assert not shim.app_read(mutation)
    assert shim.write_permissions(mutation) is None


def test_merge_booleans_do_not_hide_the_repo_flag(monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    assert shim.owner_of(["pr", "create", "-f", "-R", "InferWeave/x"], cwd="/") == "inferweave"
    assert shim.owner_of(["pr", "merge", "1", "-r", "-R", "InferWeave/x"], cwd="/") == "inferweave"
    assert shim.owner_of(["pr", "merge", "1", "-s", "-m", "-R", "InferWeave/x"], cwd="/") == "inferweave"


def test_owner_from_git_remote(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
                    "git@github.com:metabolomics-us/fiehnlab-slurm-cluster.git"], check=True)
    assert shim.owner_of(["pr", "list"], cwd=str(tmp_path)) == "metabolomics-us"
    # a {owner} placeholder is filled in by gh from the cwd repository
    assert shim.owner_of(["api", "repos/{owner}/{repo}/pulls"], cwd=str(tmp_path)) == "metabolomics-us"


def test_repo_set_default_wins_over_origin(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    git = ["git", "-C", str(tmp_path)]
    subprocess.run(git + ["remote", "add", "origin", "https://github.com/berlinguyinca/fork.git"], check=True)
    subprocess.run(git + ["remote", "add", "upstream", "https://github.com/metabolomics-us/go-modules.git"],
                   check=True)
    assert shim.owner_of(["pr", "list"], cwd=str(tmp_path)) == "berlinguyinca"
    subprocess.run(git + ["config", "remote.upstream.gh-resolved", "base"], check=True)
    assert shim.owner_of(["pr", "list"], cwd=str(tmp_path)) == "metabolomics-us"


@pytest.mark.parametrize("url,owner", [
    ("https://github.com/metabolomics-us/x.git", "metabolomics-us"),
    ("git@github.com:InferWeave/x.git", "inferweave"),
    ("ssh://git@github.com/codingsandmore/x.git", "codingsandmore"),
    ("https://corp.ghe.com/metabolomics-us/x.git", None),
    ("git@corp.ghe.com:metabolomics-us/x.git", None),
    ("https://notgithub.com/a/x.git", None),
])
def test_only_github_com_remotes_name_an_owner(url, owner):
    assert shim._remote_owner(url) == owner


def test_default_remote_on_another_host_does_not_fall_back_to_origin(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    git = ["git", "-C", str(tmp_path)]
    subprocess.run(git + ["remote", "add", "origin", "https://github.com/metabolomics-us/x.git"], check=True)
    subprocess.run(git + ["remote", "add", "corp", "https://corp.ghe.com/acme/x.git"], check=True)
    subprocess.run(git + ["config", "remote.corp.gh-resolved", "base"], check=True)
    assert shim.owner_of(["pr", "list"], cwd=str(tmp_path)) is None


def test_owner_unknown_outside_a_repo(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    assert shim.owner_of(["pr", "list"], cwd=str(tmp_path)) is None


@pytest.mark.parametrize("args,read", [
    (["pr", "view", "1"], True),
    (["pr", "checks", "1", "--watch"], True),
    (["pr", "list", "-L", "5"], True),
    (["pr", "-R", "a/b", "view", "1"], True),
    (["run", "view", "9"], True),
    (["search", "prs", "x"], True),
    (["api", "repos/a/b/pulls"], True),
    (["api", "-X", "GET", "repos/a/b"], True),
    (["api", "graphql", "-f", "query={ repository(owner:\"a\", name:\"b\") { id } }"], True),
    (["api", "-X", "GET", "repos/a/b/pulls", "-f", "per_page=100"], True),
    (["api", "repos/a/b/pulls", "-X", "GET", "-F", "state=open"], True),
    (["api", "repos/a/b/pulls", "-X=GET", "-f", "per_page=5"], True),
    (["api", "-iXPOST", "repos/a/b/issues"], False),
    (["api", "-iX", "DELETE", "repos/a/b/issues/1/labels"], False),
    (["api", "-i", "repos/a/b/pulls"], True),
    (["api", "-i=false", "repos/a/b/pulls"], True),
    (["api", "-i=true", "repos/a/b/pulls"], True),
    (["api", "repos/a/b/issues", "-t", "-X", "-f", "title=x"], False),
    (["api", "repos/a/b/issues", "--jq", "-XGET", "-f", "title=x"], False),
    (["pr", "create", "--title", "t"], False),
    (["pr", "merge", "1", "--auto"], False),
    (["pr", "comment", "1", "-b", "x"], False),
    (["pr", "update-branch", "1"], False),
    (["issue", "create"], False),
    (["api", "-X", "POST", "repos/a/b/issues"], False),
    (["api", "--method=PATCH", "repos/a/b"], False),
    (["api", "repos/a/b/issues", "-f", "title=x"], False),
    (["api", "graphql", "-f", "query=mutation { x }"], False),
    (["api", "graphql", "-F", "query=@q.graphql"], False),
    (["api", "graphql", "--input", "body.json"], False),
    (["api", "graphql", "-F=query=@q.graphql"], False),
    (["api", "graphql", "-fquery=mutation { x }"], False),
    (["api", "repos/a/b/issues", "-ftitle=x"], False),
    (["api", "repos/a/b/issues", "-Ftitle=x"], False),
    (["secret", "set", "X"], False),
])
def test_read_classification(args, read):
    assert shim.is_read(args) is read


def test_app_read_allowlist_grouped():
    for args in (["pr", "list", "-da@me"], ["pr", "list", "-da", "@me"], ["pr", "list", "-dL5"]):
        assert not shim.app_read(args)
    assert shim.app_read(["pr", "list", "-a@me"])  # an identity flag: needs_user_identity decides
    assert shim.needs_user_identity(["pr", "list", "-a@me"])


@pytest.mark.parametrize("args,routed", [
    (["pr", "view", "1"], True),
    (["pr", "checks", "1"], True),
    (["run", "view", "9", "--log-failed"], True),
    (["release", "list"], False),          # drafts are listed only for callers with push access
    (["api", "repos/a/b/releases"], False),
    (["api", "repos/a/b/releases/latest"], True),
    (["api", "repos/a/b/pulls"], True),
    (["api", "repos/{owner}/{repo}/pulls"], True),
    (["api", "graphql", "-f", "query={ repository(owner:\"a\", name:\"b\") { id } }"], False),
    (["api", "issues"], False),            # issues assigned to the authenticated user
    (["api", "repos/a/b"], False),         # its permissions field describes the caller
    (["api", "graphql", "-f", 'query={ rateLimit { remaining } repository(owner:"a", name:"b") { id } }'], False),
    (["api", "repos/a/b/commits/abc/check-runs"], True),
    (["api", "repos/a/b/actions/runs?per_page=5"], True),
    (["api", "repos/a/b/subscription"], False),
    (["api", "repos/a/b/collaborators/x/permission"], False),
    (["api", "repos/a/b/notifications"], False),
    (["api", "repos/a/b/actions/secrets"], False),
    (["api", "repos/a/b/actions/runs/5/pending_deployments"], False),
    (["api", "repos/a/b/actions/runs/5/approvals"], False),
    (["api", "repos/a/b/actions/runs/5/jobs"], True),
    (["api", "repos/a/b/pulls/3/files?per_page=100"], True),
    (["api", "repos/a/b/contents/src/main.go?ref=x"], True),
    (["api", "orgs/a/repos"], False),
    (["repo", "clone", "a/b"], False),
    (["repo", "view", "a/b"], False),
    (["search", "prs", "x"], False),
    (["pr", "-R", "a/b", "view", "1"], False),
    (["pr", "create"], False),
])
def test_app_read_allowlist(args, routed):
    assert bool(shim.app_read(args)) is routed


@pytest.mark.parametrize("args,needed", [
    (["pr", "view", "1"], ("pull_requests", "checks", "statuses")),
    (["pr", "view", "1", "--json", "statusCheckRollup"], ("pull_requests", "checks", "statuses")),
    (["pr", "diff", "1"], ("pull_requests",)),
    (["pr", "checks", "1"], ("pull_requests", "checks", "statuses")),
    (["run", "view", "9"], ("actions",)),
    (["api", "repos/a/b/commits/abc/check-runs"], ("checks",)),
    (["api", "repos/a/b/commits/abc/status"], ("statuses",)),
    (["api", "repos/a/b/commits/abc"], ("contents",)),
    (["api", "repos/a/b/actions/runs"], ("actions",)),
])
def test_reads_name_their_permissions(args, needed):
    assert shim.app_read(args) == needed


def test_allowlisted_calls_are_not_blocked_by_the_identity_guard():
    """The identity guard and the allowlists together: allowlisted calls still reach the App."""
    for args in (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-f", "body=x"],
                 ["pr", "view", "1", "-R", "acme/code-reviewer"],
                 ["api", "repos/acme/code-reviewer/pulls/3/comments"]):
        assert not shim.needs_user_identity(args)
        assert shim.app_read(args) or shim.write_permissions(args)


def test_a_read_the_installation_cannot_serve_keeps_the_user_login():
    today = {"contents": "read", "metadata": "read", "pull_requests": "read", "statuses": "write"}
    assert shim.can_serve(today, ("pull_requests",), "read")
    assert not shim.can_serve(today, ("actions",), "read")
    assert not shim.can_serve(today, ("pull_requests", "checks", "statuses"), "read")
    assert not shim.can_serve(today, ("pull_requests",), "write")


@pytest.mark.parametrize("args,user", [
    (["api", "user"], True),
    (["api", "/user/repos"], True),
    (["pr", "list", "--author", "@me"], True),
    (["search", "prs", "--author=@me"], True),
    (["api", "users/someone"], False),
    (["status"], True),
    (["repo", "list"], True),
    (["repo", "list", "-L", "5"], True),
    (["repo", "list", "InferWeave"], False),
    (["repo", "view", "a/b", "--json", "viewerPermission"], True),
    (["issue", "view", "1", "--json", "comments"], True),
    (["pr", "view", "1", "--json", "title,reviews"], True),
    (["pr", "view", "1", "--json=latestReviews"], True),
    (["pr", "view", "1", "--json", "reactionGroups"], True),
    (["pr", "view", "1", "--comments"], True),
    (["pr", "view", "1", "--comments=true"], True),
    (["pr", "view", "1", "-c"], True),
    (["issue", "view", "3", "-wc"], True),
    (["pr", "list", "--assignee=@me"], True),
    (["pr", "list", "-S", "review-requested:@me"], True),
    (["issue", "comment", "3", "-b", "ping @me later"], False),
    (["pr", "create", "-t", "x", "-b", "cc @me"], False),
    (["issue", "comment", "3", "-b", "--assignee", "-R", "a/b"], False),   # body text "--assignee"
    (["issue", "comment", "3", "--body", "--author=@me"], False),         # body text "--author=@me"
    (["pr", "list", "-a@me"], True),
    (["pr", "list", "-a=@me"], True),
    (["pr", "list", "-A", "@me"], True),
    (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-fbody=cc @me"], False),
    (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-f", "body=x", "-it", "--assignee=@me"], False),
    (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-f", "body=x", "-it", "-a@me"], False),
    (["issue", "comment", "3", "-b", "--comments"], False),             # body text "--comments"
    (["issue", "comment", "3", "-b", "--json=comments"], False),        # body text "--json=comments"
    (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-f", "body=x", "-t", "--comments"], False),
    (["pr", "view", "1", "--json", "title,state"], False),
    (["pr", "view", "1", "-R", "acme/code-reviewer"], False),
    (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-f", "body=x"], False),
    (["api", "graphql", "-f", "query={ viewer { login } }"], True),
    (["pr", "status"], True),
    (["issue", "status", "-R", "a/b"], True),
    (["pr", "list"], False),
])
def test_identity_dependent_calls_keep_the_user_token(args, user):
    assert shim.needs_user_identity(args) is user


@pytest.mark.parametrize("args,needed", [
    (["pr", "create", "--title", "t"], ("pull_requests", "contents", "workflows")),
    (["pr", "merge", "1", "--auto"], ("pull_requests", "contents")),
    (["issue", "comment", "1", "-b", "x"], ("issues",)),
    (["api", "-X", "POST", "repos/a/b/issues/3/comments"], ("issues",)),
    (["api", "repos/a/b/issues/3/comments", "-f", "body=x"], ("issues",)),
    (["api", "-X", "POST", "repos/a/b/statuses/abc1234"], ("statuses",)),
    (["api", "-X", "DELETE", "repos/a/b/issues/3/reactions/9"], None),
    (["api", "-X", "POST", "repos/a/b/pulls/3/reviews"], None),
    (["api", "-X", "DELETE", "repos/a/b/issues/comments/9"], None),
    (["secret", "set", "X"], None),
    (["workflow", "run", "x"], None),
    (["api", "-X", "PATCH", "repos/a/b"], None),
    (["api", "-X", "PUT", "repos/a/b/pulls/7/merge"], ("pull_requests", "contents")),
    (["api", "-X", "POST", "repos/a/b/issues?x=1"], ("issues",)),
    (["api", "-iX", "POST", "repos/a/b/issues"], ("issues",)),
    (["pr", "-R", "a/b", "create"], None),  # group flags before the subcommand: not on the allowlist
    (["pr", "create", "-R", "a/b", "--title=t", "-b", "x"], ("pull_requests", "contents", "workflows")),
    (["pr", "create", "-dt", "x"], None),  # grouped short flags
    (["pr", "create", "--title", "x", "--some-new-flag"], None),
    (["pr", "merge", "1", "--squash", "--auto", "--delete-branch"], ("pull_requests", "contents")),
    (["pr", "merge", "1", "--auto=true"], None),
    (["pr", "close", "1", "-c", "done"], ("pull_requests",)),
    (["pr", "close", "1", "--delete-branch"], None),
    (["pr", "review", "1", "--approve"], None),
    (["pr", "edit", "1", "--add-project", "Roadmap"], None),
    (["issue", "edit", "1", "--remove-project=Roadmap"], None),
    (["pr", "create", "--project", "Roadmap"], None),
    (["issue", "create", "-p", "Roadmap"], None),
    (["issue", "create", "-pRoadmap"], None),
    (["pr", "create", "-b", "-p is fine"], ("pull_requests", "contents", "workflows")),
    (["pr", "create", "-t", "--project notes"], ("pull_requests", "contents", "workflows")),
    (["pr", "comment", "1", "--edit-last", "-b", "x"], None),
    (["issue", "comment", "1", "--delete-last"], None),
    (["api", "-X", "PUT", "repos/a/b/pulls/7/update-branch"], ("pull_requests", "contents")),
    (["api", "-X", "POST", "repos/a/b/pulls/7/comments"], None),
])
def test_write_permissions(args, needed):
    assert shim.write_permissions(args) == needed


@pytest.mark.parametrize("args,env,ok", [
    (["pr", "list"], {}, True),
    (["pr", "list", "-R", "github.com/a/b"], {}, True),
    (["pr", "list", "-R", "corp.ghe.com/a/b"], {}, False),
    (["pr", "view", "https://corp.ghe.com/a/b/pull/1"], {}, False),
    (["pr", "view", "https://github.com/a/b/pull/1"], {}, True),
    (["pr", "comment", "1", "-b", "https://example.com/log is the cause"], {}, True),
    (["pr", "comment", "1", "-b", "--hostname"], {}, True),               # body text "--hostname"
    (["pr", "comment", "1", "-b", "--hostname=ghe.example.com"], {}, True),
    (["api", "-X", "POST", "repos/a/b/issues/3/comments", "-fbody=x", "-it", "https://example.com/"], {}, True),
    (["api", "-it", "--hostname=ghe.example.com", "repos/a/b/pulls"], {}, True),  # -t consumes the next token
    (["api", "--hostname", "ghe.example.com", "repos/a/b/pulls"], {}, False),
    (["api", "-t=", "--hostname=ghe.example.com", "repos/a/b/pulls"], {}, False),  # -t= is empty, not the next arg
    (["api", "-it=", "--hostname", "ghe.example.com", "repos/a/b/pulls"], {}, False),
    (["api", "--hostname=ghe.example.com", "repos/a/b/pulls"], {}, False),
    (["pr", "view", "https://ghe.example.com/a/b/pull/1"], {}, False),
    (["pr", "view", "1", "-R", "ghe.example.com/a/b"], {}, False),
    (["pr", "view", "1", "-Rghe.example.com/a/b"], {}, False),
    (["pr", "view", "--", "https://ghe.example.com/a/b/pull/1"], {}, False),
    (["pr", "view", "--", "https://github.com/a/b/pull/1"], {}, True),
    (["issue", "list", "-aRobert"], {}, True),
    (["pr", "view", "1", "-c", "-R", "ghe.example.com/a/b"], {}, False),
    (["issue", "close", "3", "-c", "done", "-R", "ghe.example.com/a/b"], {}, False),
    (["issue", "list", "-dR", "ghe.example.com/a/b"], {}, False),
    (["api", "--hostname", "corp.ghe.com", "repos/a/b"], {}, False),
    (["pr", "view", "1", "-wR", "corp.ghe.com/a/b"], {}, False),
    (["pr", "list"], {"GH_HOST": "corp.ghe.com"}, False),
    (["pr", "list"], {"GH_REPO": "corp.ghe.com/a/b"}, False),
])
def test_only_github_com_gets_the_app_token(args, env, ok, monkeypatch, tmp_path):
    cfg = tmp_path / "gh"
    cfg.mkdir()
    (cfg / "hosts.yml").write_text("github.com:\n    user: someone\n")
    monkeypatch.setenv("GH_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.delenv("GH_REPO", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert shim.targets_github_com(args) is ok



@pytest.mark.parametrize("hosts,ok", [
    ("github.com:\n    user: a\n", True),
    ("corp.ghe.com:\n    user: a\n", False),
    ("github.com:\n    user: a\ncorp.ghe.com:\n    user: b\n", False),
    ("  corp.ghe.com:\n      user: a\n", False),
    ("  github.com:\n      user: a\n", True),
    ("{github.com: {user: a}, corp.ghe.com: {user: b}}\n", False),
    # gh writes a one-line flow map for a user: no host in it, the App stays on
    ("github.com:\n    users:\n        someone: {oauth_token: gho_x}\n    user: someone\n", True),
    ("github.com:\n    users:\n        someone: {oauth_token: gho_x}\ncorp.ghe.com:\n    user: b\n", False),
    ("github.com: {user: a}\ncorp.ghe.com: {user: b}\n", False),
    # each of these is caught only by its own fail-closed branch (no other foreign host key in the file):
    ("github.com:\n    users: {\n        someone: x}\n", False),  # a flow map spanning lines
    ("github.com:\n    x: {corp.ghe.com: 1}\n", False),  # a host-like key inside a flow map
    ("github.com:\n    <<: *h\n", False),  # an alias / merge key
    ('github.com:\n    x: {"}": 1,\n    y: 2, "{": z}\n', False),  # quoted braces cannot balance a split map
    ('github.com:\n    users:\n        someone: {oauth_token: "a{b"}\n', True),  # quoted brace in a value
    (None, True),
])
def test_saved_default_host_is_respected(hosts, ok, monkeypatch, tmp_path):
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.delenv("GH_REPO", raising=False)
    cfg = tmp_path / "gh"
    cfg.mkdir()
    if hosts is not None:
        (cfg / "hosts.yml").write_text(hosts)
    monkeypatch.setenv("GH_CONFIG_DIR", str(cfg))
    assert shim.targets_github_com(["api", "repos/a/b"]) is ok


def test_literal_endpoint_beats_gh_repo(monkeypatch):
    monkeypatch.setenv("GH_REPO", "metabolomics-us/go-modules")
    assert shim.owner_of(["api", "repos/InferWeave/x/pulls"], cwd="/") == "inferweave"
    assert shim.owner_of(["pr", "list"], cwd="/") == "metabolomics-us"


def test_cache_is_keyed_by_app_id():
    assert shim.APP_ID in os.path.basename(shim._cache_path("metabolomics-us"))


def test_unwritable_cache_falls_back(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(shim, "CACHE", str(blocker / "cache"))
    key = tmp_path / "k.pem"
    key.write_text("x")
    key.chmod(0o600)
    monkeypatch.setattr(shim, "KEY", str(key))
    assert shim.token_for("metabolomics-us") is None


@pytest.mark.parametrize("content", ['[]', '"x"', '{"expires": "soon", "token": 1}', '{"permissions": 3}',
                                     '{"expires": 1' + '0' * 400 + ', "token": "ghs_aaaaaaaaaaaaaaaaaaaa"}',
                                     '{"none_until": 1' + '0' * 400 + '}'])
def test_malformed_cache_entry_is_ignored(tmp_path, monkeypatch, content):
    """A cache file of the wrong shape must not crash the shim: it is treated as absent."""
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(shim, "CACHE", str(cache))
    Path(shim._cache_path("metabolomics-us")).write_text(content)
    key = tmp_path / "k.pem"
    key.write_text("not a key")
    key.chmod(0o600)
    monkeypatch.setattr(shim, "KEY", str(key))
    assert shim.token_for("metabolomics-us") is None  # falls through to minting, which fails closed on the bad key


@pytest.mark.parametrize("drop", ["format", "repository_selection", None])
def test_cache_entry_needs_format_and_all_repositories(tmp_path, monkeypatch, drop):
    """A valid entry is served from the cache; one missing either field is not (minting then fails on a key
    that cannot sign, so the result is None). Needs no App key and no network."""
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    key = tmp_path / "k.pem"
    key.write_text("not a key")
    key.chmod(0o600)
    monkeypatch.setattr(shim, "CACHE", str(cache))
    monkeypatch.setattr(shim, "KEY", str(key))
    entry = {"token": "ghs_" + "a" * 36, "expires": time.time() + 3000, "permissions": {"metadata": "read"},
             "repository_selection": "all", "format": shim.CACHE_FORMAT}
    if drop:
        entry.pop(drop)
    Path(shim._cache_path("metabolomics-us")).write_text(json.dumps(entry))
    got = shim.token_for("metabolomics-us")
    if drop:
        assert got is None
    else:
        assert got == (entry["token"], entry["permissions"])


def test_key_with_loose_mode_is_refused(tmp_path):
    key = tmp_path / "k.pem"
    key.write_text("x")
    key.chmod(0o644)
    assert not shim._key_ok(str(key))
    key.chmod(0o600)
    assert shim._key_ok(str(key))


@pytest.mark.skipif(not shim._key_ok(shim.KEY), reason="the herdr-engineering App key is not on this host")
def test_live_mint_uses_the_app_budget(tmp_path, monkeypatch):
    """Mints a real installation token and checks GitHub accounts it to the App, not a user."""
    monkeypatch.setattr(shim, "CACHE", str(tmp_path / "cache"))
    got = shim.token_for("metabolomics-us")
    assert got is not None
    token, perms = got
    assert token.startswith("ghs_")  # the installation grants all repositories (else token_for returns None)
    assert perms.get("metadata") == "read"
    req = urllib.request.Request("https://api.github.com/rate_limit",
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": "test"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        core = json.load(resp)["resources"]["core"]
    assert core["limit"] >= 5000
    # only an installation token is refused /user ("Resource not accessible by integration");
    # a user token would answer it, so this tells the App budget from the operator's.
    req = urllib.request.Request("https://api.github.com/user",
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": "test"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=10)
    assert err.value.code == 403
    cached = json.loads(Path(shim._cache_path("metabolomics-us")).read_text())
    assert cached["token"] == token
    assert os.stat(shim._cache_path("metabolomics-us")).st_mode & 0o777 == 0o600
    assert cached["repository_selection"] == "all" and cached["format"] == shim.CACHE_FORMAT
    # second call is served from the cache
    assert shim.token_for("metabolomics-us")[0] == token
    # an entry from an earlier version (no format, no repository_selection) is not trusted: minted again
    old = {k: v for k, v in cached.items() if k not in ("format", "repository_selection")}
    Path(shim._cache_path("metabolomics-us")).write_text(json.dumps(old))
    assert shim.token_for("metabolomics-us")[0] != token


def test_writes_keep_the_user_login_unless_opted_in(monkeypatch, tmp_path):
    """main() leaves GH_TOKEN unset for an allowlisted write unless HERDR_GH_APP_WRITES=on."""
    seen = {}
    monkeypatch.setattr(shim, "real_gh", lambda: "/usr/bin/true")
    monkeypatch.setattr(shim, "owner_of", lambda args: "berlinguyinca")
    monkeypatch.setattr(shim, "targets_github_com", lambda args: True)
    monkeypatch.setattr(shim, "token_for", lambda owner: ("app-token", {"pull_requests": "write", "contents": "write",
                                                                      "issues": "write"}))
    monkeypatch.setattr(shim.os, "execve", lambda path, argv, env: seen.update(env=env))
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "HERDR_GH_APP", "HERDR_GH_APP_WRITES"):
        monkeypatch.delenv(var, raising=False)
    write = ["gh", "issue", "comment", "3", "-R", "berlinguyinca/x", "-b", "hi"]
    shim.main(write)
    assert "GH_TOKEN" not in seen["env"]
    monkeypatch.setenv("HERDR_GH_APP_WRITES", "on")
    shim.main(write)
    assert seen["env"].get("GH_TOKEN") == "app-token"


def test_a_caller_token_keeps_the_app_out_unless_the_caller_opts_in(monkeypatch, tmp_path):
    """Fleet automerge sets GH_TOKEN for its own login; HERDR_GH_APP_OVER_CALLER_TOKEN=on moves only its
    allowlisted reads to the App. Its writes, and every call without the opt-in, keep the caller's token."""
    seen = {}
    monkeypatch.setattr(shim, "real_gh", lambda: "/usr/bin/true")
    monkeypatch.setattr(shim, "owner_of", lambda args: "berlinguyinca")
    monkeypatch.setattr(shim, "targets_github_com", lambda args: True)
    monkeypatch.setattr(shim, "token_for", lambda owner: ("app-token", {"pull_requests": "write", "contents": "write",
                                                                      "checks": "read", "statuses": "write",
                                                                      "issues": "write"}))
    monkeypatch.setattr(shim.os, "execve", lambda path, argv, env: seen.update(env=env))
    for var in ("GITHUB_TOKEN", "HERDR_GH_APP", "HERDR_GH_APP_OVER_CALLER_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GH_TOKEN", "service-token")
    monkeypatch.setenv("HERDR_GH_APP_WRITES", "on")
    read = ["gh", "api", "repos/berlinguyinca/x/commits/abc/check-runs"]
    write = ["gh", "issue", "comment", "3", "-R", "berlinguyinca/x", "-b", "hi"]
    shim.main(read)
    assert seen["env"]["GH_TOKEN"] == "service-token"
    monkeypatch.setenv("HERDR_GH_APP_OVER_CALLER_TOKEN", "on")
    shim.main(read)
    assert seen["env"]["GH_TOKEN"] == "app-token"
    shim.main(write)  # even with HERDR_GH_APP_WRITES=on: a caller's token is never replaced for a write
    assert seen["env"]["GH_TOKEN"] == "service-token"
    shim.main(["gh", "api", "user"])
    assert seen["env"]["GH_TOKEN"] == "service-token"
