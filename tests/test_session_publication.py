"""Publishing a session's work as a draft pull request: real git and a real bare remote; `gh` is a stand-in program on
disk, as in tests/ship (no network, and nothing here was proven against GitHub itself)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import session_publication as sp

SESSION = "a" * 64
URL = "https://github.com/o/r.git"

STAND_IN = r"""#!__PY__
import json, os, sys
state = json.load(open("__STATE__"))
argv = sys.argv[1:]
body = json.loads(sys.stdin.read()) if "--input" in argv else {}
method, rest, i = "GET", [], 1
while i < len(argv):
    if argv[i] == "-X": method = argv[i + 1]; i += 2
    elif argv[i] == "--input": i += 2
    else: rest.append(argv[i]); i += 1
path = rest[0].partition("?")[0]
parts = path.split("/")[3:]
with open("__LOG__", "a") as log: log.write(json.dumps([method, rest[0], body]) + "\n")
def out(o): sys.stdout.write(json.dumps(o))
def fail(text): sys.stderr.write(text); sys.exit(1)
if state.get("down"): fail("stand-in gh: no network")
if not parts: out(state["repo"])
elif parts[0] == "branches":
    name = "/".join(parts[1:])
    if name not in state["protected"]: fail("gh: Branch not found (HTTP 404)")
    out({"protected": True})
elif parts[0] == "rules": out(state["rules"])
elif parts[0] == "pulls" and len(parts) == 1 and method == "GET":
    out([p for p in state["prs"] if p["state"] == "open"])
elif parts[0] == "pulls" and method == "POST":
    if state.get("fail_create"): fail("gh: Validation Failed (HTTP 422)")
    pr = {"number": 40 + len(state["prs"]), "state": "open", "draft": body["draft"], "auto_merge": None,
          "title": body["title"], "body": body["body"], "base": {"ref": body["base"]}, "head": {"ref": body["head"]},
          "html_url": "https://github.com/o/r/pull/%d" % (40 + len(state["prs"]))}
    state["prs"].append(pr); json.dump(state, open("__STATE__", "w")); out(pr)
elif parts[0] == "pulls" and method == "PATCH":
    pr = next(p for p in state["prs"] if p["number"] == int(parts[1]))
    pr.update(body); json.dump(state, open("__STATE__", "w")); out(pr)
