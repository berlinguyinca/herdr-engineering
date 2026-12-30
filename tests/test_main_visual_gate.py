"""Exercise actual Woodpecker responses and the deployment ordering contract."""

import json
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTROL = ROOT / "deploy/control-plane"
CHECK = CONTROL / "main_visual_gate.py"


def evidence(number):
    # Recorded from the public pipeline detail API, reduced to fields used by this gate.
    return json.loads((ROOT / f"tests/fixtures/main_visual/{number}.json").read_text())


@pytest.mark.parametrize("number,ok", [(522, True), (335, True), (217, False), (523, False)])
def test_require_successful_main_push_visual_step(number, ok):
    module = runpy.run_path(str(CHECK))
    row = evidence(number)
    assert module["passed"](row, row["commit"], number) is ok
    assert not module["passed"](row, evidence(217)["commit"], number)
    assert not module["passed"](row, row["commit"], number + 1)


@pytest.mark.parametrize("state", ["failure", "pending", "killed", "error", "skipped", None])
def test_only_success_supports_deployment(state):
    assert not runpy.run_path(str(CHECK))["successful"](state)


def test_visual_check_precedes_candidate_worktree_and_service_changes():
    deploy = (CONTROL / "deploy.sh").read_text()
    check = deploy.index('"$HERE/main_visual_gate.py"')
    assert deploy.index('FULL="$(git') < check < deploy.index("worktree add -q --detach")
    assert check < deploy.index("docker build -q")


def test_current_status_identifies_the_same_pipeline_and_refuses_another_commit():
    status = evidence("status")
    parse = runpy.run_path(str(CHECK))["pipeline_number"]
    assert parse(status, evidence(522)["commit"]) == 522
    with pytest.raises(ValueError):
        parse(status, evidence(335)["commit"])


def test_pinned_tip_detected_independently_of_local_tracking_refs(tmp_path, monkeypatch):
    import subprocess

    from tests.deploy_visual_source import published_main

    needs = runpy.run_path(str(CHECK))["needs_verification"]
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    published_main(tmp_path, ROOT, "HEAD")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert needs(tip, tip)
    assert needs(tip, "HEAD")
    published_main(tmp_path, ROOT, "HEAD^")
    assert not needs(tip, tip)
    for ref in ("main", "origin/main", "refs/heads/main", "refs/remotes/origin/main"):
        assert needs(tip, ref)


def test_unrelated_checkout_cannot_change_the_source_of_main(tmp_path, monkeypatch):
    import subprocess

    from tests.deploy_visual_source import URL, published_main

    needs = runpy.run_path(str(CHECK))["needs_verification"]
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    published_main(tmp_path, ROOT, "HEAD")
    other = tmp_path / "other"
    other.mkdir()
    published_main(other, ROOT, "HEAD^")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(other)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "config", f"url.{other}/upstream.git.insteadOf", URL], check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(other / ".gitconfig"))
    assert needs(tip, tip)
