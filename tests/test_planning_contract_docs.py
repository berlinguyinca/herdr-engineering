"""The operator entry points must agree on the identifiers used by native clients."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("file", ["README.md", "START_HERE.md", "MASTER_SPEC.md"])
def test_planning_identity_contract_is_linked_from_entry_points(file):
    document = (ROOT / file).read_text()
    assert "(docs/contracts/project-planning.md)" in document
    contract = (ROOT / "docs/contracts/project-planning.md").read_text()
    for key in ("tenant_id", "project_id", "milestone_id", "session_id"):
        assert f"`{key}`" in contract
    assert "workspace closure" in contract.lower()
