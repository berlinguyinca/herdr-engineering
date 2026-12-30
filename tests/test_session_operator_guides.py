"""Operator-facing instructions follow the workspace and session contracts."""

import re
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "guide",
    [
        "docs/architecture.md",
        "docs/acceptance-matrix.md",
        "docs/ci-and-reviews.md",
        "docs/dashboard-performance-report.md",
        "docs/decision-history.md",
        "docs/contracts/activity-event.md",
        "docs/contracts/ci-event.md",
        "docs/contracts/agent-inspector-event.md",
        "docs/operations/lineage-continuity-runbook.md",
        "docs/operations/projection-checkpoints.md",
        "docs/operations/fabric-scheduler-admission-verification.md",
        "docs/operations/HANDOFF-PI-20261026.md",
        "docs/operations/acceptance-evidence.md",
        "docs/operations/herdr-integration-20261026.md",
        "deploy/control-plane/README.md",
        "deploy/control-plane/compose.yaml",
        "deploy/herdr-pi-recovery-plugin/README.md",
    ],
)
def test_no_retired_catalog_in_operator_guide(guide):
    text = (Path(__file__).resolve().parents[1] / guide).read_text()
    assert not re.search(r"(?<![a-z])missions?(?![a-z])", text, re.I)
