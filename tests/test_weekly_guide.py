"""Check that the weekly guide points to maintained files and routes."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/specs/herdr-work-command-center-wc001"


def _links(page):
    return re.findall(r"\]\(([^)#]+)\)", (GUIDE / page).read_text())


def test_weekly_guide_points_to_current_routes_and_implementation():
    guide = (GUIDE / "OPERATOR.md").read_text()
    app = (ROOT / "packages/app.js").read_text()
    for route in ("/overview", "/herd", "/herd/session/:id"):
        assert f"`{route}`" in guide and f"'{route}'" in app
    assert any("overview-view.js" in link for link in _links("OPERATOR.md"))


@pytest.mark.parametrize("page", ["README.md", "OPERATOR.md"])
def test_every_relative_link_names_a_file(page):
    links = [link for link in _links(page) if "://" not in link]
    assert links and [link for link in links if not (GUIDE / link).is_file()] == []
