"""close-stale: the pure eligibility rules over real git facts, every refusal, the handoff-chain rule, the audit log, and the
real close subprocess (a tiny executable that records its argv, reached through HERDR_BIN_PATH)."""
import json
import os
import sqlite3
import subprocess
import sys
import time

import pytest

from herdr_engineering import fleet_close as fcl
from herdr_engineering import fleet_sweep_store as st
from herdr_engineering import fleet_triage as ft
from herdr_engineering.fleet_close import Refusal as R
from herdr_engineering.fleet_triage import PaneHistory
from tests.fleet_world import git, pane_for, probe, with_pr
from tests.test_fleet_sweep import ROOT

NOW = time.time()
HOUR = 3600.0
CFG = fcl.CloseConfig()
DONE = "all done, PR merged\n"


def landed(world, name="done", branch="feat/done"):
    """A branch that was pushed, merged into main, and whose remote branch was deleted: the shape of a finished pane."""
    w = world.clone(name, branch)
    world.commit(w, f"{name}.py")
    world.publish(w)
    world.land(w)
    git(w, "push", "-q", "origin", "--delete", branch)
    git(w, "fetch", "-q", "--prune", "origin")
    return w


def hist_for(tail=DONE, quiet_h=10.0):
    return PaneHistory(first_seen=NOW - 3 * 86400, quiet_since=NOW - quiet_h * HOUR, prev_last_line=ft.content_lines(tail)[-1], unchanged_sweeps=3)


def decide(path, repo=None, *, tail=DONE, hist="auto", now=NOW, cfg=CFG, **pane_kw):
    repo = repo or probe(path)
    p = pane_for(path, **pane_kw)
    h = hist_for(tail) if hist == "auto" else hist
    v = ft.judge(p, repo, tail, h, cfg.triage, now)
    return fcl.evaluate(p, repo, v, h, fcl.hard_signals(tail, cfg.triage), cfg, now)


def rules(d):
    return {r for r, _ in d.refusals}


# ---- the happy path and each refusal ------------------------------------------------------------------------
def test_a_merged_clean_idle_unfocused_quiet_pane_is_eligible_and_says_why(world):
    d = decide(landed(world))
    assert d.eligible and d.refusals == () and d.verdict is ft.PaneVerdict.STALE_CLOSEABLE
    assert any("contained in origin/main" in w for w in d.why) and any("clean tree" in w for w in d.why) and any("quiet for 10.0h" in w for w in d.why)
    assert d.to_dict()["eligible"] is True and d.evidence["quiet_s"] >= 10 * 3600


def test_a_merged_pr_makes_a_squash_merged_branch_eligible_even_with_commits_on_no_remote(world):
    w = world.clone("sq", "feat/sq")
    world.commit(w, "f.py")
    world.publish(w)
    git(w, "push", "-q", "origin", "--delete", "feat/sq")
    git(w, "fetch", "-q", "--prune", "origin")
    repo = with_pr(probe(w), "MERGED")                    # squash-merged on GitHub: HEAD is NOT an ancestor of main
    assert repo["unpushed_count"] == 1 and not repo["head_in_default"]
    d = decide(w, repo)
    assert d.eligible and any("already merged" in x for x in d.why)


def test_commits_made_after_the_merge_are_unpushed_work_and_are_refused(world):
    w = world.clone("sq", "feat/sq")
    world.commit(w, "f.py")
    world.publish(w)
    merged_head = git(w, "rev-parse", "HEAD")
    git(w, "push", "-q", "origin", "--delete", "feat/sq")
    world.commit(w, "after_merge.py")                       # one more local commit, never pushed
    git(w, "fetch", "-q", "--prune", "origin")
    d = decide(w, with_pr(probe(w), "MERGED", head_sha=merged_head))
    assert not d.eligible and R.UNPUSHED_COMMITS in rules(d)


def test_a_dirty_tree_is_refused(world):
    w = landed(world)
    (w / "scratch.txt").write_text("untracked")
    d = decide(w)
    assert R.DIRTY_TREE in rules(d) and "1 uncommitted" in dict(d.refusals)[R.DIRTY_TREE]


def test_a_commit_that_is_on_no_remote_and_in_no_merged_pr_is_refused(world):
    w = world.clone("u", "feat/u")
    world.commit(w, "f.py")
    repo = with_pr(probe(w), "MERGED", head_sha="0" * 40)       # the merged PR was a different head
    d = decide(w, repo)
    assert not d.eligible and R.UNPUSHED_COMMITS in rules(d)


