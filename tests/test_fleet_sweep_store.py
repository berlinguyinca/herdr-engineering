"""Work-item store on real sqlite: migration, idempotent re-runs, deltas, ack/snooze/done transitions."""
import sqlite3

import pytest

from herdr_engineering import fleet_sweep_store as st
from herdr_engineering import fleet_triage as ft
from herdr_engineering.fleet_sweep_store import AckState
from herdr_engineering.fleet_sweep_store import ChangeKind as K
from herdr_engineering.fleet_triage import PaneVerdict as V
from tests.test_fleet_triage import CFG, DAY, NOW, pane, pr, repo

HOUR = 3600.0


def sweep(store, ts, panes, repos, tails=None, hosts_ok=("local",)):
    doc = {"panes": panes, "repos": repos}
    verdicts = ft.triage(doc, tails or {}, store.histories(), CFG, ts)
    return store.record(ts, verdicts, doc, set(hosts_ok))


@pytest.fixture
def store(tmp_path):
    with st.Store(tmp_path / "state" / "s.sqlite") as s:
        yield s


def kinds(changes):
    return [c.kind for c in changes]


# ---- schema --------------------------------------------------------------------------------------------------
def test_migrates_an_empty_db_and_creates_missing_dirs(store):
    assert store.schema_version() == st.SCHEMA_VERSION >= 1
    tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"items", "observations", "events", "pane_state"} <= tables


def test_reopening_is_a_noop_and_a_newer_database_is_refused(tmp_path):
    path = tmp_path / "s.sqlite"
    st.Store(path).close()
    st.Store(path).close()
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version = {st.SCHEMA_VERSION + 1}")
    db.commit()
    db.close()
    with pytest.raises(st.StoreError, match="upgrade herdr-eng"):
        st.Store(path)


def test_default_path_is_under_the_xdg_state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert st.default_path() == tmp_path / "herdr-engineering" / st.DB_NAME


# ---- parsing -------------------------------------------------------------------------------------------------
def test_durations_and_since():
    assert st.parse_duration("30m") == 1800 and st.parse_duration("1w") == 7 * DAY and st.parse_duration("1.5h") == 5400
    assert st.parse_since("2h", NOW) == NOW - 7200
    assert st.parse_since("2026-01-02", 0) == st.parse_since("2026-01-02T00:00:00Z", 0)
    for bad in ("", "0h", "-1h", "soon", "5x"):
        with pytest.raises(st.StoreError):
            st.parse_since(bad, NOW)


# ---- recording and deltas ------------------------------------------------------------------------------------
def test_first_sweep_creates_items_and_new_item_changes(store):
    ch = sweep(store, NOW, [pane()], [repo(dirty=1)])
    assert kinds(ch) == [K.NEW_ITEM]
    (it,) = store.items()
    assert (it.host, it.repo, it.branch) == ("local", "/r", "feat/x") and it.verdict is V.IDLE and it.live_panes == ("w1:p1",)
    assert len(store.observations(it.id)) == 1


def test_the_same_sweep_twice_changes_nothing_and_keeps_the_item(store):
    sweep(store, NOW, [pane()], [repo(dirty=1)])
    (before,) = store.items()
    assert sweep(store, NOW + 60, [pane()], [repo(dirty=1)]) == []
    (after,) = store.items()
    assert after.id == before.id and after.since == before.since and after.first_seen == before.first_seen
    assert len(store.observations(after.id)) == 2                       # observations are append-only: one per sweep and pane


def test_verdict_change_pr_merged_ci_red_and_resolved(store):
    sweep(store, NOW, [pane()], [repo(pr=pr("OPEN", "pending"))])
    ch = sweep(store, NOW + HOUR, [pane()], [repo(pr=pr("OPEN", "failure"))])
    assert kinds(ch) == [K.CI_RED]
    ch = sweep(store, NOW + 2 * HOUR, [pane()], [repo(pr=pr("MERGED"))])
    assert set(kinds(ch)) == {K.VERDICT_CHANGED, K.PR_MERGED}
    assert [c.detail for c in ch if c.kind is K.VERDICT_CHANGED] == [{"from": "idle", "to": "stale_closeable"}]
    ch = sweep(store, NOW + 3 * HOUR, [pane(status="working")], [repo(pr=pr("MERGED"))], tails={("local", "w1:p1"): "x\n"})
    assert K.VERDICT_CHANGED in kinds(ch) and K.RESOLVED in kinds(ch)    # stale_closeable -> active leaves the attention set


def test_new_blocker_when_a_permission_prompt_appears(store):
    sweep(store, NOW, [pane(status="working")], [repo()], tails={("local", "w1:p1"): "step\n"})
    ch = sweep(store, NOW + 60, [pane(status="blocked")], [repo()], tails={("local", "w1:p1"): "Do you want to proceed?\n 1. Yes\n 2. No\n"})
    assert K.NEW_BLOCKER in kinds(ch)
    assert next(c for c in ch if c.kind is K.NEW_BLOCKER).detail["reasons"]


