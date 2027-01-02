"""Publishing a session's work as a draft pull request: real git and a real bare remote; `gh` is a stand-in program on
disk, as in tests/ship (no network, and nothing here was proven against GitHub itself)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from herdr_engineering import session_publication as sp

SESSION = "a" * 64
URL = "https://github.com/o/r.git"

STAND_IN = r"""#!__PY__
import json, os, subprocess, sys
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
elif parts[0] == "compare":
    head = parts[-1].partition("...")[2]
    bare = lambda *a: subprocess.run(["git", "-C", "__BARE__", *a], capture_output=True, text=True)
    if bare("cat-file", "-e", head + "^{commit}").returncode: fail("gh: Not Found (HTTP 404)")
    tip = bare("rev-parse", "refs/heads/" + state["repo"]["default_branch"]).stdout.strip()
    on = bare("merge-base", "--is-ancestor", head, tip).returncode == 0
    out({"status": "identical" if head == tip else "behind" if on else "diverged"})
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
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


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
        script.write_text(
            STAND_IN.replace("__PY__", sys.executable)
            .replace("__STATE__", str(self.state))
            .replace("__LOG__", str(self.log))
            .replace("__BARE__", str(self.bare))
        )
        script.chmod(0o755)
        self.publisher = sp.Publisher(
            (self.repo,), tmp / "records", gh=(str(script),), env=self.env
        )

    def gh_state(self, **changes) -> None:
        state = (
            json.loads(self.state.read_text())
            if self.state.exists()
            else {
                "repo": {
                    "default_branch": "main",
                    "fork": False,
                    "archived": False,
                    "permissions": {"push": True},
                },
                "protected": [],
                "rules": [],
                "prs": [],
            }
        )
        self.state.write_text(json.dumps({**state, **changes}))

    def prs(self) -> list[dict]:
        return json.loads(self.state.read_text())["prs"]

    def writes(self) -> list[list]:
        return (
            [c for c in map(json.loads, self.log.read_text().splitlines()) if c[0] != "GET"]
            if self.log.exists()
            else []
        )

    def edit(self, name: str = "a.txt", text: str = "two\n") -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def review(self) -> dict:
        return self.publisher.review(
            self.repo,
            SESSION,
            {"branch": None, "changes": "", "revision": "old", "session_key": SESSION},
        )

    def body(self, review: dict | None = None, **changes) -> dict:
        review = review or self.review()
        return {
            "mode": "draft",
            "branch": review["branch"],
            "revision": review["revision"],
            "commit_message": review["commit_message"] or "m",
            "title": review["title"] or "t",
            "description": review["description"] or "d",
            **changes,
        }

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
    assert (
        "+unstaged" in view["changes"]
        and "+fresh" in view["changes"]
        and "junk" not in view["changes"]
    )
    states = {f["path"]: f["state"] for f in view["publication"]["files"]}
    assert states == {
        "a.txt": "staged and unstaged",
        "new/notes.txt": "untracked",
        ".gitignore": "untracked",
    }
    assert view["title"] == "Green beans" and "new/notes.txt" in view["description"]
    assert (
        view["revision"] == world.review()["revision"]
        and git(world.repo, "diff", "--cached") == index
    )
    world.edit("new/notes.txt", "other\n")
    assert world.review()["revision"] != view["revision"]


def test_publish_commits_pushes_and_opens_a_draft_once(world):
    world.edit()
    world.edit("new.txt", "fresh\n")
    body = world.body(commit_message="Grow beans", title="Beans", description="Why")
    status, done = world.publish(body)
    assert (
        status == 201
        and done["number"] == 40
        and done["status"] == "draft"
        and done["url"].endswith("/pull/40")
    )
    assert world.remote() == git(world.repo, "rev-parse", "HEAD") == done["commit"]
    assert (
        git(world.repo, "log", "-1", "--format=%s") == "Grow beans"
        and git(world.repo, "status", "--porcelain") == ""
    )
    assert world.prs()[0]["draft"] is True and world.prs()[0]["base"]["ref"] == "main"
    assert world.remote("main") != done["commit"]
    again, repeat = world.publish(body)
    assert again == 200 and repeat["repeated"] is True and repeat["number"] == 40
    assert [c[0] for c in world.writes()] == ["POST"] and git(
        world.repo, "rev-list", "--count", "HEAD"
    ) == "2"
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
    assert (
        git(world.repo, "status", "--porcelain") == before
        and world.remote() == ""
        and world.writes() == []
    )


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
    retry = (
        world.review()
    )  # the app compares these with what it showed before it sends the request again
    assert (retry["revision"], retry["changes"], retry["branch"]) == (
        first["revision"],
        first["changes"],
        first["branch"],
    )
    (world.repo / ".git" / "hooks" / "pre-push").unlink()
    assert world.publish(body)[0] == 201
    assert git(world.repo, "rev-list", "--count", "HEAD") == "2" and len(world.prs()) == 1


