"""Durable recovery, across processes, after a lost mobile response."""

import subprocess
import sys
from dataclasses import replace
from uuid import uuid4

import pytest

from herdr_engineering.review_outcomes import Conflict, Outcome


def test_recovery_scope(tmp_path):
    receipt = Outcome(tmp_path, "owner", tmp_path, "session", "pane", str(uuid4()))
    assert receipt.read()["state"] == "unknown"
    assert receipt.begin("restore", {"revision": "abc"}) is None
    assert replace(receipt).read()["state"] == "pending"
    with pytest.raises(Conflict):
        receipt.begin("restore", {"revision": "abc"})
    receipt.finish(201, {"pane_id": "new"})
    assert replace(receipt).read()["result"] == {"pane_id": "new"}
    assert receipt.begin("restore", {"revision": "abc"}) == (201, {"pane_id": "new"})
    for other in [
        replace(receipt, owner="other"),
        replace(receipt, pane="other"),
        replace(receipt, checkout=tmp_path.parent),
        replace(receipt, session="changed"),
    ]:
        assert other.read()["state"] == "unknown"
    with pytest.raises(Conflict):
        receipt.begin("undo", {"revision": "abc"})
    with pytest.raises(Conflict):
        receipt.begin("restore", {"revision": "different"})


def test_crash_after_real_push(tmp_path):
    remote = tmp_path / "origin.git"
    repo = tmp_path / "checkout"
    subprocess.run(["git", "init", "--bare", remote], check=True)
    subprocess.run(["git", "init", "-b", "feat/one", repo], check=True)
    key = str(uuid4())
    child = """import os, sys, subprocess
from pathlib import Path
from herdr_engineering.review_outcomes import Outcome
state, repo, remote = map(Path, sys.argv[1:4])
claim = Outcome(state,"owner",repo,"session","pane",sys.argv[4])
claim.begin("publish",{"revision":"abc"})
subprocess.run(["git","-c","user.name=test","-c","user.email=test@example.invalid","commit","--allow-empty","-m","one"],cwd=repo,check=True)
subprocess.run(["git","push",remote,"HEAD"],cwd=repo,check=True)
print("pushed",flush=True)
sys.stdin.readline()
os._exit(17)
"""
    receipt = Outcome(tmp_path, "owner", repo, "session", "pane", key)
    with subprocess.Popen(
        [sys.executable, "-c", child, tmp_path, repo, remote, key],
        stdout=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdout and process.stdin
        try:
            assert any(line.strip() == "pushed" for line in process.stdout)
            assert receipt.read()["state"] == "pending"
            with pytest.raises(Conflict):
                receipt.begin("publish", {"revision": "abc"})
        finally:
            process.stdin.close()
        assert process.wait(timeout=15) == 17
    assert receipt.read()["state"] == "unknown"
    with pytest.raises(Conflict):
        receipt.begin("publish", {"revision": "abc"})
    assert (
        subprocess.check_output(["git", "rev-list", "--all", "--count"], cwd=remote).strip() == b"1"
    )


@pytest.mark.parametrize(
    "status,state", [(409, "refused"), (500, "unknown"), (502, "unknown"), (503, "unknown")]
)
def test_refused_or_uncertain(tmp_path, status, state):
    receipt = Outcome(tmp_path, "owner", tmp_path, "session", "pane", str(uuid4()))
    receipt.begin("undo", {"operation": "abc"})
    receipt.finish(status, {"error": "reason"})
    assert receipt.read()["state"] == state
    if state == "unknown":
        with pytest.raises(Conflict):
            receipt.begin("undo", {"operation": "abc"})


def test_one_claim_and_no_fingerprint(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    receipt = Outcome(tmp_path, "owner", tmp_path, "session", "pane", str(uuid4()))
    identity = {"request_id": receipt.request_id, "session_key": "session"}
    assert receipt.read() == {**identity, "state": "unknown"}
    barrier = Barrier(8)

    def claim(_):
        barrier.wait()
        try:
            receipt.begin("publish", {"revision": "abc"})
            return True
        except Conflict:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(claim, range(8))) == 1
    assert receipt.read() == {**identity, "state": "pending", "action": "publish"}
    receipt.finish(201, {"number": 9})
    assert receipt.read() == {
        **identity,
        "state": "completed",
        "action": "publish",
        "result": {"number": 9},
    }


def test_cancelled_caller_keeps_lease_until_git_finishes(tmp_path):
    import asyncio

    from herdr_engineering.session_checkpoints import Scope
    from herdr_engineering.terminal_gateway import Gateway
    from tests.test_terminal_gateway import config

    repo = tmp_path / "work"
    subprocess.run(["git", "init", "-b", "feature", repo], check=True)

    async def scenario():
        started, resume = asyncio.Event(), asyncio.Event()
        routes = Gateway(config(tmp_path)).checkpoints
        scope = Scope("owner", "session", {"pane_id": "pane"}, repo)
        identifier = str(uuid4())

        async def commit():
            started.set()
            await resume.wait()
            await asyncio.to_thread(
                subprocess.run,
                [
                    "git",
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "once",
                ],
                cwd=repo,
                check=True,
            )
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo, text=True
            ).strip()
            return 201, {"commit": head}

        async def submit():
            return await routes.tracked(scope, "publish", identifier, {"revision": "abc"}, commit)

        caller = asyncio.create_task(submit())
        await asyncio.wait_for(started.wait(), 5)
        caller.cancel()
        receipt = routes._receipt(scope, identifier)
        assert (await submit())[0] == 409
        assert receipt.read()["state"] == "pending"
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert receipt.read()["state"] == "completed"
        assert (await submit())[0] == 200
        assert (
            subprocess.check_output(["git", "rev-list", "--count", "HEAD"], cwd=repo).strip()
            == b"1"
        )

    asyncio.run(scenario())