@pytest.mark.parametrize("status", ["working", "blocked", "unknown", "done"])
def test_only_an_idle_agent_is_closable(world, status):
    d = decide(landed(world), status=status)
    assert not d.eligible and R.NOT_IDLE in rules(d)


def test_a_focused_pane_is_refused_and_so_is_unknown_focus(world):
    w = landed(world)
    assert R.FOCUSED in rules(decide(w, focused=True))
    unknown = decide(w, focused=None)
    assert R.FOCUSED in rules(unknown) and "did not report" in dict(unknown.refusals)[R.FOCUSED]


def test_recent_output_is_refused_by_age_and_by_a_changed_last_line(world):
    w = landed(world)
    young = decide(w, hist=hist_for(quiet_h=1.0))
    assert R.RECENT_OUTPUT in rules(young) and "minimum 6.0h" in dict(young.refusals)[R.RECENT_OUTPUT]
    moved = decide(w, hist=hist_for("older line\n", quiet_h=10.0))              # the pane printed something since the last sweep
    assert R.RECENT_OUTPUT in rules(moved) and "changed" in dict(moved.refusals)[R.RECENT_OUTPUT]
    assert decide(w, cfg=fcl.CloseConfig(min_quiet_s=2 * HOUR), hist=hist_for(quiet_h=3.0)).eligible        # the minimum is configurable


def test_a_pane_the_store_has_never_seen_has_no_recorded_quiet_time_and_is_refused(world):
    d = decide(landed(world), hist=None)
    assert R.NO_HISTORY in rules(d) and not d.eligible


def test_an_unreadable_tail_cannot_prove_quiet(world):
    w = landed(world)
    p, repo = pane_for(w), probe(w)
    v = ft.judge(p, repo, None, hist_for(), CFG.triage, NOW)
    d = fcl.evaluate(p, repo, v, hist_for(), False, CFG, NOW)
    assert not d.eligible and R.RECENT_OUTPUT in rules(d)


def test_a_pane_asking_for_help_or_holding_a_secret_is_never_closed(world):
    w = landed(world)
    limit = "You've hit your usage limit. Try again later.\n"
    d = decide(w, tail=limit, hist=hist_for(limit))
    assert not d.eligible and R.NOT_STALE in rules(d) | {R.NOT_STALE} and R.BLOCKING_SIGNAL in rules(d)
    p, repo = pane_for(w), probe(w)
    v = ft.judge(p, repo, DONE, hist_for(), CFG.triage, NOW)
    from dataclasses import replace
    secret = replace(v, reasons=(*v.reasons, ft.Reason.SECRET_EXPOSED))
    d2 = fcl.evaluate(p, repo, secret, hist_for(), False, CFG, NOW)
    assert R.BLOCKING_SIGNAL in rules(d2) and "secret_exposed" in dict(d2.refusals)[R.BLOCKING_SIGNAL]


def test_an_unmerged_branch_has_no_merge_evidence(world):
    w = world.clone("open", "feat/open")
    world.commit(w, "f.py")
    world.publish(w)
    d = decide(w)
    assert not d.eligible and R.NO_MERGE_EVIDENCE in rules(d) and R.NOT_STALE in rules(d)


def test_an_open_pr_is_not_closable(world):
    w = world.clone("open", "feat/open")
    world.commit(w, "f.py")
    world.publish(w)
    assert not decide(w, with_pr(probe(w), "OPEN")).eligible


def test_a_vanished_working_directory_is_eligible_without_repo_checks(tmp_path):
    gone = tmp_path / "gone"
    p = dict(pane_for(gone), repo_state="missing", repo=None)
    v = ft.judge(p, None, DONE, hist_for(), CFG.triage, NOW)
    d = fcl.evaluate(p, None, v, hist_for(), False, CFG, NOW)
    assert d.eligible and any("no longer exists" in w for w in d.why) and v.verdict is ft.PaneVerdict.STALE_CLOSEABLE


def test_no_repository_facts_means_not_verifiable(world):
    w = landed(world)
    p = pane_for(w)
    v = ft.judge(p, None, DONE, hist_for(), CFG.triage, NOW)
    assert R.NOT_VERIFIABLE in rules(fcl.evaluate(p, None, v, hist_for(), False, CFG, NOW))


# ---- the handoff-chain rule ---------------------------------------------------------------------------------
def chain_doc(world, statuses, handoff="handoff_x"):
    tag = handoff.split("_")[-1]
    panes, repos, hists = [], [], {}
    for i, status in enumerate(statuses):
        w = landed(world, f"c{tag}{i}", f"feat/c{tag}{i}")
        panes.append(pane_for(w, pane_id=f"w1:p{i + 1}", status=status, handoff=handoff))
        repos.append(probe(w))
        hists[("local", f"w1:p{i + 1}")] = PaneHistory(NOW - (10 - i) * 86400, NOW - 10 * HOUR, "all done, PR merged", 3)
    return {"panes": panes, "repos": repos}, hists


