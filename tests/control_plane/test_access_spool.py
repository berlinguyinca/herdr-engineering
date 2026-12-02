"""The lab doors' request spool: one small file per person, bounded, written atomically, read by collab-public."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from herdr_engineering import access_spool
from herdr_engineering.control_plane.collab_access import read_requests

ROOT = Path(__file__).resolve().parents[2]
NOW = 1_800_000_000.0


def _spool(tmp_path: Path) -> Path:
    d = tmp_path / "access" / "requests" / "lab-cp"
    d.mkdir(parents=True)
    return d


def _put(d: Path, user: str, **kw) -> bool:
    args = dict(user=user, email=f"{user}@lab.example", door="lab-cp", share_id="shr-1", invited_by="member:abc", now=NOW)
    args.update(kw)
    return access_spool.spool_request(d, **args)


def test_spool_writes_the_format_collab_public_reads(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    assert _put(d, "alice") is True
    name = hashlib.sha256(b"alice").hexdigest()[:32] + ".json"
    f = d / name
    assert json.loads(f.read_text()) == {"user": "alice", "email": "alice@lab.example", "door": "lab-cp",
                                          "share_id": "shr-1", "invited_by": "member:abc", "at": NOW}
    assert stat.S_IMODE(f.stat().st_mode) == 0o644
    got = read_requests(d.parent.parent)
    assert [(r.user, r.email, r.door, r.share_id, r.invited_by, r.at) for r in got] == [
        ("alice", "alice@lab.example", "lab-cp", "shr-1", "member:abc", NOW)]
    assert [p.name for p in d.iterdir()] == [name]       # no temp file left behind


def test_spool_overwrites_per_user(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    assert _put(d, "alice", share_id="shr-1")
    assert _put(d, "alice", share_id="shr-2", now=NOW + 5)
    files = list(d.glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["share_id"] == "shr-2"


def test_spool_cap(tmp_path: Path, caplog) -> None:
    d = _spool(tmp_path)
    for i in range(3):
        assert _put(d, f"u{i}", cap=3)
    assert _put(d, "u3", cap=3) is False                   # full: refused, never raised
    assert _put(d, "u1", cap=3, share_id="shr-9") is True  # a person already in the spool is only rewritten
    assert len(list(d.glob("*.json"))) == 3
    assert "full" in caplog.text


def test_spool_survives_an_unwritable_directory(tmp_path: Path) -> None:
    assert _put(tmp_path / "missing" / "dir", "alice") is False


def test_overlong_invited_by_is_dropped(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    assert _put(d, "alice", invited_by="x" * 201)
    assert json.loads(next(d.glob("*.json")).read_text())["invited_by"] is None
    assert _put(d, "bob", invited_by=None)
    assert read_requests(d.parent.parent)[1].invited_by is None


def test_prune_spool_removes_old_files_only(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    _put(d, "old")
    _put(d, "new")
    old = d / (hashlib.sha256(b"old").hexdigest()[:32] + ".json")
    os.utime(old, (NOW - 15 * 86400, NOW - 15 * 86400))
    new = d / (hashlib.sha256(b"new").hexdigest()[:32] + ".json")
    os.utime(new, (NOW - 86400, NOW - 86400))
    (d / "note.txt").write_text("x")
    os.utime(d / "note.txt", (NOW - 30 * 86400, NOW - 30 * 86400))
    assert access_spool.prune_spool(d, now=NOW) == 1
    assert sorted(p.name for p in d.iterdir()) == sorted(
        ["note.txt", hashlib.sha256(b"new").hexdigest()[:32] + ".json"])


def test_prune_runs_at_most_once_an_hour(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    old = d / (hashlib.sha256(b"a").hexdigest()[:32] + ".json")
    old.write_text("{}")
    os.utime(old, (NOW - 20 * 86400, NOW - 20 * 86400))
    _put(d, "b", now=NOW + 10)                  # first spool of this directory prunes
    assert not old.exists()
    _put(d, "c", now=NOW + 20)
    stale = d / (hashlib.sha256(b"b").hexdigest()[:32] + ".json")
    os.utime(stale, (NOW - 20 * 86400, NOW - 20 * 86400))
    _put(d, "d", now=NOW + 30)                  # within the hour: no pruning
    assert stale.exists()
    _put(d, "e", now=NOW + 3700)                # past the hour: prunes again
    assert not stale.exists()


def test_spool_copies_identical() -> None:
    a = (ROOT / "herdr_engineering" / "access_spool.py").read_bytes()
    b = (ROOT / "herdr_artifact_host" / "access_spool.py").read_bytes()
    assert a == b
    assert b"herdr_engineering" not in b
