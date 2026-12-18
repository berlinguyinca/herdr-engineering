"""Inbox ranking, filtering and rendering over a real sqlite store."""
import pytest

from herdr_engineering import fleet_inbox as ib
from herdr_engineering import fleet_sweep_store as st
from herdr_engineering import fleet_triage as ft
from herdr_engineering.fleet_inbox import Risk
from tests.test_fleet_sweep_store import sweep
from tests.test_fleet_triage import DAY, NOW, pane, pr, repo

HOUR = 3600.0
PERM = "Do you want to proceed?\n 1. Yes\n 2. No\n"


@pytest.fixture
def store(tmp_path):
    with st.Store(tmp_path / "s.sqlite") as s:
        yield s


def spec(name, *, status="idle", tail="", host="local", **repo_kw):
    return dict(name=name, status=status, tail=tail, host=host, repo_kw=repo_kw)


def many(store, ts, *specs):
    """One sweep holding every spec as a pane (a sweep that omits a pane means that pane died)."""
    panes, repos, tails = [], [], {}
    for x in specs:
        top = f"/w/{x['name']}"
        panes.append(pane(status=x["status"], repo=top, pane_id=f"{x['name']}:p1", host=x["host"]))
        repos.append(repo(toplevel=top, common_dir=f"{top}/.git", host=x["host"], **x["repo_kw"]))
        if x["tail"]:
            tails[(x["host"], f"{x['name']}:p1")] = x["tail"]
    sweep(store, ts, panes, repos, tails=tails, hosts_ok=tuple({x["host"] for x in specs}))


def test_ranking_is_risk_then_age_then_blocking_count(store):
    many(store, NOW - 5 * DAY, spec("normal-old", dirty=2))
    many(store, NOW - 5 * DAY, spec("normal-old", dirty=2),
         spec("normal-new", dirty=2), spec("ci", pr=pr("OPEN", "failure")), spec("hygiene", pr=pr("MERGED")))
    many(store, NOW - 3 * HOUR, spec("normal-old", dirty=2), spec("normal-new", dirty=2), spec("ci", pr=pr("OPEN", "failure")),
         spec("hygiene", pr=pr("MERGED")),
         spec("leak", status="blocked", tail="I committed the API key into the repo\n" + PERM))
    out = ib.build_inbox(store, NOW)
    assert [e.risk for e in out] == [Risk.SECURITY, Risk.BLOCKING, Risk.NORMAL, Risk.NORMAL, Risk.HYGIENE]
    assert [e.rank for e in out] == [1, 2, 3, 4, 5]
    assert out[2].repo.endswith("normal-old") and out[2].age_s >= out[3].age_s
    assert out[0].reason is ft.Reason.SECURITY_SIGNAL and "rotate" in out[0].next_action


def test_deploy_branch_and_merge_conflict_are_blocking_security_branch_is_security(store):
    many(store, NOW, spec("d", branch="release/1.2", dirty=1), spec("m", pr=pr("OPEN", "success", merge_state="DIRTY")),
         spec("s", branch="fix/security-hole", dirty=1))
    risks = {e.repo.rsplit("/", 1)[1]: e.risk for e in ib.build_inbox(store, NOW)}
    assert risks == {"d": Risk.BLOCKING, "m": Risk.BLOCKING, "s": Risk.SECURITY}


def test_blocking_count_breaks_ties_and_counts_the_same_repo_family(store):
    sweep(store, NOW, [pane(pane_id="a:p1", repo="/w/a"), pane(pane_id="b:p1", repo="/w/b"), pane(pane_id="c:p1", repo="/w/c")],
          [repo(toplevel="/w/a", branch="x", dirty=1), repo(toplevel="/w/b", branch="y", dirty=1),
           repo(toplevel="/w/c", branch="z", dirty=1, common_dir="/other/.git")])
    out = {e.repo: e for e in ib.build_inbox(store, NOW)}
    assert out["/w/a"].blocking_count == out["/w/b"].blocking_count == 1 and out["/w/c"].blocking_count == 0
    assert ib.build_inbox(store, NOW)[-1].repo == "/w/c"


def test_active_unknown_dead_and_nothing_to_do_never_appear(store):
    many(store, NOW, spec("act", status="working", tail="step\n"), spec("unk", status="unknown"),
         spec("clean", branch="main", ahead_default=0, head_in_default=None, gh_state="skipped", upstream="origin/main"),
         spec("dead", dirty=1))
    assert ib.build_inbox(store, NOW) == [e for e in ib.build_inbox(store, NOW) if e.repo.endswith("dead")]
    sweep(store, NOW + 60, [], [])
    assert ib.build_inbox(store, NOW + 60) == []
    assert ib.render_inbox([]) == "inbox empty: nothing needs you."


