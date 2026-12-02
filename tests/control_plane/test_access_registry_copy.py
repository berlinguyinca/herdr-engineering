"""The artifact host image copies only herdr_artifact_host/, so its reader is a byte-identical copy."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_copies_identical():
    a = (ROOT / "herdr_engineering" / "access_registry.py").read_bytes()
    b = (ROOT / "herdr_artifact_host" / "access_registry.py").read_bytes()
    assert a == b
