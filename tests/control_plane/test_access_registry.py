"""The shared door reader: real access.json files in tmp_path, a controllable clock."""
import json
import logging
import threading

import pytest

from herdr_engineering.access_registry import AccessRegistry, Verdict, parse_snapshot

T0 = 1_000_000.0


def write(path, *, written=T0, operator="op", trusted=(), people=None, version=1, **extra):
    doc = {"version": version, "written": written, "operator": operator,
           "trusted_groups": list(trusted), "people": {"op": "approved", **(people or {})}, **extra}
    path.write_text(json.dumps(doc))
    return path


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


def reg(path, clock, **kw):
    return AccessRegistry(path, now=clock, **kw)


def test_operator_admitted(tmp_path, clock):
    p = write(tmp_path / "access.json", people={"op": "disabled"})
    assert reg(p, clock).verdict("op", []) is Verdict.ADMIT


def test_approved_admitted(tmp_path, clock):
    p = write(tmp_path / "access.json", people={"u1": "approved"})
    assert reg(p, clock).verdict("u1", []) is Verdict.ADMIT


def test_pending_is_pending(tmp_path, clock):
    p = write(tmp_path / "access.json", trusted=["g"], people={"u1": "pending"})
    assert reg(p, clock).verdict("u1", ["g"]) is Verdict.PENDING


@pytest.mark.parametrize("status", ["revoked", "disabled", "kicked", "denied"])
def test_blocked_beats_trusted_group(tmp_path, clock, status):
    p = write(tmp_path / "access.json", trusted=["g"], people={"u1": status})
    assert reg(p, clock).verdict("u1", ["g"]) is Verdict.BLOCKED


def test_trusted_unknown_user_admitted(tmp_path, clock):
    p = write(tmp_path / "access.json", trusted=["g"])
    assert reg(p, clock).verdict("stranger", ["x", "g"]) is Verdict.ADMIT


def test_unknown_untrusted_is_pending(tmp_path, clock):
    p = write(tmp_path / "access.json", trusted=["g"])
    assert reg(p, clock).verdict("stranger", ["x"]) is Verdict.PENDING


def test_stale_snapshot_refuses(tmp_path, clock):
    p = write(tmp_path / "access.json")
    r = reg(p, clock, max_age=300)
    assert r.verdict("op", []) is Verdict.ADMIT
    clock.t = T0 + 301
    assert r.verdict("op", []) is Verdict.UNAVAILABLE


def test_future_written_refuses(tmp_path, clock):
    p = write(tmp_path / "access.json", written=T0 + 10_000)
    assert reg(p, clock).verdict("op", []) is Verdict.UNAVAILABLE
    p = write(tmp_path / "access.json", written=T0 + 60)
    assert reg(p, clock).verdict("op", []) is Verdict.ADMIT


def test_malformed_snapshot_refuses(tmp_path, clock):
    p = tmp_path / "access.json"
    p.write_text("{not json")
    assert reg(p, clock).verdict("op", []) is Verdict.UNAVAILABLE


def test_missing_snapshot_refuses(tmp_path, clock):
    assert reg(tmp_path / "nope.json", clock).verdict("op", []) is Verdict.UNAVAILABLE


def test_unreadable_snapshot_refuses(tmp_path, clock):
    assert reg(tmp_path, clock).snapshot() is None      # a directory: OSError, never raised


def test_cache_seen_change_within_60s(tmp_path, clock):
    p = write(tmp_path / "access.json", people={"u1": "approved"})
    r = reg(p, clock)
    assert r.verdict("u1", []) is Verdict.ADMIT
    write(p, people={"u1": "kicked"}, written=T0 + 61)
    clock.t = T0 + 61
    assert r.verdict("u1", []) is Verdict.BLOCKED


def test_mtime_change_rereads_inside_cache_window(tmp_path, clock):
    p = write(tmp_path / "access.json", people={"u1": "approved"})
    r = reg(p, clock, cache_seconds=60)
    assert r.verdict("u1", []) is Verdict.ADMIT
    write(p, people={"u1": "kicked", "pad": "approved"})     # different size and mtime, same clock
    import os
    os.utime(p, ns=(1, 10**18))
    assert r.verdict("u1", []) is Verdict.BLOCKED