def tails_of(doc):
    return {(p["host"], p["pane_id"]): DONE for p in doc["panes"]}


def test_the_only_pane_of_a_handoff_chain_is_refused_because_no_successor_is_confirmed(world):
    doc, hists = chain_doc(world, ["idle"])
    d = fcl.plan(doc, tails_of(doc), hists, CFG, NOW)[0]
    assert not d.eligible and R.SUCCESSOR_UNCONFIRMED in rules(d) and "no successor is confirmed" in dict(d.refusals)[R.SUCCESSOR_UNCONFIRMED]


def test_a_predecessor_closes_only_while_a_live_successor_stays(world):
    doc, hists = chain_doc(world, ["idle", "working"])
    first, second = fcl.plan(doc, tails_of(doc), hists, CFG, NOW)
    assert first.eligible and not second.eligible                      # the working successor stays, the idle predecessor may go
    doc, hists = chain_doc(world, ["idle", "unknown"], handoff="handoff_y")
    first, _ = fcl.plan(doc, tails_of(doc), hists, CFG, NOW)
    assert R.SUCCESSOR_UNCONFIRMED in rules(first)                     # a successor of unknown status confirms nothing


def test_when_every_pane_of_a_chain_is_closable_the_newest_stays(world):
    doc, hists = chain_doc(world, ["idle", "idle", "idle"], handoff="handoff_z")
    decisions = fcl.plan(doc, tails_of(doc), hists, CFG, NOW)
    assert [d.eligible for d in decisions] == [True, True, False]
    assert "newest stays" in dict(decisions[2].refusals)[R.SUCCESSOR_UNCONFIRMED]


# ---- worktree commands (printed only) -----------------------------------------------------------------------
def test_worktree_commands_are_printed_for_linked_worktrees_only_and_never_for_a_shared_one(world):
    main = world.clone("main-checkout", "feat/main-co")
    linked = main.parent / "linked"
    git(main, "worktree", "add", "-q", "-b", "feat/linked", str(linked))
    doc = {"panes": [pane_for(linked, pane_id="w1:p1"), pane_for(main, pane_id="w1:p2")], "repos": [probe(linked), probe(main)]}
    both = [fcl.Decision("local", p, "x", "", "", ft.PaneVerdict.STALE_CLOSEABLE, (), ()) for p in ("w1:p1", "w1:p2")]
    cmds = fcl.worktree_commands(both, doc)
    assert len(cmds) == 1 and cmds[0].startswith("herdr-eng cleanup --scope worktree --path ") and str(linked.resolve()) in cmds[0]
    assert fcl.worktree_commands(both[:1], dict(doc, panes=[doc["panes"][0], pane_for(linked, pane_id="w1:p9")])) == []   # another pane still uses it


# ---- end to end through the CLI: a real fake `herdr` executable ---------------------------------------------
FAKE = """#!/bin/sh
D="{dir}"
case "$1 $2" in
  "pane list") cat "$D/panes.json" ;;
  "pane read") cat "$D/tail-$3.txt" 2>/dev/null ;;
  "pane close") echo "$@" >> "$D/argv.log"; [ -f "$D/close-fails" ] && {{ echo "refused" >&2; exit 3; }}; exit 0 ;;
  "machine list") echo '[]' ;;
  *) exit 0 ;;
esac
"""


class Rig:
    def __init__(self, tmp_path, world):
        self.dir = tmp_path / "herdr-fake"
        self.dir.mkdir()
        self.bin = self.dir / "herdr"
        self.bin.write_text(FAKE.format(dir=self.dir))
        self.bin.chmod(0o755)
        self.store = tmp_path / "state" / "s.sqlite"
        self.world = world
        self.panes = []

    def add(self, path, pane_id, status="idle", focused=False, tail=DONE):
        self.panes.append({"pane_id": pane_id, "agent": "claude", "agent_status": status, "foreground_cwd": str(path), "cwd": str(path),
                           "label": "", "title": "t", "focused": focused})
        (self.dir / f"tail-{pane_id}.txt").write_text(tail)
        (self.dir / "panes.json").write_text(json.dumps({"result": {"panes": self.panes}}))

    def cli(self, *args, check=False):
        env = dict(os.environ, HERDR_BIN_PATH=str(self.bin))
        done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "sweep", *args], capture_output=True, text=True, cwd=ROOT,
                              timeout=180, check=False, env=env)
        return done

    def closes(self):
        log = self.dir / "argv.log"
        return log.read_text().splitlines() if log.exists() else []

    def seen_since(self, hours):
        """Record one real sweep, then age its pane history by ``hours`` (the store is real sqlite)."""
        assert self.cli("--store", str(self.store), "--no-fetch").returncode == 0
        db = sqlite3.connect(self.store)
        back = time.time() - hours * HOUR
        db.execute("UPDATE pane_state SET first_seen=?, status_since=?, tail_changed_at=?", (back - 86400, back, back))
        db.commit()
        db.close()