elif parts[0] == "pulls" and parts[-1] == "files": out([{"filename": "a.txt", "status": "modified", "additions": 1, "deletions": 0}])
elif parts[0] == "pulls" and parts[-1] == "comments": out([{"user": {"login": "rev"}, "body": "inline note", "path": "a.txt"}])
elif parts[0] == "issues": out([{"user": {"login": "rev"}, "body": "please add a test"}])
else: fail("stand-in gh: unhandled " + rest[0])
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        home = tmp / "home"
        home.mkdir()
        (home / ".gitconfig").write_text("[user]\n name = Test\n email = test@example.invalid\n")
        self.env = {"HOME": str(home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
        self.bare, self.repo = tmp / "origin.git", (tmp / "repo").resolve()
        self.bare.mkdir()
        self.repo.mkdir()
        git(self.bare, "init", "-q", "--bare", "-b", "main")
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-qm", "Start")
        git(self.repo, "remote", "add", "origin", URL)
        git(self.repo, "config", f"url.{self.bare}.insteadOf", URL)
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "checkout", "-qb", "feat/green-beans")
        self.state, self.log = tmp / "gh.json", tmp / "gh.log"
        self.gh_state(prs=[])
        script = tmp / "gh"
        script.write_text(STAND_IN.replace("__PY__", sys.executable).replace("__STATE__", str(self.state)).replace("__LOG__", str(self.log)))
        script.chmod(0o755)
        self.publisher = sp.Publisher((self.repo,), tmp / "records", gh=(str(script),), env=self.env)

    def gh_state(self, **changes) -> None:
        state = json.loads(self.state.read_text()) if self.state.exists() else {
            "repo": {"default_branch": "main", "fork": False, "archived": False, "permissions": {"push": True}},
            "protected": [], "rules": [], "prs": []}
        self.state.write_text(json.dumps({**state, **changes}))

    def prs(self) -> list[dict]:
        return json.loads(self.state.read_text())["prs"]

    def writes(self) -> list[list]:
        return [c for c in map(json.loads, self.log.read_text().splitlines()) if c[0] != "GET"] if self.log.exists() else []

    def edit(self, name: str = "a.txt", text: str = "two\n") -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def review(self) -> dict:
        return self.publisher.review(self.repo, SESSION, {"branch": None, "changes": "", "revision": "old", "session_key": SESSION})

    def body(self, review: dict | None = None, **changes) -> dict:
        review = review or self.review()
        return {"mode": "draft", "branch": review["branch"], "revision": review["revision"],
                "commit_message": review["commit_message"] or "m", "title": review["title"] or "t",
                "description": review["description"] or "d", **changes}

    def publish(self, body: dict | None = None, session: str = SESSION, **kw) -> tuple[int, dict]:
        try:
            return self.publisher.publish(self.repo, session, body or self.body(), **kw)
        except sp.Refused as exc:
            return exc.status, {"error": exc.reason}

    def remote(self, branch: str = "feat/green-beans") -> str:
        return git(self.bare, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")

    def hook(self, name: str, script: str) -> None:
        path = self.repo / ".git" / "hooks" / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return World(tmp_path)


def test_review_shows_staged_unstaged_and_untracked_work(world):
    world.edit("a.txt", "staged\n")
    git(world.repo, "add", "a.txt")
    world.edit("a.txt", "staged\nunstaged\n")
    world.edit("new/notes.txt", "fresh\n")
    world.edit(".gitignore", "build/\n")
    world.edit("build/out.bin", "junk\n")
    index = git(world.repo, "diff", "--cached")
    view = world.review()
    assert view["publication"]["available"] is True and view["branch"] == "feat/green-beans"
    assert "+unstaged" in view["changes"] and "+fresh" in view["changes"] and "junk" not in view["changes"]
    states = {f["path"]: f["state"] for f in view["publication"]["files"]}
    assert states == {"a.txt": "staged and unstaged", "new/notes.txt": "untracked", ".gitignore": "untracked"}
    assert view["title"] == "Green beans" and "new/notes.txt" in view["description"]
    assert view["revision"] == world.review()["revision"] and git(world.repo, "diff", "--cached") == index
    world.edit("new/notes.txt", "other\n")
    assert world.review()["revision"] != view["revision"]


def test_publish_commits_pushes_and_opens_a_draft_once(world):
    world.edit()
    world.edit("new.txt", "fresh\n")
    body = world.body(commit_message="Grow beans", title="Beans", description="Why")
    status, done = world.publish(body)
    assert status == 201 and done["number"] == 40 and done["status"] == "draft" and done["url"].endswith("/pull/40")
    assert world.remote() == git(world.repo, "rev-parse", "HEAD") == done["commit"]
    assert git(world.repo, "log", "-1", "--format=%s") == "Grow beans" and git(world.repo, "status", "--porcelain") == ""
    assert world.prs()[0]["draft"] is True and world.prs()[0]["base"]["ref"] == "main"
    assert world.remote("main") != done["commit"]
    again, repeat = world.publish(body)
    assert again == 200 and repeat["repeated"] is True and repeat["number"] == 40
    assert [c[0] for c in world.writes()] == ["POST"] and git(world.repo, "rev-list", "--count", "HEAD") == "2"
    assert world.publish({**body, "title": "Other"})[0] == 409  # its revision is past


def test_a_request_id_is_bound_to_its_content(world):
    world.edit()
    body = world.body(request_id="0123456789abcdef")
    assert world.publish(body)[0] == 201
    assert world.publish(body)[0] == 200
    status, answer = world.publish({**body, "title": "Changed"})
    assert status == 409 and "request_id" in answer["error"]


def test_stale_and_foreign_requests_change_nothing(world):
    world.edit()
    body = world.body()
    world.edit(text="three\n")
    assert world.publish(body)[0] == 409
    assert world.publish(world.body(branch="feat/other"))[0] == 409
    assert world.remote() == "" and git(world.repo, "status", "--porcelain") == "M a.txt"


def test_a_rejected_commit_hook_leaves_the_checkout_as_it_was(world):
    world.edit()
    world.edit("new.txt", "fresh\n")
    world.hook("pre-commit", "echo lint says no >&2\nexit 1\n")
    before = git(world.repo, "status", "--porcelain")
    status, answer = world.publish()
    assert status == 422 and "lint says no" in answer["error"]
    assert git(world.repo, "status", "--porcelain") == before and world.remote() == "" and world.writes() == []


def test_a_hook_that_changes_the_commit_stops_before_the_push(world):
    world.edit()
    world.hook("pre-commit", "echo sneaky > extra.txt\ngit add extra.txt\n")
    status, answer = world.publish()
    assert status == 409 and "hook" in answer["error"] and world.remote() == ""
    assert "+sneaky" in world.review()["changes"]  # reviewed again, with what the hook added


def test_a_push_that_fails_is_continued_not_repeated(world):
    world.edit()
    world.hook("pre-push", "exit 1\n")
    first = world.review()
    body = world.body(first)
    status, answer = world.publish(body)
    assert status == 502 and "committed" in answer["error"] and world.remote() == ""
    retry = world.review()  # the app compares these with what it showed before it sends the request again
    assert (retry["revision"], retry["changes"], retry["branch"]) == (first["revision"], first["changes"], first["branch"])
    (world.repo / ".git" / "hooks" / "pre-push").unlink()
    assert world.publish(body)[0] == 201
    assert git(world.repo, "rev-list", "--count", "HEAD") == "2" and len(world.prs()) == 1


def test_a_pull_request_that_fails_is_continued_with_the_app_seeing_the_same_review(world):
    world.edit()
    world.gh_state(fail_create=True)
    first = world.review()
    status, answer = world.publish(world.body(first))
    assert status == 502 and "pushed" in answer["error"] and world.remote() != ""
    world.gh_state(fail_create=False)
    retry = world.review()
    assert (retry["revision"], retry["changes"]) == (first["revision"], first["changes"])
    assert world.publish(world.body(retry, title="Edited"))[0] == 201
    assert [p["title"] for p in world.prs()] == ["Edited"] and git(world.repo, "rev-list", "--count", "HEAD") == "2"


def test_an_existing_draft_is_shown_and_updated(world):
    world.edit()
    world.publish()
    world.edit(text="three\n")
    view = world.review()
    assert view["pull_request"]["status"].startswith("draft #40") and "a.txt" in view["pull_request"]["changes"]
    assert view["pull_request"]["comments"] == ["rev: please add a test", "rev on a.txt: inline note"]
    assert view["title"] == "Green beans"
    assert world.publish(world.body(view))[0] == 201 and len(world.prs()) == 1
    assert world.remote() == git(world.repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("change", [{"draft": False}, {"auto_merge": {"merge_method": "squash"}}])
def test_a_pull_request_that_could_merge_is_not_pushed_to(world, change):
    world.edit()
    world.publish()
    pushed = world.remote()
    world.gh_state(prs=[{**world.prs()[0], **change}])
    world.edit(text="three\n")
    status, answer = world.publish()
    assert status == 422 and "#40" in answer["error"] and world.remote() == pushed


@pytest.mark.parametrize(
    "state, word",
    [
        ({"protected": ["feat/green-beans"]}, "protected"),
        ({"rules": [{"type": "pull_request"}]}, "protected"),
        ({"repo": {"default_branch": "main", "fork": True, "permissions": {"push": True}}}, "fork"),
        ({"repo": {"default_branch": "main", "fork": False, "permissions": {"push": False}}}, "permission"),
        ({"repo": {"default_branch": "dev", "fork": False, "permissions": {"push": True}}}, "default branch"),
        ({"down": True}, "GitHub"),
    ],
)
def test_what_github_says_can_refuse(world, state, word):
    world.edit()
    world.gh_state(**state)
    view = world.review()
    assert view["publication"]["available"] is False and word in view["publication"]["reason"]
    assert view["commit_message"] == "" and word in view["description"]
    status, answer = world.publish(world.body(view))
    assert status == (502 if "down" in state else 422) and word in answer["error"]
    assert world.remote() == "" and git(world.repo, "status", "--porcelain") == "M a.txt"


@pytest.mark.parametrize("branch", ["main", "master", "release/2", "production"])
def test_protected_branch_names_are_refused(world, branch):
    git(world.repo, "checkout", "-qB", branch)
    world.edit()
    status, answer = world.publish()
    assert status == 422 and "branch" in answer["error"] and git(world.repo, "status", "--porcelain") == "M a.txt"


@pytest.mark.parametrize("name", [".env", "deploy/.env.production", "keys/server.pem", "id_ed25519", "credentials.json"])
def test_secret_files_are_named_and_refused_and_not_shown(world, name):
    world.edit(name, "value = hunter2\n")
    view = world.review()
    assert name in view["publication"]["reason"] and "hunter2" not in view["changes"]
    status, answer = world.publish(world.body(view))
    assert status == 422 and name in answer["error"] and world.remote() == ""


def test_a_secret_in_an_earlier_commit_or_in_a_line_is_refused(world):
    world.edit(".env", "x=1\n")
    git(world.repo, "add", ".env")
    git(world.repo, "commit", "-qm", "oops")
    git(world.repo, "rm", "-q", ".env")
    git(world.repo, "commit", "-qm", "gone")
    world.edit()
    assert ".env" in world.publish()[1]["error"]
    git(world.repo, "checkout", "-q", "--force", "main")
    git(world.repo, "checkout", "-qb", "feat/two")
    world.edit("conf.py", "-----BEGIN " + "PRIVATE KEY-----\n")
    status, answer = world.publish()
    assert status == 422 and "conf.py" in answer["error"]


def test_an_example_env_file_is_fine(world):
    world.edit(".env.example", "TOKEN=\n")
    assert world.publish()[0] == 201


@pytest.mark.parametrize(
    "text",
    [
        "Never push from this repository.",
        "Do NOT push that branch",
        "Agents must not open pull requests here.",
        "Pushing is forbidden.",
        "You may not publish branches.",
        "Ship committed work with `herdr-eng ship`.",
    ],
)
def test_repository_rules_that_forbid_publishing_are_obeyed(world, text):
    world.edit("AGENTS.md", f"# Rules\n- {text}\n")
    status, answer = world.publish()
    assert status == 422 and "AGENTS.md" in answer["error"] and world.remote() == ""


def test_a_rule_already_on_the_default_branch_counts_after_the_session_removed_it(world):
    git(world.repo, "checkout", "-q", "main")
    world.edit("CLAUDE.md", "Do not push.\n")
    git(world.repo, "add", "CLAUDE.md")
    git(world.repo, "commit", "-qm", "rules")
    git(world.repo, "push", "-q", "origin", "main")
    git(world.repo, "checkout", "-qB", "feat/green-beans")
    (world.repo / "CLAUDE.md").unlink()
    assert "CLAUDE.md" in world.publish()[1]["error"]


def test_ordinary_rules_about_main_do_not_refuse(world):
    world.edit("AGENTS.md", "\n".join([
        "- never push to `main`, never force-push a branch someone else owns.",
        "- Never push directly to the default branch. Do not push secrets.",
        "- In a repository with `.herdr/pipeline.yaml` at `mode: on`, do it through `herdr-eng ship`.",
        "- Commit or push only when the user asks.",
        "- **Never force-push** (`git push --force` / `git push -f`) to any branch.",
        "- Do not push commits directly to `main`/`master`. Never push implementation work directly to `main`.",
        "- **Never push to or merge into `master` directly.**",
        "- Never rebase a branch that has an open PR or has been shared.",
        "- Do not publish packages by hand. Never publish to the default branch.",
    ]))
    assert world.publish()[0] == 201


@pytest.mark.parametrize("text", ["mode: on\n", "mode: [\n"])
def test_the_pipeline_file_routes_to_ship(world, text):
    world.edit(".herdr/pipeline.yaml", text)
    status, answer = world.publish()
    assert status == 422 and "pipeline.yaml" in answer["error"] and world.remote() == ""


def test_detached_head_submodules_and_unfinished_merges_are_refused(world):
    world.edit()
    git(world.repo, "checkout", "-q", "--detach")
    assert world.review()["publication"]["available"] is False
    assert "detached" in world.publish({"mode": "draft", "branch": "x", "revision": "old", "commit_message": "m",
                                        "title": "t", "description": "d"})[1]["error"]
    git(world.repo, "checkout", "-q", "feat/green-beans")
    nested = world.repo / "vendor"
    nested.mkdir()
    git(nested, "init", "-q", "-b", "main")
    git(nested, "commit", "-qm", "x", "--allow-empty")
    assert "submodule" in world.publish()[1]["error"]
    subprocess.run(["rm", "-rf", str(nested)], check=True)
    (world.repo / ".git" / "MERGE_HEAD").write_text(git(world.repo, "rev-parse", "HEAD") + "\n")
    assert "merge" in world.publish()[1]["error"]


@pytest.mark.parametrize(
    "key, value, word",
    [
        ("remote.origin.url", "https://example.invalid/o/r.git", "GitHub"),
        ("remote.origin.pushurl", "https://github.com/other/r.git", "push"),
        ("branch.feat/green-beans.remote", "upstream", "upstream"),
    ],
)
def test_other_remotes_are_refused(world, key, value, word):
    world.edit()
    git(world.repo, "config", key, value)
    status, answer = world.publish()
    assert status in (409, 422) and word in answer["error"]


def test_commits_on_origin_that_are_not_here_are_never_overwritten(world):
    world.edit()
    world.publish()
    theirs = world.remote()
    git(world.repo, "reset", "-q", "--soft", "HEAD~1")
    git(world.repo, "commit", "-qm", "rewritten")
    status, answer = world.publish()
    assert status == 422 and "origin" in answer["error"] and world.remote() == theirs


def test_nothing_to_publish_and_another_working_agent(world):
    assert "nothing" in world.publish({"mode": "draft", "branch": "feat/green-beans", "revision": world.review()["revision"],
                                       "commit_message": "m", "title": "t", "description": "d"})[1]["error"]
    world.edit()
    status, answer = world.publish(busy=True)
    assert status == 409 and "agent" in answer["error"] and world.remote() == ""


def test_a_checkout_that_was_not_enabled_is_refused(world):
    world.edit()
    body = world.body()
    world.publisher.roots = ()
    assert world.review()["publication"]["available"] is False
    status, answer = world.publish(body)
    assert status == 404 and "publish_roots" in answer["error"]


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "ready"}, {"mode": None}, {"confirmed": False}, {"confirmed": "yes"}, {"title": " "},
        {"title": "a\nb"}, {"commit_message": "x\x00"}, {"description": 3}, {"revision": ""},
        {"request_id": "../x"}, {"force": True},
    ],
)
def test_what_is_no_confirmed_request_is_refused(world, change):
    world.edit()
    body = world.body()
    assert world.publish({**body, **change})[0] == 400
    assert world.remote() == ""