def test_pane_died_and_resolved_when_its_host_answers_without_it(store):
    sweep(store, NOW, [pane()], [repo(dirty=1)])
    ch = sweep(store, NOW + 60, [], [])
    assert set(kinds(ch)) == {K.PANE_DIED, K.RESOLVED}
    assert store.items()[0].live_panes == ()
    assert sweep(store, NOW + 120, [], []) == []                         # already gone: not reported twice


def test_a_host_that_did_not_answer_is_not_reported_dead(store):
    sweep(store, NOW, [pane()], [repo(dirty=1)])
    assert sweep(store, NOW + 60, [], [], hosts_ok=()) == []
    assert store.items()[0].live_panes == ("w1:p1",)


def test_changes_since_filters_by_time(store):
    sweep(store, NOW, [pane()], [repo(dirty=1)])
    sweep(store, NOW + 10 * HOUR, [pane()], [repo(pr=pr("MERGED"))])
    assert {c.kind for c in store.changes_since(NOW)} == {K.NEW_ITEM, K.VERDICT_CHANGED, K.PR_MERGED}
    assert {c.kind for c in store.changes_since(NOW + HOUR)} == {K.VERDICT_CHANGED, K.PR_MERGED}
    assert store.changes_since(NOW + 20 * HOUR) == []
    text = store.changes_since(NOW)[0].render()
    assert "local" in text and "feat/x" in text and st.iso(NOW) in store.changes_since(NOW)[0].to_dict()["ts"]


def test_items_are_keyed_by_host_repo_and_branch(store):
    sweep(store, NOW, [pane(), pane(pane_id="w2:p1", repo="/r2")], [repo(dirty=1), repo(toplevel="/r2", branch="feat/y", common_dir="/r2/.git", dirty=1)])
    assert len(store.items()) == 2
    sweep(store, NOW + 60, [pane(host="other")], [repo(host="other", dirty=1)], hosts_ok=("other",))
    assert len(store.items()) == 3


def test_pane_history_tracks_quiet_time_and_unchanged_sweeps(store):
    t = {("local", "w1:p1"): "same line\n"}
    sweep(store, NOW, [pane(status="working")], [repo()], tails=t)
    sweep(store, NOW + HOUR, [pane(status="working")], [repo()], tails=t)
    h = store.histories()[("local", "w1:p1")]
    assert h.unchanged_sweeps == 1 and h.first_seen == NOW and h.quiet_since == NOW
    sweep(store, NOW + 2 * HOUR, [pane(status="working")], [repo()], tails={("local", "w1:p1"): "new line\n"})
    h = store.histories()[("local", "w1:p1")]
    assert h.unchanged_sweeps == 0 and h.quiet_since == NOW + 2 * HOUR


def test_vanished_panes_leave_pane_state(store):
    sweep(store, NOW, [pane()], [repo(dirty=1)])
    sweep(store, NOW + 1, [], [])
    assert store.histories() == {}


# ---- ack / snooze / done transitions ------------------------------------------------------------------------
def needy(store, ts=NOW):
    sweep(store, ts, [pane(status="blocked")], [repo()], tails={("local", "w1:p1"): "Do you want to proceed?\n"})
    return store.items()[0]


def test_ack_hides_until_the_verdict_or_reasons_change(store):
    it = needy(store)
    assert not st.is_hidden(it, NOW) and it.ack_state is AckState.NONE
    it = store.acknowledge(it.id, NOW)
    assert it.ack_state is AckState.ACKED and st.is_hidden(it, NOW + 99 * DAY)
    sweep(store, NOW + HOUR, [pane(status="blocked")], [repo()], tails={("local", "w1:p1"): "Do you want to proceed?\n"})
    assert st.is_hidden(store.get_item(it.id), NOW + HOUR)                # same signature: still hidden
    sweep(store, NOW + 2 * HOUR, [pane(status="blocked")], [repo()], tails={("local", "w1:p1"): "You've hit your usage limit\n"})
    assert not st.is_hidden(store.get_item(it.id), NOW + 2 * HOUR)        # new reason resurfaces it


def test_snooze_expires_by_time_even_when_nothing_changes(store):
    it = store.acknowledge(needy(store).id, NOW, snooze_s=24 * HOUR)
    assert it.ack_state is AckState.SNOOZED and it.ack_until == NOW + 24 * HOUR
    assert st.is_hidden(it, NOW + 23 * HOUR) and not st.is_hidden(it, NOW + 25 * HOUR)


