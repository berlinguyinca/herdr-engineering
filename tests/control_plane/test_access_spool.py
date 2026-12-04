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
    assert stat.S_IMODE(f.stat().st_mode) == 0o640       # holds a verified email: not world-readable
    got = read_requests(d.parent.parent)
    assert [(r.user, r.email, r.door, r.share_id, r.invited_by, r.at) for r in got] == [
        ("alice", "alice@lab.example", "lab-cp", "shr-1", "member:abc", NOW)]
    assert [p.name for p in d.iterdir()] == [name]       # no temp file left behind


def test_a_group_shared_spool_gets_group_and_other_readable_files(tmp_path: Path) -> None:
    """lab-host: the door's uid owns the file, collab-public is neither that uid nor (necessarily) in its group, and
    the setgid 2770 directory is what keeps everyone else out."""
    d = _spool(tmp_path)
    os.chown(d, -1, os.getgid())          # the kernel drops setgid on a directory of a group we are not in
    os.chmod(d, 0o2770)
    assert _put(d, "alice") is True
    [f] = d.iterdir()
    assert stat.S_IMODE(f.stat().st_mode) == 0o644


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


def test_overlong_fields_are_clamped_so_ingest_still_accepts_them(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    assert _put(d, "alice", invited_by="x" * 500, share_id="s" * 500, email="e" * 400)
    doc = json.loads(next(d.glob("*.json")).read_text())
    assert (len(doc["invited_by"]), len(doc["share_id"]), len(doc["email"])) == (200, 200, 254)
    assert _put(d, "bob", invited_by="x" * 500, share_id="s" * 500)
    [req] = [r for r in read_requests(d.parent.parent) if r.user == "bob"]
    assert req.invited_by == "x" * 200 and req.share_id == "s" * 200      # ingest keeps it (it drops > 200)
    assert _put(d, "carol", invited_by=None)
    [carol] = [r for r in read_requests(d.parent.parent) if r.user == "carol"]
    assert carol.invited_by is None


def test_user_must_be_one_to_128_chars(tmp_path: Path, caplog) -> None:
    d = _spool(tmp_path)
    with caplog.at_level("WARNING"):
        assert _put(d, "") is False
        assert _put(d, "u" * 129) is False
    assert "not 1-128 characters" in caplog.text and list(d.iterdir()) == []
    assert _put(d, "u" * 128) is True


def test_request_over_4096_bytes_is_rejected(tmp_path: Path, caplog) -> None:
    d = _spool(tmp_path)
    with caplog.at_level("WARNING"):
        # non-ASCII is escaped to 6 bytes per character by json.dumps, so clamped fields can still exceed the bound
        assert _put(d, "\u00e9" * 128, invited_by="\u00e9" * 200, share_id="\u00e9" * 200, email="\u00e9" * 254) is False
    assert "exceeds 4096 bytes" in caplog.text and list(d.iterdir()) == []


def test_prune_removes_stale_temp_files_after_an_hour_only(tmp_path: Path) -> None:
    d = _spool(tmp_path)
    stale, fresh = d / ".req-stale.tmp", d / ".req-fresh.tmp"
    for f, age in ((stale, 2 * 3600), (fresh, 600)):
        f.write_text("{}")
        os.utime(f, (NOW - age, NOW - age))
    assert access_spool.prune_spool(d, now=NOW) == 1
    assert sorted(p.name for p in d.iterdir()) == [".req-fresh.tmp"]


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
