"""Exercise a real local Git push while the fetch URL is unavailable."""

import subprocess

import pytest

from herdr_engineering.session_publication import Publisher, Refused


@pytest.mark.parametrize("reachable", [True, False])
def test_unreadable_origin_after_push(tmp_path, reachable):
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin.git"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q", "-b", "work")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "start",
    )
    git("init", "--bare", "-q", str(origin))
    git("remote", "add", "origin", str(tmp_path / "missing"))
    git("update-ref", "refs/remotes/origin/base", "HEAD")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/base")
    if reachable:
        git("remote", "set-url", "--push", "origin", str(origin))
    publisher = Publisher((repo,), tmp_path / "records")
    snap = publisher.snapshot(repo)
    record = {"stage": "committed", "commit": snap.head}
    with publisher.alone(repo), pytest.raises(Refused) as error:
        publisher._push(snap, snap.head, {}, "request", record)
    stored = publisher._records(repo)["request"]
    if reachable:
        assert git("--git-dir", str(origin), "rev-parse", "work") == snap.head
        assert stored["pushed"] is True
    else:
        assert stored["push_uncertain"] is True
        assert "may have been pushed" in str(error.value)