def test_dashes_and_markup_in_text_reach_neither_git_nor_gh_as_options(world):
    world.edit("--upload-pack=x", "1\n")
    world.edit(":(glob)**", "2\n")
    status, done = world.publish(world.body(commit_message="--amend", title="-X DELETE", description="--input x"))
    assert status == 201 and git(world.repo, "log", "-1", "--format=%B").strip() == "--amend"
    assert git(world.repo, "rev-list", "--count", "HEAD") == "2" and world.prs()[0]["title"] == "-X DELETE"


def test_a_key_pasted_into_the_text_is_refused(world):
    world.edit()
    status, answer = world.publish(world.body(description="token " + "ghp_" + "a1" * 20))
    assert status == 422 and "secret" in answer["error"] and world.remote() == ""


def test_a_secret_in_an_oddly_named_file_is_not_shown(world):
    world.edit('we"ird.txt', "-----BEGIN " + "PRIVATE KEY-----\nhunter2\n")
    view = world.review()
    assert "hunter2" not in view["changes"] and view["publication"]["available"] is False


def test_one_publication_of_a_checkout_at_a_time(world):
    world.edit()
    body = world.body()
    with world.publisher._only_one(world.repo):
        status, answer = world.publish(body)
    assert status == 409 and world.remote() == ""


def test_a_crash_between_the_commit_and_its_record_is_continued(world):
    world.edit()
    world.hook("pre-push", "exit 1\n")
    body = world.body()
    world.publish(body)
    records = next((world.tmp / "records").glob("*.json"))
    found = json.loads(records.read_text())
    for record in found.values():
        record.update(stage="started", commit=None)
    records.write_text(json.dumps(found))
    (world.repo / ".git" / "hooks" / "pre-push").unlink()
    assert world.publish(body)[0] == 201 and git(world.repo, "rev-list", "--count", "HEAD") == "2"


def test_a_continuation_needs_the_same_base_as_was_reviewed(world):
    world.edit()
    world.gh_state(fail_create=True)
    body = world.body()
    world.publish(body)
    git(world.repo, "update-ref", "refs/remotes/origin/main", "HEAD")  # the work reached the default branch meanwhile
    assert world.publish(body)[0] == 409
