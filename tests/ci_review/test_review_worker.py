"""deploy/ci-review/review-worker.py: the two properties that hold without a coordinator.

The coordinator (always-on-review.py, with ai-review.py) was removed with the polling services (#1093), and the tests
that drove the worker through it (the gate, the git mirror, the Slurm job) went with it. What is left here needs only
the worker file and the reviewer argv `herdr-eng ship` uses.
"""
from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path

from herdr_engineering.ship import reviewer

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "deploy/ci-review/review-worker.py"


def load_worker():
    spec = importlib.util.spec_from_file_location("review_worker", WORKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_worker_parses_as_python_3_9():
    ast.parse(WORKER.read_text(), feature_version=(3, 9))     # the system python3 on whiteale is 3.9


def test_worker_builds_exactly_the_read_only_claude_command_line():
    w = load_worker()
    schema = json.dumps(reviewer.VERDICT_SCHEMA, separators=(",", ":"))
    assert w.claude_argv("/opt/claude", "opus", schema, "SYSTEM", 40) == \
        reviewer.claude_argv("/opt/claude", [], "opus", "SYSTEM", 40)
