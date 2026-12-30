"""Check that the weekly guide points to maintained files and routes."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/specs/herdr-work-command-center-wc001"


def test_weekly_guide_points_to_current_routes_and_implementation():
    guide = (GUIDE / "OPERATOR.md").read_text()
    app = (ROOT / "packages/app.js").read_text()
    for route in ("/overview", "/herd", "/herd/session/:id"):
        assert f"`{route}`" in guide and f"'{route}'" in app
    links = re.findall(r"\]\(([^)#]+)\)", guide)
    assert any("overview-view.js" in link for link in links)
    assert all((GUIDE / link).is_file() for link in links if "://" not in link)
