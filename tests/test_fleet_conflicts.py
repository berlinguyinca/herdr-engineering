"""Conflict detection over real git branches: overlapping files, lockfiles, numbered migrations, shared branches, stacked PRs."""
from herdr_engineering import fleet_conflicts as fc
from herdr_engineering.fleet_conflicts import ConflictKind as K
from tests.fleet_world import pane_for, probe, with_pr


def doc_of(*checkouts, extra_repos=()):
    """checkouts: (path, pane_id). One pane per checkout; repo facts from the real probe."""
    panes = [pane_for(p, pane_id=pid) for p, pid in checkouts]
    repos = [probe(p) for p, _ in checkouts] + list(extra_repos)
    return {"panes": panes, "repos": repos}


def by_kind(conflicts, kind):
    return [c for c in conflicts if c.kind is kind]


def test_two_branches_changing_the_same_files_overlap_and_are_ranked_by_size(world):
    a, b, c = world.clone("a", "feat/a"), world.clone("b", "feat/b"), world.clone("c", "feat/c")
    for p in (a, b):
        world.commit(p, "src/shared.py", p.name)
        world.commit(p, "src/also.py", p.name)
    world.commit(a, "only_a.py")
    world.commit(c, "src/shared.py", "c")                      # overlaps a and b on one file only
    found = fc.find_conflicts(doc_of((a, "w1:p1"), (b, "w1:p2"), (c, "w1:p3")))
    overlaps = by_kind(found, K.FILE_OVERLAP)
    assert [o.size for o in overlaps] == [2, 1, 1]               # biggest first
    top = overlaps[0]
    assert set(top.files) == {"src/shared.py", "src/also.py"} and top.branches == ("local:feat/a", "local:feat/b")
    assert top.panes == ("local/w1:p1", "local/w1:p2") and "rebase" in top.suggestion and "feat/a" in top.detail


def test_disjoint_branches_and_the_default_branch_do_not_conflict(world):
    a, b = world.clone("a", "feat/a"), world.clone("b", "feat/b")
    world.commit(a, "one.py")
    world.commit(b, "two.py")
    main = world.clone("m")
    assert fc.find_conflicts(doc_of((a, "w1:p1"), (b, "w1:p2"), (main, "w1:p3"))) == []
    assert fc.render_conflicts([]) == "conflicts: none between live panes"


def test_a_lockfile_changed_on_two_branches_says_regenerate_not_merge(world):
    a, b = world.clone("a", "feat/a"), world.clone("b", "feat/b")
    world.commit(a, "package-lock.json", "{}")
    world.commit(b, "package-lock.json", '{"x":1}')
    found = fc.find_conflicts(doc_of((a, "w1:p1"), (b, "w1:p2")))
    assert [c.kind for c in found] == [K.LOCKFILE] and "regenerate" in found[0].suggestion       # not also a plain file overlap


def test_numbered_migrations_with_the_same_number_collide_even_with_different_names(world):
    a, b = world.clone("a", "feat/a"), world.clone("b", "feat/b")
    world.commit(a, "db/migrations/0044_add_users.sql")
    world.commit(b, "db/migrations/0044_add_orders.sql")
    world.commit(b, "db/migrations/0045_more.sql")
    found = fc.find_conflicts(doc_of((a, "w1:p1"), (b, "w1:p2")))
    clash = by_kind(found, K.NUMBER_COLLISION)
    assert len(clash) == 1 and clash[0].size == 1 and "44" in clash[0].detail and "renumber" in clash[0].suggestion
    assert fc.migration_key("db/migrations/0044_x.sql") == ("db/migrations", 44) and fc.migration_key("src/0044_x.py") is None
    assert fc.migration_key("db/migrations/V12__flyway.sql") == ("db/migrations", 12)


def test_the_same_branch_checked_out_twice_is_one_conflict_not_a_divergence(world):
    a = world.clone("a", "feat/a")
    world.commit(a, "f.py")
    world.publish(a)
    b = world.clone("b")
    import subprocess
    subprocess.run(["git", "-C", str(b), "checkout", "-q", "-B", "feat/a", "origin/feat/a"], check=True, capture_output=True)
    found = fc.find_conflicts(doc_of((a, "w1:p1"), (b, "w1:p2")))
    assert [c.kind for c in found] == [K.SAME_BRANCH] and found[0].size == 2 and found[0].branches == ("feat/a",)


def test_a_stacked_pr_whose_base_left_origin_must_be_retargeted(world):
    a = world.clone("a", "feat/stack")
    world.commit(a, "f.py")
    stacked = with_pr(probe(a), "OPEN", base="feat/base", base_gone=True)
    doc = {"panes": [pane_for(a)], "repos": [stacked]}
    found = fc.find_conflicts(doc)
    assert [c.kind for c in found] == [K.STACKED_RETARGET] and "retarget PR #12 to main" in found[0].suggestion
    plain = {"panes": [pane_for(a)], "repos": [with_pr(probe(a), "OPEN")]}
    assert fc.find_conflicts(plain) == []                        # an open PR on the default branch is not stacked


def test_a_stacked_pr_whose_base_pr_merged_is_flagged(world):
    base, top = world.clone("base", "feat/base"), world.clone("top", "feat/top")
    world.commit(base, "b.py")
    world.commit(top, "t.py")
    doc = {"panes": [pane_for(base, pane_id="w1:p1"), pane_for(top, pane_id="w1:p2")],
           "repos": [with_pr(probe(base), "MERGED", number=3), with_pr(probe(top), "OPEN", number=4, base="feat/base")]}
    found = fc.find_conflicts(doc)
    assert [c.kind for c in found] == [K.STACKED_RETARGET] and "#4" in found[0].detail


def test_only_repos_with_live_panes_count_and_hosts_share_a_family_by_origin(world):
    a, b = world.clone("a", "feat/a"), world.clone("b", "feat/b")
    world.commit(a, "x.py")
    world.commit(b, "x.py", "2")
    remote = dict(probe(b, host="bender"), toplevel="/srv/b", common_dir="/srv/b/.git")      # same origin URL, other machine
    doc = {"panes": [pane_for(a, pane_id="w1:p1"), dict(pane_for(b, pane_id="w2:p1", host="bender"), repo="/srv/b")], "repos": [probe(a), remote,
           dict(probe(b), toplevel="/nowhere")]}
    found = fc.find_conflicts(doc)
    assert [c.kind for c in found] == [K.FILE_OVERLAP] and found[0].hosts == frozenset({"local", "bender"})
    assert fc.family_of({"origin_url": "git@github.com:Org/Repo.git"}) == fc.family_of({"origin_url": "https://github.com/org/repo"})
    assert fc.family_of({"host": "h", "common_dir": "/x/.git"}) == "h:/x/.git"


def test_conflicts_round_trip_and_render_groups_them(world):
    a, b = world.clone("a", "feat/a"), world.clone("b", "feat/b")
    world.commit(a, "x.py")
    world.commit(b, "x.py", "2")
    found = fc.find_conflicts(doc_of((a, "w1:p1"), (b, "w1:p2")))
    assert [fc.Conflict.from_dict(c.to_dict()) for c in found] == found
    text = fc.render_conflicts(found)
    assert "[file_overlap]" in text and "suggest:" in text and "nothing was changed" in text