def test_a_pull_request_that_fails_is_continued_with_the_app_seeing_the_same_review(world):
    world.edit()
    world.gh_state(fail_create=True)
    first = world.review()
    status, answer = world.publish(world.body(first))
    assert status == 502 and "pushed" in answer["error"] and world.remote() != ""
    assert "new request ID" in answer["error"] and "Send the request again" not in answer["error"]
    world.gh_state(fail_create=False)
    retry = world.review()
    assert (retry["revision"], retry["changes"]) == (first["revision"], first["changes"])
    assert world.publish(world.body(retry, title="Edited"))[0] == 201
    assert [p["title"] for p in world.prs()] == ["Edited"] and git(
        world.repo, "rev-list", "--count", "HEAD"
    ) == "2"


def test_an_existing_draft_is_shown_and_updated(world):
    world.edit()
    world.publish()
    world.edit(text="three\n")
    view = world.review()
    assert (
        view["pull_request"]["status"].startswith("draft #40")
        and "a.txt" in view["pull_request"]["changes"]
    )
    assert view["pull_request"]["comments"] == [
        "rev: please add a test",
        "rev on a.txt: inline note",
    ]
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
        (
            {"repo": {"default_branch": "main", "fork": False, "permissions": {"push": False}}},
            "permission",
        ),
        (
            {"repo": {"default_branch": "dev", "fork": False, "permissions": {"push": True}}},
            "default branch",
        ),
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
    assert (
        status == 422
        and "branch" in answer["error"]
        and git(world.repo, "status", "--porcelain") == "M a.txt"
    )


@pytest.mark.parametrize(
    "name", [".env", "deploy/.env.production", "keys/server.pem", "id_ed25519", "credentials.json"]
)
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
    world.edit(
        "AGENTS.md",
        "\n".join(
            [
                "- never push to `main`, never force-push a branch someone else owns.",
                "- Never push directly to the default branch. Do not push secrets.",
                "- In a repository with `.herdr/pipeline.yaml` at `mode: on`, do it through `herdr-eng ship`.",
                "- Commit or push only when the user asks.",
                "- **Never force-push** (`git push --force` / `git push -f`) to any branch.",
                "- Do not push commits directly to `main`/`master`. Never push implementation work directly to `main`.",
                "- **Never push to or merge into `master` directly.**",
                "- Never rebase a branch that has an open PR or has been shared.",
                "- Do not publish packages by hand. Never publish to the default branch.",
            ]
        ),
    )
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
    assert (
        "detached"
        in world.publish(
            {
                "mode": "draft",
                "branch": "x",
                "revision": "old",
                "commit_message": "m",
                "title": "t",
                "description": "d",
            }
        )[1]["error"]
    )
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
    assert (
        "nothing"
        in world.publish(
            {
                "mode": "draft",
                "branch": "feat/green-beans",
                "revision": world.review()["revision"],
                "commit_message": "m",
                "title": "t",
                "description": "d",
            }
        )[1]["error"]
    )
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
        {"mode": "ready"},
        {"mode": None},
        {"confirmed": False},
        {"confirmed": "yes"},
        {"title": " "},
        {"title": "a\nb"},
        {"commit_message": "x\x00"},
        {"description": 3},
        {"revision": ""},
        {"request_id": "../x"},
        {"force": True},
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
    status, done = world.publish(
        world.body(commit_message="--amend", title="-X DELETE", description="--input x")
    )
    assert status == 201 and git(world.repo, "log", "-1", "--format=%B").strip() == "--amend"
    assert (
        git(world.repo, "rev-list", "--count", "HEAD") == "2"
        and world.prs()[0]["title"] == "-X DELETE"
    )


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
    with world.publisher.alone(world.repo):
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
    git(
        world.repo, "update-ref", "refs/remotes/origin/main", "HEAD"
    )  # the work reached the default branch meanwhile
    assert world.publish(body)[0] == 409


# -- what is pushed was shown or named, nothing like a secret is shown or pushed, nothing of the person's is lost -------
TOKEN = "ghp_" + "A1b2" * 10  # made up, in the shape of a token