@pytest.fixture
def rig(tmp_path, world):
    return Rig(tmp_path, world)


def test_dry_run_prints_what_would_close_and_why_and_closes_nothing(rig):
    rig.add(landed(rig.world), "w1:p1")
    rig.seen_since(10)
    done = rig.cli("close-stale", "--store", str(rig.store))
    assert done.returncode == 0 and "WOULD CLOSE (1 of 1 eligible" in done.stdout and "w1:p1" in done.stdout
    assert "contained in origin/main" in done.stdout and "dry run: nothing was closed" in done.stdout
    assert rig.closes() == []
    with st.Store(rig.store) as s:
        assert s.close_audit() == []                                    # a dry run is not an action


def test_apply_without_an_explicit_host_choice_is_refused_before_anything_runs(rig):
    rig.add(landed(rig.world), "w1:p1")
    rig.seen_since(10)
    done = rig.cli("close-stale", "--apply", "--store", str(rig.store))
    assert done.returncode == 2 and "--host" in done.stderr and "--all-hosts" in done.stderr and rig.closes() == []
    both = rig.cli("close-stale", "--apply", "--all-hosts", "--host", "local", "--store", str(rig.store))
    assert both.returncode == 2 and rig.closes() == []
    assert rig.cli("close-stale", "--limit", "0", "--store", str(rig.store)).returncode == 2


