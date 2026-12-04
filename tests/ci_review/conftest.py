"""Shared fixtures of the ci_review tests. The sibling test modules (the stand-in gh, Env, the pipeline-file helpers)
are loaded here once by path: the repo imports tests by file path (`--import-mode=importlib`), so they cannot be
imported by name."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def review_base():
    """test_always_on_review.py: Env, the stand-in gh/claude/codex, REPO."""
    return _load("conftest_test_always_on_review", "test_always_on_review.py")


@pytest.fixture(scope="session")
def pipeline_helpers():
    """test_always_on_review_pipeline.py: set_base_file, on_env, add_status, add_comment."""
    return _load("conftest_test_always_on_review_pipeline", "test_always_on_review_pipeline.py")


@pytest.fixture
def review_env(review_base, tmp_path, monkeypatch):
    return review_base.Env(tmp_path, monkeypatch)
