"""Keep stale navigation and retired screenshots out of the design gallery."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[1] / "docs"


def test_legacy_gallery_and_notes_do_not_link_retired_routes():
    for folder in ("design", "archive", "evidence"):
        for path in (ROOT / folder).rglob("*"):
            assert not re.search(r"(?<![A-Za-z])missions?(?![A-Za-z])", path.name, re.I)
            if path.suffix in {".md", ".txt", ".html"}:
                assert not re.search(
                    r"(?<![A-Za-z])missions?(?![A-Za-z])", path.read_text(), re.I
                ), path


def test_gallery_navigation_and_images_resolve():
    gallery = ROOT / "design/dashboard-refresh"
    page = (gallery / "index.html").read_text()
    for anchor in re.findall(r'href="#([^"]+)"', page):
        assert f'id="{anchor}"' in page
    for src in re.findall(r'<img [^>]*src="([^"]+)"', page):
        assert (gallery / src).is_file()