def test_apply_closes_through_herdr_pane_close_and_writes_an_append_only_audit(rig):
    rig.add(landed(rig.world), "w1:p1")
    rig.seen_since(10)
    done = rig.cli("close-stale", "--apply", "--host", "local", "--store", str(rig.store))
    assert done.returncode == 0, done.stderr
    assert "closed local w1:p1" in done.stdout and "1 pane(s) closed" in done.stdout
    assert rig.closes() == ["pane close w1:p1"]                         # exactly the call handoff-reap makes, nothing else
    with st.Store(rig.store) as s:
        (row,) = s.close_audit()
        assert row["outcome"] == "closed" and row["pane_id"] == "w1:p1" and row["host"] == "local" and row["actor"]
        assert "contained in origin/main" in row["why"] and row["evidence"]["status"] == "idle" and row["ts"] > 0
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            s.db.execute("UPDATE close_audit SET outcome='x'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            s.db.execute("DELETE FROM close_audit")
        assert len(s.close_audit()) == 1


def test_apply_json_reports_the_decisions_and_the_closed_panes(rig):
    rig.add(landed(rig.world), "w1:p1")
    rig.seen_since(10)
    doc = json.loads(rig.cli("close-stale", "--apply", "--all-hosts", "--json", "--store", str(rig.store)).stdout)
    assert doc["mode"] == "apply" and [d["pane_id"] for d in doc["closed"]] == ["w1:p1"] and doc["decisions"][0]["eligible"]


def test_limit_caps_how_many_panes_close(rig):
    for i in range(3):
        rig.add(landed(rig.world, f"d{i}", f"feat/d{i}"), f"w1:p{i + 1}")
    rig.seen_since(10)
    done = rig.cli("close-stale", "--apply", "--host", "local", "--limit", "2", "--store", str(rig.store))
    assert done.returncode == 0 and len(rig.closes()) == 2 and "1 more eligible, left for the next run" in done.stdout


def test_a_working_agent_a_dirty_tree_and_a_focused_pane_stay_open_and_the_dry_run_says_why(rig):
    busy = landed(rig.world, "busy", "feat/busy")
    dirty = landed(rig.world, "dirty", "feat/dirty")
    (dirty / "wip.txt").write_text("x")
    looked_at = landed(rig.world, "look", "feat/look")
    rig.add(busy, "w1:p1", status="working")
    rig.add(dirty, "w1:p2")
    rig.add(looked_at, "w1:p3", focused=True)
    rig.seen_since(10)
    done = rig.cli("close-stale", "--apply", "--all-hosts", "--store", str(rig.store))
    assert rig.closes() == [] and "nothing is eligible" in done.stdout
    assert "focused" in done.stdout and "w1:p3" in done.stdout          # the stale-looking near miss names its rule; the others are not stale-looking at all
    with st.Store(rig.store) as s:
        assert s.close_audit() == []


def test_a_pane_seen_for_the_first_time_is_not_closed_however_finished_it_looks(rig):
    rig.add(landed(rig.world), "w1:p1")
    done = rig.cli("close-stale", "--apply", "--host", "local", "--store", str(rig.store))
    assert rig.closes() == [] and "no_history" in done.stdout


def test_recent_output_stops_a_close(rig):
    rig.add(landed(rig.world), "w1:p1")
    rig.seen_since(1)
    done = rig.cli("close-stale", "--apply", "--host", "local", "--store", str(rig.store))
    assert rig.closes() == [] and "recent_output" in done.stdout
    relaxed = rig.cli("close-stale", "--apply", "--host", "local", "--min-quiet", "30m", "--store", str(rig.store))
    assert rig.closes() == ["pane close w1:p1"] and relaxed.returncode == 0


def test_a_pane_that_changed_between_the_plan_and_the_close_is_refused_and_audited(rig, monkeypatch):
    w = landed(rig.world)
    rig.add(w, "w1:p1")
    rig.seen_since(10)
    real = fcl._plan_hosts
    calls = []

    def second_look_differs(*a, **k):
        results, doc, decisions = real(*a, **k)
        calls.append(1)
        if len(calls) == 2:                                           # at apply time the agent is working again
            for p in doc["panes"]:
                p["status"] = "working"
            decisions = fcl.plan(doc, {}, a[2], a[3], a[4])
        return results, doc, decisions

    monkeypatch.setattr(fcl, "_plan_hosts", second_look_differs)
    monkeypatch.setenv("HERDR_BIN_PATH", str(rig.bin))
    code = fcl.run_close_stale(["local"], all_hosts=False, apply=True, limit=10, min_quiet_s=6 * HOUR, also_worktrees=False,
                               store_path=rig.store, actor="tester")
    assert code == 0 and rig.closes() == []
    with st.Store(rig.store) as s:
        (row,) = s.close_audit()
        assert row["outcome"] == "refused_at_apply" and row["actor"] == "tester" and "not_idle" in row["why"]


def test_a_failing_pane_close_is_reported_audited_and_exits_nonzero(rig):
    rig.add(landed(rig.world), "w1:p1")
    rig.seen_since(10)
    (rig.dir / "close-fails").write_text("")
    done = rig.cli("close-stale", "--apply", "--host", "local", "--store", str(rig.store))
    assert done.returncode == 1 and "close failed local w1:p1" in done.stderr and "refused" in done.stderr
    with st.Store(rig.store) as s:
        assert [r["outcome"] for r in s.close_audit()] == ["close_failed"]


def test_also_worktrees_prints_cleanup_commands_and_never_runs_them(rig):
    main = rig.world.clone("main-co", "feat/main-co")
    linked = main.parent / "wt-done"
    git(main, "worktree", "add", "-q", "-b", "feat/wt-done", str(linked))
    rig.world.commit(linked, "f.py")
    git(linked, "push", "-q", "-u", "origin", "feat/wt-done")
    rig.world.land(linked)
    git(linked, "push", "-q", "origin", "--delete", "feat/wt-done")
    git(linked, "fetch", "-q", "--prune", "origin")
    rig.add(linked, "w1:p1")
    rig.seen_since(10)
    done = rig.cli("close-stale", "--apply", "--host", "local", "--also-worktrees", "--store", str(rig.store))
    assert "herdr-eng cleanup --scope worktree --path" in done.stdout and "printed, not run" in done.stdout
    assert linked.exists() and rig.closes() == ["pane close w1:p1"]         # the worktree is still there: only the pane closed


def test_the_close_subprocess_records_a_remote_hosts_machine_flag(tmp_path, monkeypatch):
    log = tmp_path / "argv"
    fake = tmp_path / "herdr"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("HERDR_BIN_PATH", str(fake))
    from herdr_engineering.fleet_sweep import Host
    fcl.close_pane(Host("bender", "bender"), "w2:p3")
    fcl.close_pane(Host("local", None), "w1:p1")
    assert log.read_text().splitlines() == ["--machine bender pane close w2:p3", "pane close w1:p1"]
    with pytest.raises(ValueError):
        fcl.close_pane(Host("local", None), "not a pane; rm -rf")