def test_cached_within_window_when_unchanged(tmp_path, clock):
    p = write(tmp_path / "access.json")
    r = reg(p, clock, cache_seconds=60)
    first = r.snapshot()
    clock.t += 5
    assert r.snapshot() is first or r.snapshot() == first


def test_cache_seconds_clamped(tmp_path, clock):
    p = write(tmp_path / "access.json", people={"u1": "approved"})
    r = reg(p, clock, cache_seconds=3600)
    assert r._cache_seconds == 60
    assert reg(p, clock, cache_seconds=-5)._cache_seconds == 0


def test_log_once_per_reason(tmp_path, clock, caplog):
    p = tmp_path / "access.json"
    p.write_text("garbage")
    r = reg(p, clock, cache_seconds=0)
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            r.snapshot()
    assert len(caplog.records) == 1


def test_threads_safe(tmp_path, clock):
    p = write(tmp_path / "access.json", people={"u1": "approved"})
    r = reg(p, clock, cache_seconds=0)
    out = []
    ts = [threading.Thread(target=lambda: out.append(r.verdict("u1", []))) for _ in range(16)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == [Verdict.ADMIT] * 16


def good():
    return {"version": 1, "written": T0, "operator": "op", "trusted_groups": ["g"], "people": {"op": "approved"}}


def test_parse_ok():
    s = parse_snapshot(json.dumps(good()).encode())
    assert s.operator == "op" and s.trusted_groups == frozenset({"g"}) and s.people == {"op": "approved"}


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(version=2),
    lambda d: d.update(people=[]),
    lambda d: d.update(people={"a": 1}),
    lambda d: d.update(people={"a": "wizard"}),
    lambda d: d.pop("written"),
    lambda d: d.update(written="now"),
    lambda d: d.update(written=True),
    lambda d: d.update(operator=5),
    lambda d: d.update(trusted_groups="g"),
    lambda d: d.update(trusted_groups=[1]),
])
def test_parse_rejects(mutate):
    d = good()
    mutate(d)
    with pytest.raises(ValueError):
        parse_snapshot(json.dumps(d).encode())


@pytest.mark.parametrize("raw", [b"[]", b"\xff\xfe", b"null"])
def test_parse_rejects_non_object(raw):
    with pytest.raises(ValueError):
        parse_snapshot(raw)


def test_parse_rejects_oversize():
    with pytest.raises(ValueError):
        parse_snapshot(b" " * (4 * 1024 * 1024 + 1))


def test_stale_logged_once(tmp_path, clock, caplog):
    p = write(tmp_path / "access.json")
    clock.t = T0 + 1000
    r = reg(p, clock, cache_seconds=0)
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            r.snapshot()
    assert len(caplog.records) == 1


def test_status_set_matches_collab():
    from herdr_engineering import access_registry
    from herdr_engineering.control_plane.collab import USER_STATUSES
    assert set(access_registry._STATUSES) == set(USER_STATUSES)


def test_replace_with_same_mtime_and_new_inode_is_seen_at_once(tmp_path, clock):
    import os
    p = write(tmp_path / "access.json", people={"bob": "approved"})
    r = reg(p, clock, cache_seconds=60)
    assert r.verdict("bob", []) is Verdict.ADMIT
    st = os.stat(p)
    new = write(tmp_path / "new.json", people={"bob": "denied"})
    os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(new, p)
    assert os.stat(p).st_mtime_ns == st.st_mtime_ns
    assert r.verdict("bob", []) is Verdict.BLOCKED


def test_empty_operator_snapshot_is_rejected(tmp_path):
    for op in ("", "   "):
        with pytest.raises(ValueError):
            parse_snapshot(json.dumps({"version": 1, "written": T0, "operator": op,
                                       "trusted_groups": [], "people": {}}).encode())


def test_empty_user_is_blocked(tmp_path, clock):
    p = write(tmp_path / "access.json")
    r = reg(p, clock)
    assert r.verdict("", []) is Verdict.BLOCKED
    assert r.verdict("  ", ["g"]) is Verdict.BLOCKED
