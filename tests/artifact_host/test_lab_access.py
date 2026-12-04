"""Lab links are blocked until the operator approves the recipient (access registry, enforce on)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from tests.artifact_host.seed import Host, access, running_host
from tests.artifact_host.test_public_annotations import Session
from tests.artifact_host.test_public_lab import lab, landing_session, sign_in


def write_access(folder: Path, people: dict[str, str], trusted: tuple[str, ...] = ()) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": 1,
        "written": time.time(),
        "operator": "operator",
        "trusted_groups": list(trusted),
        "people": dict(people),
    }
    path = folder / "access.json"
    previous = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(json.dumps(doc))
    bump = max(previous, path.stat().st_mtime_ns) + 1_000_000_000
    os.utime(path, ns=(bump, bump))
    return path


def over(tmp_path: Path, *, enforce: bool = True) -> dict[str, Any]:
    spool = tmp_path / "access" / "requests" / "lab-host"
    spool.mkdir(parents=True, exist_ok=True)
    return {
        "access_dir": tmp_path / "access",
        "access_enforce": enforce,
        "access_cache_seconds": 0.0,
        "access_spool_dir": spool,
    }


def spooled(tmp_path: Path) -> list[dict[str, Any]]:
    folder = tmp_path / "access" / "requests" / "lab-host"
    return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]


def denied(host: Host, share_id: str) -> list[Any]:
    return [
        json.loads(e["detail"])
        if isinstance(e["detail"], str) and e["detail"].startswith("{")
        else e["detail"]
        for e in host.events(share_id, "denied")
    ]


def test_unapproved_recipient_gets_awaiting_approval_and_is_spooled(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {})
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        s = lab(h)
        r = sign_in(h, s)
        assert r.status == 403 and r.json() == {"status": "awaiting_approval"}
        assert r.header("Content-Type") == "application/json" and "no-store" in (
            r.header("Cache-Control") or ""
        )
        assert r.header("Set-Cookie") is None
        assert s.token not in r.body.decode()
        [req] = spooled(tmp_path)
        assert (req["user"], req["email"], req["door"], req["share_id"]) == (
            "alice",
            "alice@lab.example",
            "lab-host",
            s.share_id,
        )
        assert isinstance(req["invited_by"], str) and req["invited_by"].startswith("owner_")
        assert [p.name for p in (tmp_path / "access" / "requests" / "lab-host").glob("*.json")] == [
            hashlib.sha256(b"alice").hexdigest()[:32] + ".json"
        ]
        reasons = [e["detail"] for e in h.events(s.share_id, "denied")]
        assert reasons and all("awaiting_approval" in d for d in reasons)


def test_pending_recipient_is_rate_limited_at_session(migrated_dsn, tmp_path) -> None:
    from herdr_artifact_host.share_http import SESSION_PER_USER_PER_MINUTE

    write_access(tmp_path / "access", {})
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        s = lab(h)
        statuses = [sign_in(h, s).status for _ in range(SESSION_PER_USER_PER_MINUTE + 2)]
        assert statuses[:SESSION_PER_USER_PER_MINUTE] == [403] * SESSION_PER_USER_PER_MINUTE
        assert statuses[SESSION_PER_USER_PER_MINUTE:] == [404, 404]


def test_approved_recipient_is_admitted(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {"alice": "approved"})
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        r = sign_in(h, lab(h))
        assert r.status == 200 and "landing" in r.json() and r.header("Set-Cookie")
        assert spooled(tmp_path) == []


def test_trusted_group_member_is_admitted(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {}, trusted=("Readers",))
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        r = sign_in(h, lab(h), access("alice", groups=("Readers",)))
        assert r.status == 200 and spooled(tmp_path) == []


@pytest.mark.parametrize("word", ["disabled", "denied", "kicked", "revoked"])
def test_revoked_recipient_gets_the_uniform_404(migrated_dsn, tmp_path, word) -> None:
    write_access(tmp_path / "access", {"alice": word})
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        s = lab(h)
        reference = h.get("/s/not-a-token/session")
        r = sign_in(h, s)
        assert r.status == 404 and r.body == reference.body
        assert r.header("Set-Cookie") is None
        assert any("access_blocked" in str(d) for d in denied(h, s.share_id))
        assert spooled(tmp_path) == []


def test_unavailable_registry_gets_the_uniform_404(migrated_dsn, tmp_path) -> None:
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:  # no access.json
        s = lab(h)
        r = sign_in(h, s)
        assert r.status == 404
        assert any("access_unavailable" in str(d) for d in denied(h, s.share_id))
        assert spooled(tmp_path) == []


def test_session_ends_after_disable(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {"alice": "approved"})
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        s = lab(h)
        a = Session(h, s)
        assert a.create().status == 201
        sess = a.sess
        assert h.get(f"/s/{s.token}/k/{sess}/f/index.html").status == 200
        write_access(tmp_path / "access", {"alice": "disabled"})
        assert a.create().status == 404
        assert h.get(f"/s/{s.token}/k/{sess}/f/index.html").status == 404
        assert any("access_blocked" in str(d) for d in denied(h, s.share_id))


def test_unchanged_when_enforce_is_off(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {"alice": "disabled"})
    with running_host(migrated_dsn, tmp_path, over(tmp_path, enforce=False)) as h:
        r = sign_in(h, lab(h))
        assert r.status == 200 and landing_session(r)
        assert spooled(tmp_path) == []


def test_trusted_group_member_can_read_and_annotate(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {}, trusted=("Readers",))
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        s = lab(h)
        a = Session(h, s, groups=("Readers",))
        assert h.get(f"/s/{s.token}/k/{a.sess}/f/index.html").status == 200
        assert a.create().status == 201


def test_de_trusted_member_loses_reads_and_writes(migrated_dsn, tmp_path) -> None:
    write_access(tmp_path / "access", {}, trusted=("Readers",))
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        s = lab(h)
        a = Session(h, s, groups=("Readers",))
        assert a.create().status == 201
        write_access(tmp_path / "access", {}, trusted=("Other",))
        assert h.get(f"/s/{s.token}/k/{a.sess}/f/index.html").status == 404
        assert a.create().status == 404


def test_unregistered_holder_of_a_session_from_before_enforcement_loses_reads(
    migrated_dsn, tmp_path
) -> None:
    with running_host(migrated_dsn, tmp_path, over(tmp_path, enforce=False)) as h:
        s = lab(h)
        a = Session(h, s)
        assert h.get(f"/s/{s.token}/k/{a.sess}/f/index.html").status == 200
    write_access(tmp_path / "access", {})
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h2:
        assert h2.get(f"/s/{s.token}/k/{a.sess}/f/index.html").status == 404
        assert any("access_blocked" in str(d) for d in denied(h2, s.share_id))


def test_mint_verdict_uses_the_groups_the_session_will_carry(migrated_dsn, tmp_path) -> None:
    long = "G" * 65                                      # too long to ride in the session
    write_access(tmp_path / "access", {}, trusted=(long,))
    with running_host(migrated_dsn, tmp_path, over(tmp_path)) as h:
        r = sign_in(h, lab(h), access("alice", groups=(long,)))
        assert r.status == 403 and r.json() == {"status": "awaiting_approval"}
