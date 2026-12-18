import dataclasses
import json
import subprocess
import time
from pathlib import Path

from herdr_engineering.supervisor.context import (
    ContextStore,
    branch_of_pane,
    load_context,
    read_branch,
)
from herdr_engineering.supervisor.models import ContextRecord, Harness, PaneRef

SESSION = "11111111-2222-3333-4444-555555555555"


def pane(cwd: str, machine: str = "local", session: str | None = SESSION) -> PaneRef:
    return PaneRef(machine, "w1:p1", "claude", Harness.CLAUDE, cwd, "t", "idle", session_id=session)


def write_claude_session(home: Path, cwd: str) -> None:
    folder = home / ".claude" / "projects" / "-proj"
    folder.mkdir(parents=True)
    rows = [
        {"type": "user", "timestamp": "2026-12-01T10:00:00Z", "cwd": cwd,
         "message": {"role": "user", "content": "Continuing from the previous handoff: finish the parser fix. Details follow."}},
        {"type": "assistant", "timestamp": "2026-12-01T10:01:00Z", "cwd": cwd,
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "Opened https://github.com/acme/widgets/pull/42 for review. All tests pass. Waiting for CI."}]}},
    ]
    (folder / f"{SESSION}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def git_repo(path: Path, branch: str) -> None:
    path.mkdir(parents=True)
    for args in (["init", "-q", "-b", branch], ["-c", "user.email=a@b.c", "-c", "user.name=n", "commit", "-q",
                                                  "--allow-empty", "-m", "init"]):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def test_load_context_from_a_real_session_record(tmp_path):
    repo = tmp_path / "work" / "widgets"
    git_repo(repo, "feat/parser")
    home = tmp_path / "home"
    write_claude_session(home, str(repo))
    record = load_context(pane(str(repo)), home=home)
    assert record is not None
    assert record.objective and record.objective.startswith("Continuing from the previous handoff")
    assert record.repo == "widgets" and record.branch == "feat/parser"
    assert record.pr_links == ("https://github.com/acme/widgets/pull/42",)
    assert record.handed_off_from and "handoff" in record.handed_off_from
    assert record.last_assistant_sentence == "Waiting for CI."
    assert record.drift_note is None


def test_drift_note_when_session_cwd_differs_from_pane(tmp_path):
    home = tmp_path / "home"
    write_claude_session(home, "/elsewhere/other")
    record = load_context(pane(str(tmp_path)), home=home)
    assert record is not None and record.drift_note and "/elsewhere/other" in record.drift_note


def test_remote_or_unreadable_session_gets_a_note_not_an_error(tmp_path):
    remote = load_context(pane("/home/x", machine="bender"), home=tmp_path)
    assert remote is not None and remote.objective is None and "not readable" in (remote.drift_note or "")
    missing = load_context(pane(str(tmp_path)), home=tmp_path)
    assert missing is not None and missing.objective is None
    assert load_context(pane(str(tmp_path), session=None), home=tmp_path) is None


def test_cache_hits_within_ttl_and_refreshes_after(tmp_path):
    calls: list[str] = []
    now = [1000.0]

    def loader(p: PaneRef) -> ContextRecord | None:
        calls.append(p.key)
        return ContextRecord(f"obj{len(calls)}", "r", "b", ("https://github.com/a/b/pull/1",), None, "done.")

    store = ContextStore(tmp_path / "cache", ttl_s=60, clock=lambda: now[0], loader=loader)
    first = store.get(pane("/x"))
    assert store.get(pane("/x")) == first and len(calls) == 1
    # a fresh store on the same directory reads the file, not the transcript
    assert ContextStore(tmp_path / "cache", ttl_s=60, clock=lambda: now[0], loader=loader).get(pane("/x")) == first
    assert len(calls) == 1
    now[0] += 61
    refreshed = store.get(pane("/x"))
    assert len(calls) == 2 and refreshed is not None and refreshed.objective == "obj2"
    assert any((tmp_path / "cache").iterdir())


def test_cache_remembers_a_miss_and_survives_a_corrupt_file(tmp_path):
    calls = []
    store = ContextStore(tmp_path, ttl_s=60, loader=lambda p: calls.append(1))
    assert store.get(pane("/x")) is None and store.get(pane("/x")) is None and len(calls) == 1
    for f in tmp_path.iterdir():
        f.write_text("{broken")
    assert store.get(pane("/x")) is None and len(calls) == 2


def test_pane_without_session_is_never_cached(tmp_path):
    calls = []
    store = ContextStore(tmp_path, loader=lambda p: calls.append(1))
    assert store.get(pane("/x", session=None)) is None and not calls


def test_read_branch_is_live_and_a_record_carries_when_its_branch_was_read(tmp_path):
    repo = tmp_path / "work" / "widgets"
    git_repo(repo, "feat/parser")
    before = time.time()
    record = load_context(pane(str(repo)), home=tmp_path / "home")
    assert record is not None and record.branch_read_at is not None and before <= record.branch_read_at <= time.time()
    assert read_branch(str(repo)) == "feat/parser"
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "-c", "feat/other"], check=True, capture_output=True)
    assert read_branch(str(repo)) == "feat/other"
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "--detach"], check=True, capture_output=True)
    assert read_branch(str(repo)) is None
    assert read_branch(str(tmp_path / "missing")) is None


def test_branch_of_pane_reads_only_local_panes_with_a_checkout(tmp_path):
    repo = tmp_path / "w"
    git_repo(repo, "feat/q")
    assert branch_of_pane(pane(str(repo))) == "feat/q"
    assert branch_of_pane(pane(str(repo), machine="bender")) is None
    assert branch_of_pane(pane(None)) is None


def test_branch_of_pane_follows_the_foreground_checkout_and_refuses_one_that_disagrees(tmp_path):
    repo = tmp_path / "w"
    git_repo(repo, "feat/q")
    sub = repo / "pkg"
    sub.mkdir()
    nested = repo / "vendor"
    git_repo(nested, "main")
    outside = tmp_path / "elsewhere"
    git_repo(outside, "feat/q")
    base = pane(str(repo))
    assert branch_of_pane(dataclasses.replace(base, foreground_cwd=str(sub))) == "feat/q"
    assert branch_of_pane(dataclasses.replace(base, foreground_cwd=str(nested))) is None  # nested repo on main
    assert branch_of_pane(dataclasses.replace(base, foreground_cwd=str(outside))) is None  # not under the pane's cwd
    assert branch_of_pane(dataclasses.replace(base, foreground_cwd=str(tmp_path / "gone"))) is None


def test_branch_of_pane_refuses_a_nested_repo_on_the_same_branch(tmp_path):
    repo = tmp_path / "w"
    git_repo(repo, "feat/q")
    nested = repo / "vendor" / "lib"
    git_repo(nested, "feat/q")
    base = pane(str(repo))
    assert branch_of_pane(dataclasses.replace(base, foreground_cwd=str(nested))) is None
    sub = repo / "pkg"
    sub.mkdir()
    assert branch_of_pane(dataclasses.replace(base, foreground_cwd=str(sub))) == "feat/q"