def test_ack_snooze_done_hide_and_resurface(store):
    many(store, NOW, spec("a", status="blocked", tail=PERM))
    (e,) = ib.build_inbox(store, NOW)
    store.acknowledge(e.item_id, NOW)
    assert ib.build_inbox(store, NOW) == []
    many(store, NOW + HOUR, spec("a", status="blocked", tail="You've hit your usage limit\n" + PERM))       # new reason
    (e2,) = ib.build_inbox(store, NOW + HOUR)
    assert e2.item_id == e.item_id and e2.reason is ft.Reason.USAGE_LIMIT
    store.acknowledge(e.item_id, NOW + HOUR, snooze_s=24 * HOUR)
    assert ib.build_inbox(store, NOW + 2 * HOUR) == [] and len(ib.build_inbox(store, NOW + 26 * HOUR)) == 1
    store.mark_done(e.item_id, NOW + 27 * HOUR)
    assert ib.build_inbox(store, NOW + 27 * HOUR) == []


def test_limit_host_filter_json_and_table(store):
    many(store, NOW - 2 * DAY, spec("a", dirty=1))
    many(store, NOW - DAY, spec("b", dirty=1, host="bender"))
    assert len(ib.build_inbox(store, NOW)) == 2
    assert [e.host for e in ib.build_inbox(store, NOW, host="bender")] == ["bender"]
    assert len(ib.build_inbox(store, NOW, limit=1)) == 1 and ib.build_inbox(store, NOW, limit=0) == []
    first = ib.build_inbox(store, NOW)[0]
    d = first.to_dict()
    assert set(d) == {"rank", "item_id", "risk", "host", "repo", "branch", "verdict", "reason", "waiting_since", "waiting_s",
                      "blocking_count", "next_action", "panes", "ack_state", "source", "detail"}
    table = ib.render_inbox(ib.build_inbox(store, NOW)).splitlines()
    assert table[0].split()[:4] == ["#", "RISK", "HOST", "ITEM"] and len(table) == 3 and "2d00h" in table[1]


def test_every_reason_has_a_next_action_or_the_fallback():
    for r in ft.Reason:
        assert isinstance(ib.NEXT_ACTIONS.get(r, ib._FALLBACK_ACTION), str)
    assert ib.format_age(30) == "0m" and ib.format_age(3700) == "1h01m" and ib.format_age(90000) == "1d01h"


# ---- scan findings and conflicts in the inbox -----------------------------------------------------------------
def test_secret_findings_rank_first_and_conflicts_are_blocking_and_none_leak_a_value(store):
    from herdr_engineering import fleet_conflicts as cf
    from herdr_engineering import fleet_scan as sc

    token = "ghp_" + "A1b2C3d4E5" * 4
    many(store, NOW - 2 * HOUR, spec("normal", dirty=2))
    store.record_findings(NOW - HOUR, sc.scan_tail("local", "w1:p1", f"export T={token}\nchmod 777 /x"), {"local"})
    a = dict(host="local", branch="feat/a", toplevel="/w/a", default_branch="main", files_changed=["x.py"], added_files=[], origin_url="u/r")
    b = dict(a, branch="feat/b", toplevel="/w/b")
    doc = {"panes": [pane(repo="/w/a", pane_id="w1:p1"), pane(repo="/w/b", pane_id="w1:p2")], "repos": [a, b]}
    store.record_conflicts(NOW - HOUR, cf.find_conflicts(doc), {"local"})
    out = ib.build_inbox(store, NOW)
    kinds = [(e.source, e.risk) for e in out]
    assert kinds[0] == ("finding", Risk.SECURITY) and ("conflict", Risk.BLOCKING) in kinds and out[0].why.startswith("secret_github_token")
    assert [e.rank for e in out] == list(range(1, len(out) + 1))
    text = ib.render_inbox(out)
    assert token not in text and token not in str([e.to_dict() for e in out]) and "file_overlap" in text
    assert {e.to_dict()["source"] for e in out} == {"pane", "finding", "conflict"}
    assert [e.source for e in ib.build_inbox(store, NOW, host="bender")] == []
    store.ignore(next(f.fingerprint for f in store.active_findings() if f.kind.is_secret), NOW)
    assert all(not e.why.startswith("secret_github_token") for e in ib.build_inbox(store, NOW))