def commit(world, name: str, text: str, message: str = "Work") -> str:
    world.edit(name, text)
    git(world.repo, "add", "-A")
    git(world.repo, "commit", "-qm", message)
    return git(world.repo, "rev-parse", "HEAD")


def refused(world, word: str) -> dict:
    """The review and the publication both refuse, nothing like a token is shown, and nothing leaves this computer."""
    view = world.review()
    assert view["publication"]["available"] is False and word in view["publication"]["reason"], (
        view["publication"]
    )
    assert TOKEN not in json.dumps(view)
    status, answer = world.publish(world.body(view, branch=view["branch"] or "x"))
    assert status in (409, 422) and word in answer["error"] and TOKEN not in answer["error"]
    assert world.remote() == "" and world.writes() == []
    return view


def test_a_replace_ref_cannot_hide_a_commit_that_is_pushed(world):
    bad = commit(world, "conf.txt", TOKEN + "\n", "bad")
    git(world.repo, "rm", "-q", "conf.txt")
    commit(world, "b.txt", "b\n", "good")
    main = git(world.repo, "rev-parse", "origin/main")
    clean = git(
        world.repo,
        "commit-tree",
        git(world.repo, "rev-parse", "main^{tree}"),
        "-p",
        main,
        "-m",
        "harmless",
    )
    git(world.repo, "replace", bad, clean)
    refused(world, "conf.txt")


@pytest.mark.parametrize("name, word", [("info/grafts", "graft"), ("shallow", "shallow")])
def test_history_that_cannot_be_seen_completely_is_refused(world, name, word):
    commit(world, "b.txt", "b\n")
    head = git(world.repo, "rev-parse", "HEAD")
    path = world.repo / ".git" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(head + "\n")
    view = world.review()
    assert view["publication"]["available"] is False and word in view["publication"]["reason"]
    assert (
        world.publish(world.body(view, branch="feat/green-beans"))[0] == 422
        and world.remote() == ""
    )