def test_done_survives_verdict_flips_but_not_a_new_blocker(store):
    it = store.mark_done(needy(store).id, NOW)
    assert it.ack_state is AckState.DONE and st.is_hidden(it, NOW)
    assert K.RESOLVED in {c.kind for c in store.changes_since(NOW)}
    sweep(store, NOW + HOUR, [pane()], [repo(dirty=1)])                    # now merely idle with a dirty tree: different reasons
    sweep(store, NOW + 2 * HOUR, [pane(status="blocked")], [repo()], tails={("local", "w1:p1"): "Do you want to proceed?\n"})
    assert st.is_hidden(store.get_item(it.id), NOW + 2 * HOUR)             # same reason set as when it was marked done
    sweep(store, NOW + 3 * HOUR, [pane(status="blocked")], [repo()], tails={("local", "w1:p1"): "Do you want to proceed?\nYou've hit your usage limit\n"})
    assert not st.is_hidden(store.get_item(it.id), NOW + 3 * HOUR)


def test_reopen_clears_any_ack_and_ack_works_from_every_state(store):
    it = needy(store)
    for first in (lambda: store.acknowledge(it.id, NOW), lambda: store.mark_done(it.id, NOW), lambda: store.acknowledge(it.id, NOW, snooze_s=60)):
        first()
        assert store.reopen(it.id).ack_state is AckState.NONE
    store.mark_done(it.id, NOW)
    assert store.acknowledge(it.id, NOW).ack_state is AckState.ACKED
    assert store.acknowledge(it.id, NOW, snooze_s=HOUR).ack_state is AckState.SNOOZED


def test_item_ids_resolve_by_unique_prefix_and_unknowns_are_errors(store):
    it = needy(store)
    assert store.get_item(it.id[:5]).id == it.id
    with pytest.raises(st.StoreError, match="no work item"):
        store.get_item("zzzzzz")
    with pytest.raises(st.StoreError):
        store.get_item(it.id[:2])                                          # too short to be a prefix


def test_a_duplicate_pane_set_keeps_one_item_when_a_pane_has_no_history_yet(store):
    two = [pane(pane_id="w1:p1"), pane(pane_id="w1:p2")]
    sweep(store, NOW, two, [repo(dirty=1)])
    (first,) = store.items()
    sweep(store, NOW + 60, two + [pane(pane_id="w1:p3")], [repo(dirty=1)])        # a newcomer appears: the newest pane is primary
    sweep(store, NOW + 120, two + [pane(pane_id="w1:p3")], [repo(dirty=1)])
    items = store.items()
    assert len(items) == 1 and items[0].id == first.id and items[0].live_panes == ("w1:p1", "w1:p2", "w1:p3")
    assert K.PANE_DIED not in {c.kind for c in store.changes_since(0)}


def test_migration_2_adds_the_scan_conflict_and_audit_tables_to_a_version_1_database(tmp_path):
    path = tmp_path / "old.sqlite"
    with st.Store(path):
        pass
    db = sqlite3.connect(path)
    for t in ("scan_findings", "scan_ignores", "conflicts", "close_audit", "sweeps"):
        db.execute(f"DROP TABLE IF EXISTS {t}")
    for t in ("watch_alerts", "watch_hosts", "watch_runs"):
        db.execute(f"DROP TABLE IF EXISTS {t}")
    db.execute("DROP INDEX IF EXISTS observations_pane")
    db.execute("PRAGMA user_version=1")
    db.commit()
    db.close()
    with st.Store(path) as s:
        assert s.db.execute("PRAGMA user_version").fetchone()[0] == st.SCHEMA_VERSION
        assert s.active_findings() == [] and s.active_conflicts() == [] and s.close_audit() == []


def test_conflicts_are_stored_resolve_when_gone_and_keep_their_first_seen(tmp_path):
    from herdr_engineering import fleet_conflicts as cf
    a = dict(host="local", branch="feat/a", toplevel="/w/a", default_branch="main", files_changed=["x.py"], added_files=[], origin_url="u/r")
    doc = {"panes": [{"host": "local", "pane_id": "w1:p1", "repo": "/w/a"}, {"host": "local", "pane_id": "w1:p2", "repo": "/w/b"}],
           "repos": [a, dict(a, branch="feat/b", toplevel="/w/b")]}
    found = cf.find_conflicts(doc)
    with st.Store(tmp_path / "s.sqlite") as s:
        s.record_conflicts(100.0, found, {"local"})
        s.record_conflicts(200.0, found, {"local"})
        ((c, since),) = s.active_conflicts()
        assert c == found[0] and since == 100.0
        s.record_conflicts(300.0, [], {"bender"})
        assert len(s.active_conflicts()) == 1
        s.record_conflicts(400.0, [], {"local"})
        assert s.active_conflicts() == []


def test_the_close_audit_is_append_only(tmp_path):
    with st.Store(tmp_path / "s.sqlite") as s:
        s.audit_close(1.0, "me", "local", "w1:p1", None, "closed", "why", {"k": 1})
        assert s.close_audit()[0]["evidence"] == {"k": 1}
        with pytest.raises(sqlite3.DatabaseError):
            s.db.execute("UPDATE close_audit SET why='x'")
        with pytest.raises(sqlite3.DatabaseError):
            s.db.execute("DELETE FROM close_audit")
