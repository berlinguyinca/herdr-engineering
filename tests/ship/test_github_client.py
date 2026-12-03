"""GhClient against a stand-in `gh` script on disk (the injected command prefix): it keeps a small GitHub state in
a JSON file and logs every call's argv and stdin. No network."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from herdr_engineering.ship.github import GhClient, GhError
from herdr_engineering.ship.local_result import LocalResult, format_block, parse_block
from tests.ship.shiphelp import STAND_IN

REPO = "acme/widget"
SHA = "ab" * 20
SHA2 = "cd" * 20



@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    script = tmp_path / "gh"
    script.write_text(STAND_IN.replace("__PY__", sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"login": "dev", "statuses": {}, "prs": [], "comments": []}))
    log = tmp_path / "log.jsonl"
    monkeypatch.setenv("STAND_IN_STATE", str(state))
    monkeypatch.setenv("STAND_IN_LOG", str(log))

    class H:
        client = GhClient(REPO, gh=(str(script),))

        def state(self) -> dict:
            return json.loads(state.read_text())

        def calls(self) -> list[dict]:
            return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    return H()


def test_login_is_the_gh_user(stand_in):
    assert stand_in.client.login() == "dev"
    assert stand_in.calls()[0]["argv"] == ["api", "user"]


def test_post_status_and_read_back_with_creator(stand_in):
    stand_in.client.post_status(SHA, "Opus local review", "success", "approved")
    sts = stand_in.client.statuses(SHA)
    assert [(s["context"], s["state"], s["creator"]["login"]) for s in sts] == [
        ("Opus local review", "success", "dev")
    ]
    post = next(c for c in stand_in.calls() if "POST" in c["argv"])
    assert post["argv"][:4] == ["api", "-X", "POST", f"repos/{REPO}/statuses/{SHA}"]
    assert json.loads(post["stdin"]) == {
        "state": "success",
        "context": "Opus local review",
        "description": "approved",
    }


def test_status_description_is_capped_at_githubs_limit(stand_in):
    stand_in.client.post_status(SHA, "c", "failure", "x" * 500)
    assert len(stand_in.state()["statuses"][SHA][0]["description"]) == 140


def test_open_or_update_pr_creates_then_updates_the_same_pr(stand_in):
    n = stand_in.client.open_or_update_pr("feat/x", "main", "T1", "B1")
    again = stand_in.client.open_or_update_pr("feat/x", "main", "T2", "B2")
    assert again == n
    prs = stand_in.state()["prs"]
    assert len(prs) == 1 and (prs[0]["title"], prs[0]["body"]) == ("T2", "B2")
    other = stand_in.client.open_or_update_pr("feat/y", "main", "T", "B")
    assert other != n


def test_an_existing_pr_keeps_its_base_unless_one_was_named(stand_in):
    n = stand_in.client.open_or_update_pr("feat/x", "main", "T1", "B1")
    stand_in.client.open_or_update_pr("feat/x", "develop", "T2", "B2")
    assert stand_in.state()["prs"][0]["base"] == {"ref": "main"}
    assert stand_in.client.open_or_update_pr("feat/x", "develop", "T3", "B3", set_base=True) == n
    assert stand_in.state()["prs"][0]["base"] == {"ref": "develop"}


def test_report_comment_is_updated_for_the_same_sha_and_added_for_a_new_one(stand_in):
    r1 = LocalResult(SHA, "changes_requested", "opus", 1)
    r2 = LocalResult(SHA, "approved", "opus", 2)
    r3 = LocalResult(SHA2, "approved", "opus", 1)
    stand_in.client.post_report_comment(7, r1, "first report")
    stand_in.client.post_report_comment(7, r2, "second report")
    cs = stand_in.client.comments(7)
    assert len(cs) == 1 and cs[0]["user"]["login"] == "dev"
    assert cs[0]["body"].startswith(format_block(r2) + "\n") and "second report" in cs[0]["body"]
    assert parse_block(cs[0]["body"]) == r2
    stand_in.client.post_report_comment(7, r3, "third")
    assert [parse_block(c["body"]).head_sha for c in stand_in.client.comments(7)] == [SHA, SHA2]


def test_a_comment_by_someone_else_is_never_updated(stand_in):
    r = LocalResult(SHA, "approved", "opus", 1)
    st = stand_in.state()
    st["comments"].append(
        {"id": 5, "issue": 7, "body": format_block(r) + "\nforged", "user": {"login": "mallory"}}
    )
    Path(__import__("os").environ["STAND_IN_STATE"]).write_text(json.dumps(st))
    stand_in.client.post_report_comment(7, r, "mine")
    cs = stand_in.state()["comments"]
    assert len(cs) == 2 and cs[0]["body"].endswith("forged") and cs[1]["user"]["login"] == "dev"


def test_oversized_report_is_truncated_under_githubs_comment_limit(stand_in):
    r = LocalResult(SHA, "approved", "opus", 1)
    stand_in.client.post_report_comment(7, r, "y" * 200_000)
    body = stand_in.state()["comments"][0]["body"]
    assert len(body) < 65_536 and parse_block(body) == r


def test_a_failing_gh_raises_gh_error(stand_in, monkeypatch):
    monkeypatch.setenv("STAND_IN_FAIL", "user")
    with pytest.raises(GhError, match="refused"):
        stand_in.client.login()


def test_two_own_matching_comments_the_newest_is_updated(stand_in):
    r = LocalResult(SHA, "approved", "opus", 1)
    st = stand_in.state()
    for i in (5, 6):
        st["comments"].append(
            {"id": i, "issue": 7, "body": format_block(r) + f"\nold {i}", "user": {"login": "dev"}}
        )
    Path(os.environ["STAND_IN_STATE"]).write_text(json.dumps(st))
    stand_in.client.post_report_comment(7, LocalResult(SHA, "approved", "opus", 2), "new")
    cs = stand_in.state()["comments"]
    assert len(cs) == 2 and "old 5" in cs[0]["body"] and "new" in cs[1]["body"]


def test_an_empty_answer_to_pr_creation_raises_a_clear_error(stand_in, monkeypatch):
    monkeypatch.setenv("STAND_IN_EMPTY_POST", "1")
    with pytest.raises(GhError, match="no number"):
        stand_in.client.open_or_update_pr("feat/x", "main", "T", "B")


def test_comments_and_statuses_span_pages(stand_in):
    st = stand_in.state()
    st["comments"] = [
        {"id": i, "issue": 7, "body": f"c{i}", "user": {"login": "x"}} for i in range(130)
    ]
    st["statuses"][SHA] = [
        {"context": f"s{i}", "state": "success", "creator": {"login": "x"}} for i in range(130)
    ]
    Path(os.environ["STAND_IN_STATE"]).write_text(json.dumps(st))
    assert [c["id"] for c in stand_in.client.comments(7)] == list(range(130))
    assert len(stand_in.client.statuses(SHA)) == 130


def test_stand_in_combined_status_has_no_creator_and_the_list_endpoint_has(stand_in):
    """The stand-in mirrors the real shapes: GitHub's combined `commits/{sha}/status` items carry no `creator`, only
    the list endpoint `commits/{sha}/statuses` does. A reader on the combined endpoint can never see who posted."""
    stand_in.client.post_status(SHA, "Opus local review", "success", "approved")
    combined = stand_in.client.api.json(["api", f"repos/{REPO}/commits/{SHA}/status"])
    assert combined["statuses"] and all("creator" not in s for s in combined["statuses"])
    listed = stand_in.client.api.json(["api", f"repos/{REPO}/commits/{SHA}/statuses"])
    assert listed[0]["creator"]["login"] == "dev"