def test_a_base_that_is_not_on_githubs_default_branch_is_refused(world):
    commit(world, "conf.txt", TOKEN + "\n")
    git(world.repo, "rm", "-q", "conf.txt")
    git(world.repo, "commit", "-qm", "rm")
    git(world.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    commit(world, "b.txt", "b\n")
    world.edit("c.txt")
    refused(world, "default branch")


def test_what_somebody_stages_while_a_commit_is_refused_stays_staged(world):
    world.edit()
    world.hook(
        "pre-commit", "unset GIT_INDEX_FILE\necho theirs > theirs.txt\ngit add theirs.txt\nexit 1\n"
    )
    assert world.publish()[0] == 422
    assert "theirs.txt" in git(world.repo, "ls-files").split()


def test_the_hooks_see_the_staged_files_and_the_index_follows_the_commit(world):
    world.edit()
    world.edit("new.txt", "fresh\n")
    world.hook("pre-commit", "git diff --cached --name-only > .git/seen\n")
    assert world.publish()[0] == 201
    assert (world.repo / ".git" / "seen").read_text().split() == ["a.txt", "new.txt"]
    assert git(world.repo, "status", "--porcelain") == ""


def test_another_programs_index_lock_is_left_alone(world):
    world.edit("a.txt", "staged\n")
    git(world.repo, "add", "a.txt")
    lock = world.repo / ".git" / "index.lock"
    index = (world.repo / ".git" / "index").read_bytes()
    body = world.body()
    lock.write_text("theirs")
    assert world.publish(body)[0] == 201
    assert lock.read_text() == "theirs" and (world.repo / ".git" / "index").read_bytes() == index


def test_a_hook_that_times_out_after_the_commit_does_not_undo_the_index(world, monkeypatch):
    world.edit()
    body = world.body()
    world.hook("post-commit", "exec sleep 60\n")
    monkeypatch.setattr(sp, "HOOK_SECONDS", 20)
    status, done = world.publish(body)
    assert (
        status == 201 and done["commit"] == git(world.repo, "rev-parse", "HEAD") == world.remote()
    )
    assert git(world.repo, "status", "--porcelain") == ""


def test_attributes_hide_nothing_from_the_review_or_the_secret_check(world):
    world.edit(".gitattributes", "*.txt -diff\n*.dat binary\n")
    world.edit("plain.txt", "visible words\n")
    world.edit("plain.dat", "more words\n")
    view = world.review()
    assert "+visible words" in view["changes"] and "+more words" in view["changes"]
    world.edit("conf.txt", TOKEN + "\n")
    refused(world, "conf.txt")


def test_a_binary_file_is_named_and_searched(world):
    (world.repo / "blob.bin").write_bytes(b"\x00\x01 hidden words \x00")
    view = world.review()
    assert "hidden words" not in view["changes"] and "blob.bin" in view["changes"]
    assert view["publication"]["files"] == [
        {"path": "blob.bin", "state": "untracked, content not shown"}
    ]
    (world.repo / "blob.bin").write_bytes(b"\x00\x01 " + TOKEN.encode() + b" \x00")
    refused(world, "blob.bin")


@pytest.mark.parametrize(
    "name", ["my notes.txt", "t\tab.txt", "new\nline.txt", "\u00e9 \u00fc.txt", "b/x y "]
)
@pytest.mark.parametrize("committed", [False, True])
def test_any_file_name_is_matched_to_its_content(world, name, committed):
    world.edit(name, TOKEN + "\n")
    if committed:
        git(world.repo, "add", "-A")
        git(world.repo, "commit", "-qm", "x")
    view = world.review()
    assert view["publication"]["available"] is False and "secret" in view["publication"]["reason"]
    assert TOKEN not in view["changes"]


@pytest.mark.parametrize("message", ["Fix " + TOKEN, "Fix\n\nused " + TOKEN + " to test"])
def test_a_token_in_the_message_of_a_commit_is_refused(world, message):
    commit(world, "b.txt", "b\n", message)
    refused(world, "message of commit")


@pytest.mark.parametrize(
    "line", ["++ " + TOKEN, "a\r" + TOKEN, "a\u2028++ b " + TOKEN, "a\x0c" + TOKEN]
)
def test_odd_lines_do_not_hide_a_token(world, line):
    commit(world, "conf.txt", line + "\n")
    refused(world, "conf.txt")


def test_commit_messages_are_shown_whole_and_too_many_commits_are_refused(world, monkeypatch):
    commit(world, "b.txt", "b\n", "Subject\n\nThe body of it")
    assert world.review()["publication"]["commits"] == ["Subject\n\nThe body of it"]
    commit(world, "c.txt", "c\n", "Two")
    monkeypatch.setattr(sp, "MAX_COMMITS", 1)
    view = world.review()
    assert (
        view["publication"]["available"] is False
        and "too many commits" in view["publication"]["reason"]
    )


def test_what_only_earlier_commits_hold_is_named(world):
    commit(world, "gone.txt", "was here\n")
    commit(world, "a.txt", "middle\n")
    git(world.repo, "rm", "-q", "gone.txt")
    git(world.repo, "commit", "-qm", "rm")
    world.edit("a.txt", "end\n")
    states = {f["path"]: f["state"] for f in world.review()["publication"]["files"]}
    assert states == {
        "a.txt": "unstaged, and earlier versions",
        "gone.txt": "only in earlier commits",
    }


def test_a_merge_of_the_default_branch_is_publishable(world):
    commit(world, "b.txt", "b\n")
    git(world.repo, "checkout", "-q", "main")
    commit(world, "theirs.txt", TOKEN + "\n")  # already on GitHub, so nothing of it is pushed here
    git(world.repo, "push", "-q", "origin", "main")
    git(world.repo, "checkout", "-q", "feat/green-beans")
    git(world.repo, "merge", "-q", "--no-edit", "main")
    assert world.publish()[0] == 201


def test_a_submodule_set_to_be_ignored_is_still_seen(world):
    nested = world.repo / "vendor"
    nested.mkdir()
    git(nested, "init", "-q", "-b", "main")
    git(nested, "commit", "-qm", "x", "--allow-empty")
    world.edit(
        ".gitmodules", '[submodule "vendor"]\n path = vendor\n url = ./vendor\n ignore = all\n'
    )
    git(world.repo, "config", "diff.ignoreSubmodules", "all")
    assert "submodule" in world.publish()[1]["error"] and world.remote() == ""


def test_a_private_key_that_was_already_there_is_not_shown_and_a_new_one_is_refused(world):
    key = "-----BEGIN " + "PRIVATE KEY-----\n%s\n-----END " + "PRIVATE KEY-----\n"
    git(world.repo, "checkout", "-q", "main")
    commit(world, "fixture.py", key % "c2VjcmV0b25l" + "x = 1\n")
    git(world.repo, "push", "-q", "origin", "main")
    git(world.repo, "checkout", "-qB", "feat/green-beans")
    world.edit("fixture.py", key % "c2VjcmV0b25l" + "x = 2\n")
    view = world.review()
    assert (
        view["publication"]["available"] is True
        and "c2VjcmV0" not in view["changes"]
        and "fixture.py" in view["changes"]
    )
    assert view["publication"]["files"] == [
        {"path": "fixture.py", "state": "unstaged, content not shown"}
    ]
    world.edit("fixture.py", key % "b3RoZXJrZXk=" + "x = 2\n")
    assert "fixture.py" in refused(world, "secret")["publication"]["reason"]


def test_a_token_in_a_file_name_or_the_branch_is_refused(world):
    world.edit(TOKEN + ".txt", "x\n")
    refused(world, "secret")
    (world.repo / (TOKEN + ".txt")).unlink()
    git(world.repo, "checkout", "-qb", "feat/" + TOKEN)
    world.edit()
    assert (
        world.publish()[0] == 422
        and git(world.bare, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    )


def test_a_large_file_storage_pointer_is_searched_and_named(world):
    def pointer(content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        stored = world.repo / ".git" / "lfs" / "objects" / digest[:2] / digest[2:4] / digest
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_bytes(content)
        return f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(content)}\n"

    world.edit("big.psd", pointer(b"picture"))
    assert world.review()["publication"]["files"] == [
        {"path": "big.psd", "state": "untracked, content not shown"}
    ]
    world.edit("big.psd", pointer(TOKEN.encode()))
    refused(world, "big.psd")


def test_a_commit_with_text_git_does_not_show_is_refused(world):
    tree = git(world.repo, "rev-parse", "HEAD^{tree}")
    head = git(world.repo, "rev-parse", "HEAD")
    raw = f"tree {tree}\nparent {head}\nauthor a <a@x> 1 +0000\ncommitter a <a@x> 1 +0000\nnote hidden\n\nm\n"
    made = subprocess.run(
        ["git", "-C", str(world.repo), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=raw,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    git(world.repo, "update-ref", "HEAD", made)
    world.edit()
    view = world.review()
    assert (
        view["publication"]["available"] is False
        and "does not show" in view["publication"]["reason"]
    )


def draft(world, **changes) -> None:
    """A published draft, then as somebody left it on GitHub, and new work in the checkout."""
    world.edit()
    assert world.publish()[0] == 201
    world.gh_state(prs=[{**world.prs()[0], **changes}])
    world.edit(text="three\n")


def test_a_long_description_is_never_cut(world):
    long = "x" * 30_000 + " end"
    draft(world, body=long)
    view = world.review()
    assert view["description"] == long
    assert world.publish(world.body(view))[0] == 201 and world.prs()[0]["body"] == long


def test_a_description_too_long_to_send_back_is_kept(world):
    long = "y" * 70_000
    draft(world, body=long)
    view = world.review()
    assert len(view["description"]) < 300 and "70000" in view["description"]
    assert world.publish(world.body(view))[0] == 201 and world.prs()[0]["body"] == long


def test_text_edited_on_github_after_the_review_is_not_overwritten(world):
    draft(world)
    view = world.review()
    world.gh_state(prs=[{**world.prs()[0], "body": "edited there", "title": "Their title"}])
    world.review()  # the app reads the review again right before it sends the request
    assert world.publish(world.body(view))[0] == 201  # nothing was changed here, so nothing is sent
    assert (world.prs()[0]["title"], world.prs()[0]["body"]) == ("Their title", "edited there")


def test_changing_text_that_changed_on_github_is_refused_until_it_was_seen(world):
    draft(world)
    view = world.review()
    world.gh_state(prs=[{**world.prs()[0], "body": "edited there"}])
    pushed = world.remote()
    status, answer = world.publish(world.body(view, description="mine"))
    assert status == 409 and "changed" in answer["error"] and world.remote() == pushed
    again = world.review()
    assert again["description"] == "edited there"
    assert (
        world.publish(world.body(again, description="mine"))[0] == 201
        and world.prs()[0]["body"] == "mine"
    )


@pytest.mark.parametrize("number", [40, 41])
def test_a_draft_into_another_branch_or_a_second_ready_one_is_not_pushed_to(world, number):
    draft(world)
    pushed = world.remote()
    other = {**world.prs()[0], "number": number, "base": {"ref": "dev"}}
    world.gh_state(
        prs=[other]
        if number == 40
        else [world.prs()[0], {**other, "number": 39, "base": {"ref": "main"}, "draft": False}]
    )
    status, answer = world.publish()
    assert status == 422 and "pull request" in answer["error"] and world.remote() == pushed


def test_a_strangers_commit_is_not_taken_for_the_unfinished_one(world):
    world.edit()
    world.hook("pre-push", "exit 1\n")
    body = world.body()
    world.publish(body)
    records = next((world.tmp / "records").glob("[0-9a-f]*[0-9a-f].json"))
    found = json.loads(records.read_text())
    for record in found.values():
        record.update(stage="started", commit=None)
    records.write_text(json.dumps(found))
    git(world.repo, "commit", "-q", "--amend", "-m", "something else")
    (world.repo / ".git" / "hooks" / "pre-push").unlink()
    assert world.publish(body)[0] == 409 and world.remote() == ""


def lfs_object(world, content: bytes) -> str:
    """``content`` stored as Git LFS would, and the pointer to it."""
    digest = hashlib.sha256(content).hexdigest()
    stored = world.repo / ".git" / "lfs" / "objects" / digest[:2] / digest[2:4] / digest
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(content)
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(content)}\n"


def test_a_file_that_only_starts_like_a_large_file_pointer_is_searched_itself(world):
    world.edit("config.py", lfs_object(world, b"harmless\n") + f"TOKEN = '{TOKEN}'\n")
    refused(world, "config.py")


def test_a_pointer_that_git_lfs_might_read_loosely_has_its_object_searched(world):
    world.edit("big.psd", "\n" + lfs_object(world, TOKEN.encode()).replace("\n", "\r\n"))
    refused(world, "big.psd")


@pytest.mark.parametrize(
    "was",
    [
        b"-----BEGIN "
        + b"RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA0000\n-----END "
        + b"RSA PRIVATE KEY-----\n",
        b"\0\1\2",
    ],
)
def test_leaving_a_path_out_leaves_nothing_under_it_out(world, was):
    git(world.repo, "checkout", "-q", "main")
    (world.repo / "fixtures").write_bytes(was)
    git(world.repo, "add", "-A")
    git(world.repo, "commit", "-qm", "fixtures")
    git(world.repo, "push", "-q", "origin", "main")
    git(world.repo, "checkout", "-qB", "feat/green-beans")
    (world.repo / "fixtures").unlink()
    world.edit("fixtures/payload.sh", "echo visible payload\n")
    world.edit(".gitattributes", "fixtures/** -diff\n")
    view = world.review()
    assert "+echo visible payload" in view["changes"]
    assert "diff --git a/fixtures b/fixtures\nContent not shown" in view["changes"]


def flip(world, change: str) -> str:
    """A hook script that changes what the gh stand-in answers, as a person on GitHub would meanwhile."""
    return (
        f"{sys.executable} - <<'P'\nimport json\np = {str(world.state)!r}\ns = json.load(open(p))\n{change}\n"
        "json.dump(s, open(p, 'w'))\nP\n"
    )


@pytest.mark.parametrize(
    "change, word",
    [
        ("s['prs'][0]['draft'] = False", "ready"),
        ("s['prs'][0]['auto_merge'] = {'x': 1}", "merge"),
        ("s['protected'] = ['feat/green-beans']", "protected"),
    ],
)
def test_what_changes_on_github_while_the_commit_hooks_run_stops_the_push(world, change, word):
    draft(world)
    pushed = world.remote()
    world.hook("pre-commit", flip(world, change))
    status, answer = world.publish()
    assert (
        status == 422
        and word in answer["error"]
        and "not pushed" in answer["error"]
        and world.remote() == pushed
    )


def test_every_failure_after_the_push_says_that_it_was_pushed(world):
    draft(world)
    pushed = world.remote()
    world.hook("pre-push", flip(world, "s['prs'][0]['draft'] = False"))
    body = world.body()
    status, answer = world.publish(body)
    assert (
        status == 422
        and answer["error"].startswith("The branch was pushed")
        and world.remote() != pushed
    )
    status, answer = world.publish(
        body
    )  # sent again, it is refused before the push, and says the same
    assert status == 422 and answer["error"].startswith("The branch was pushed")


def test_a_push_that_ran_out_of_time_after_origin_took_it_says_so(world, monkeypatch):
    world.edit()
    body = world.body()
    hook = world.bare / "hooks" / "post-receive"
    hook.write_text("#!/bin/sh\nexec sleep 60\n")
    hook.chmod(0o755)
    monkeypatch.setattr(sp, "HOOK_SECONDS", 20)
    status, answer = world.publish(body)
    assert world.remote() != "" and (status == 201 or "was pushed" in answer["error"])


def test_names_that_only_the_default_branch_brought_do_not_refuse_a_merge(world):
    commit(world, "b.txt", "b\n")
    for number in (
        "1",
        "2",
    ):  # merged twice, so that an earlier merge brought what the base no longer has
        git(world.repo, "checkout", "-q", "main")
        commit(world, ".npmrc", f"engine-strict={number}\n")
        commit(world, "certs/ca.pem", f"certificate {number}\n")
        git(world.repo, "push", "-q", "origin", "main")
        git(world.repo, "checkout", "-q", "feat/green-beans")
        git(world.repo, "merge", "-q", "--no-edit", "main")
    assert world.publish()[0] == 201


@pytest.mark.parametrize(
    "text",
    [
        "Never push without running the tests first.",
        "Do not push broken code.",
        "Never send push notifications from tests.",
        "Don't push a red branch; run CI locally.",
        "Do not push if the tests fail.",
        "Never push untested or unformatted code.",
        "Never send a push-notification twice.",
        "Do not push before CI is green.",
    ],
)
def test_rules_about_how_to_push_do_not_refuse(text):
    sp._written_rules("AGENTS.md", f"# Rules\n- {text}\n")


@pytest.mark.parametrize(
    "text",
    [
        "Never push.",
        "Agents must not run git push.",
        "Pushing is not allowed.",
        "Do not push from this machine.",
        "Never push without running the tests first, and never push from here.",
        "Do not push the work branch.",
        "Do not push without the maintainer's explicit approval.",
        "Never push without being told to.",
        "Never push without a sign-off from the security team.",
        "Do not push without my OK.",
        "Never push before the owner has seen the checks.",
        "Never push without passing tests and getting approval.",
        "Never push, whatever the tests say.",
        "Do not push when working here.",
    ],
)
def test_rules_that_ban_publishing_still_refuse(text):
    with pytest.raises(sp.Refused):
        sp._written_rules("AGENTS.md", f"# Rules\n- {text}\n")


@pytest.mark.parametrize(
    "hostile",
    [
        "x\n" + "\n" * 400_000 + "x",
        "x\n" + " \n" * 200_000 + "x",
        "never " * 66_000,
        "never" + " " * 400_000,
        "never push " + " " * 400_000,
        "do not push" + " a" * 200_000,
        "no push" * 50_000,
        ". " * 200_000,
    ],
)
def test_reading_hostile_rules_takes_linear_time(hostile):
    started = time.process_time()
    with contextlib.suppress(sp.Refused):
        sp._written_rules("AGENTS.md", hostile)
    assert time.process_time() - started < 3


# Header-only parser stress cases. These never contain a key body.
_PEM_HEADER = b"-----BEGIN " + b"PRIVATE KEY-----"


@pytest.mark.parametrize(
    "hostile",
    [
        _PEM_HEADER + b" " * 4_000_000 + b"!",
        _PEM_HEADER + b"\n" + b"A" * 4_000_000 + b"!",
        (_PEM_HEADER + b"\n") * 100_000,
        b"-----BEGIN " + b"A " * 1_000_000,
        b"-" * 4_000_000,
        b"xoxb-" * 800_000,
        b"ghp_" + b"a" * 4_000_000 + b"_",
    ],
)
def test_searching_hostile_content_takes_linear_time(hostile):
    started = time.process_time()
    sp._found(hostile)
    assert time.process_time() - started < 5


def test_a_hostile_file_name_takes_linear_time():
    started = time.process_time()
    assert not sp._secret_path("serviceaccount" * 20_000)
    assert sp._secret_path("a/" + "x" * 100_000 + "-service_account.json")
    assert time.process_time() - started < 2


def test_a_branch_switched_during_the_checks_gets_no_commit(world):
    world.edit()
    body = world.body()
    checks = world.publisher._remote_checks

    def meanwhile(snap):
        found = checks(snap)
        git(
            world.repo, "checkout", "-q", "main"
        )  # the real program, at the moment an agent could run it
        return found

    world.publisher._remote_checks = meanwhile
    main = git(world.repo, "rev-parse", "main")
    status, answer = world.publish(body)
    assert (
        status == 409
        and "branch" in answer["error"]
        and git(world.repo, "rev-parse", "main") == main
    )
    assert world.remote() == ""


@pytest.mark.parametrize("hook", ["pre-commit", "pre-push"])
def test_what_a_hook_prints_is_answered_without_secrets(world, hook):
    world.edit()
    body = world.body()
    world.hook(hook, f"echo {TOKEN} >&2\nexit 1\n")
    status, answer = world.publish(body)
    assert (
        status in (422, 502) and "<secret>" in answer["error"] and "A1b2A1b2" not in answer["error"]
    )


def test_a_rules_file_linked_out_of_the_checkout_is_not_read(world):
    (world.tmp / "outside.md").write_text("Never push. A private sentence.\n")
    (world.repo / "AGENTS.md").symlink_to(world.tmp / "outside.md")
    world.edit()
    view = world.review()
    assert "private sentence" not in json.dumps(view) and view["publication"]["available"] is True


@pytest.mark.parametrize("field", ["commit_message", "title", "description", "branch"])
def test_a_lone_surrogate_is_a_bad_request(world, field):
    world.edit()
    assert world.publish(world.body(**{field: "x\ud800y"}))[0] == 400 and world.remote() == ""


def test_an_agent_behind_a_linked_root_counts_as_at_work(world):
    link = world.tmp / "link"
    link.symlink_to(world.repo)
    world.publisher.roots = (link,)
    panes = [
        {"pane_id": "other", "agent": "claude", "agent_status": "working", "cwd": str(world.repo)}
    ]
    assert world.publisher.busy(panes, "mine", str(world.repo)) is True


def test_an_envrc_file_is_a_secret(world):
    world.edit(".envrc", "export X=1\n")
    refused(world, ".envrc")


def test_an_index_left_behind_by_a_stopped_gateway_is_brought_up_when_continued(world):
    world.edit()
    body = world.body()
    index = world.repo / ".git" / "index"
    before = index.read_bytes()
    world.hook("pre-push", "exit 1\n")
    world.publish(body)
    index.write_bytes(
        before
    )  # as it is when the gateway is killed between the commit and replacing the index
    (world.repo / ".git" / "hooks" / "pre-push").unlink()
    assert world.publish(body)[0] == 201 and git(world.repo, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    "path",
    [
        "secrets/prod.yaml",
        "deploy/.Secrets/api",
        "a/SECRETS/x/values.JSON",
        "secrets/db.properties",
    ],
)
def test_data_in_a_secrets_folder_is_a_secret(path):
    assert sp._secret_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/secrets/manager.py",
        "internal/secrets/store.go",
        "secrets/README.md",
        "secrets/prod.example.yaml",
        "secrets/values.yaml.template",
        "mysecrets/prod.yaml",
        "docs/secrets.md",
    ],
)
def test_code_and_examples_in_a_secrets_folder_are_not(path):
    assert not sp._secret_path(path)


@pytest.mark.parametrize(
    "rule",
    [
        "Push only with explicit approval from the repository owner.",
        "Maintainer sign-off is required before publishing a branch.",
        "Ask the project lead before opening any draft PR.",
        "PRs need prior permission.",
        "Never push unless the user has approved it.",
    ],
)
def test_ambiguous_approval_requires_manual_publication(rule):
    with pytest.raises(sp.Refused):
        sp._written_rules("AGENTS.md", rule)


def test_commit_hook_editing_checkout_stops_the_push(world):
    world.edit()
    world.hook("post-commit", "echo changed > a.txt\n")
    status, _ = world.publish()
    assert status == 409 and world.remote() == ""
    assert (world.repo / "a.txt").read_text() == "changed\n"


def test_commit_hook_cannot_replace_confirmed_commit_message(world):
    world.edit()
    world.hook("commit-msg", 'echo "Changed after confirmation" > "$1"\n')
    status, answer = world.publish()
    assert status == 409 and "not pushed" in answer["error"]
    assert world.remote() == ""


def test_unfinished_publication_stays_bound_to_the_original_pane(world):
    world.edit()
    world.hook("pre-push", "exit 1\n")
    body = world.body(request_id="first-request")
    assert world.publish(body, actor=("owner", "pane-a"))[0] == 502
    head = git(world.repo, "rev-parse", "HEAD")
    (world.repo / ".git/hooks/pre-push").unlink()
    for who in (("owner", "pane-b"), ("other", "pane-a")):
        status, answer = world.publish({**body, "request_id": "new-request"}, actor=who)
        assert status == 409 and "original pane" in answer["error"]
        assert world.remote() == "" and not world.writes()
    assert world.publish({**body, "request_id": "new-request"}, actor=("owner", "pane-a"))[0] == 201
    assert git(world.repo, "rev-parse", "HEAD") == world.remote() == head
