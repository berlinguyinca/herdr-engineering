"""Status history and reviewer names for local and published reviews."""

import importlib.util
import sys
from datetime import UTC
from pathlib import Path

from herdr_engineering.ship import command
from herdr_engineering.ship.local_result import LOCAL_CONTEXT


def test_latest_local_review_controls_revocation():
    success = {"state": "success", "context": LOCAL_CONTEXT}
    failure = {"state": "failure", "context": LOCAL_CONTEXT}
    unrelated = {"state": "success", "context": "ci"}
    assert command._published_success([unrelated, success, failure])
    assert not command._published_success([unrelated, failure, success])
    assert command._needs_block_status([failure])
    assert command._needs_block_status([success])
    assert not command._needs_block_status([unrelated])
    assert not command._published_success([unrelated])


def test_checked_comment_names_codex():
    source = Path(__file__).resolve().parents[2] / "deploy/ci-review/always-on-review.py"
    spec = importlib.util.spec_from_file_location("review_names", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    decision = module.Decision("success", "ok", (), (), (), (), "gpt-codex", None)
    body = module.checked_comment_text(
        "a" * 40, decision, {"reviewers": [], "candidates": []}, [], [], []
    )
    assert "gpt-codex-checked" in body
    assert "Opus" not in body
    from dataclasses import replace

    candidate = {
        "file": "test.py",
        "line": 1,
        "severity": "low",
        "title": "check",
        "explanation": "detail",
        "found_by": ["tier1"],
        "id": "T1",
    }
    body = module.checked_comment_text(
        "b" * 40,
        replace(decision, label="opus+codex"),
        {"reviewers": [], "candidates": []},
        [(candidate, "first")],
        [({**candidate, "id": "T2"}, "second")],
        [],
        checked_by={"T1": "opus", "T2": "codex"},
    )
    assert "Confirmed by opus (1)" in body
    assert "Rejected by codex (1)" in body


def test_fresh_review_may_only_supersede_preexisting_failure():
    from datetime import datetime

    started = datetime(2026, 12, 20, 18, 30, microsecond=123, tzinfo=UTC)
    assert command.failure_predates({"created_at": "2026-12-20T18:29:59Z"}, started)
    assert not command.failure_predates({"created_at": "2026-12-20T18:30:00Z"}, started)
    assert not command.failure_predates({"created_at": "2026-12-20T18:30:01Z"}, started)
    assert not command.failure_predates({}, started)
    assert not command.failure_predates({"created_at": "bad"}, started)


def test_publication_race_detects_newer_block_even_under_success():
    old = {"id": 99, "context": LOCAL_CONTEXT, "state": "failure"}
    new = dict(old, id=100)
    approved = dict(old, id=101, state="success")
    assert command.concurrent_block([old], [approved, new, old])
    assert not command.concurrent_block([old], [approved, old])
    assert command.concurrent_block([], [new, approved])


def test_publication_error_cannot_hide_a_block():
    import pytest

    history = [{"context": LOCAL_CONTEXT, "state": state} for state in ("error", "success", "failure")]
    with pytest.raises(command.ReviewRevoked):
        command.check_review_history(history, cached=True, started=None)
