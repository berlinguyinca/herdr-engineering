"""What the terminal gateway reads from the harnesses' session records, on synthetic files under a temporary home."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from herdr_engineering import terminal_gateway_sessions as sessions

SID = "0f2b7c1e-1111-4222-8333-944445555666"


def write(path: Path, *records: object, age: float = 0.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{r if isinstance(r, str) else json.dumps(r)}\n" for r in records))
    if age:
        os.utime(path, (time.time() - age,) * 2)
    return path


def assistant(model: str, **extra) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "model": model, "content": [], **extra}}


def claude_session(home: Path, *records: object) -> Path:
    return write(home / f".claude/projects/-work/{SID}.jsonl", *records)


def by_id(value: str = SID) -> dict:
    return {"source": "herdr", "kind": "id", "value": value}


def by_path(path: Path) -> dict:
    return {"source": "herdr", "kind": "path", "value": str(path)}


def facts(home: Path, agent: str | None, session: dict | None) -> dict:
    return sessions.SessionReader(home).facts(agent, session)


NOTHING = {"model": None, "provider": None, "changed_at": None, "subagents": []}


def test_claude_model_is_the_last_answering_one(tmp_path):
    path = claude_session(tmp_path, assistant("claude-old"), assistant("claude-sonnet-5-6"), assistant("<synthetic>"),
                          {"type": "user", "message": {"role": "user", "content": "secret prompt"}},
                          {**assistant("claude-side"), "isSidechain": True}, "not json")
    got = facts(tmp_path, "claude", by_id())
    assert (got["model"], got["provider"], got["changed_at"]) == ("claude-sonnet-5-6", "anthropic", path.stat().st_mtime)
    assert got["subagents"] == [] and "secret" not in json.dumps(got)


def test_a_model_far_from_the_end_is_found_and_only_a_bounded_tail_is_read(tmp_path):
    filler = {"type": "user", "message": {"role": "user", "content": "x" * 100_000}}
    claude_session(tmp_path, assistant("claude-far"), *[filler] * 10)
    assert facts(tmp_path, "claude", by_id())["model"] == "claude-far"
    claude_session(tmp_path, assistant("claude-too-far"), *[filler] * 60)
    assert facts(tmp_path, "claude", by_id())["model"] is None


def test_pi_records_its_provider(tmp_path):
    path = write(tmp_path / ".pi/agent/sessions/--work--/2026_s.jsonl", {"type": "session"},
                 {"type": "message", "message": {"role": "assistant", "model": "qwen4", "provider": "metabolomics"}})
    got = facts(tmp_path, "pi", by_path(path))
    assert (got["model"], got["provider"]) == ("qwen4", "metabolomics")


def test_codex_model_and_provider(tmp_path):
    write(tmp_path / f".codex/sessions/2026/12/26/rollout-x-{SID}.jsonl",
          {"type": "session_meta", "payload": {"id": SID, "model_provider": "azure", "base_instructions": "y" * 50_000}},
          {"type": "turn_context", "payload": {"model": "gpt-9"}})
    got = facts(tmp_path, "codex", by_id())
    assert (got["model"], got["provider"]) == ("gpt-9", "azure")
    other = "11111111-2222-4333-8444-555555555555"
    write(tmp_path / f".codex/sessions/2026/rollout-x-{other}.jsonl", {"type": "turn_context", "payload": {"model": "gpt-9"}})
    assert facts(tmp_path, "codex", by_id(other))["provider"] == "openai"


def test_opencode_reads_its_database(tmp_path):
    db = tmp_path / ".local/share/opencode/opencode.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("create table session (id text, time_updated integer)")
    con.execute("create table message (session_id text, time_created integer, data text)")
    con.execute("insert into session values ('ses_1', 1790000000000)")
    con.execute("insert into message values ('ses_1', 1, ?)", (json.dumps({"role": "assistant", "modelID": "m1", "providerID": "p1"}),))
    con.execute("insert into message values ('ses_1', 2, ?)", (json.dumps({"role": "user"}),))
    con.commit()
    con.close()
    assert facts(tmp_path, "opencode", by_id("ses_1")) == {"model": "m1", "provider": "p1", "changed_at": 1790000000.0, "subagents": []}
    assert facts(tmp_path, "opencode", by_id("ses_other")) == NOTHING


@pytest.mark.parametrize("value", ["../../../etc/passwd", "*", "a/b", "..", "-x", "", "a" * 300])
def test_a_session_id_cannot_leave_the_store(value, tmp_path):
    claude_session(tmp_path, assistant("m"))
    write(tmp_path / ".claude/outside.jsonl", assistant("leak"))
    assert facts(tmp_path, "claude", by_id(value)) == NOTHING


def test_a_session_path_must_stay_inside_its_own_store(tmp_path):
    outside = write(tmp_path / "elsewhere.jsonl", {"message": {"role": "assistant", "model": "leak"}})
    store = tmp_path / ".pi/agent/sessions/--w--"
    store.mkdir(parents=True)
    (store / "link.jsonl").symlink_to(outside)
    claude = claude_session(tmp_path, assistant("claude-in-the-wrong-store"))
    for path in (outside, store / "link.jsonl", store / "../../../../elsewhere.jsonl", claude, Path("relative.jsonl")):
        assert facts(tmp_path, "pi", by_path(path)) == NOTHING, path


@pytest.mark.parametrize(("agent", "session"), [
    (None, by_id()), ("vim", by_id()), ("claude", None), ("claude", {"kind": "id"}), ("claude", "text"), ("claude", by_id())])
def test_unknown_or_missing_is_null(agent, session, tmp_path):
    assert facts(tmp_path, agent, session) == NOTHING


def subagent(home: Path, name: str, meta: dict | str, *records: object, age: float = 0.0) -> Path:
    folder = home / f".claude/projects/-work/{SID}/subagents"
    write(folder / f"agent-{name}.meta.json", meta, age=age)
    return write(folder / f"agent-{name}.jsonl", *records, age=age)


def test_claude_subagents(tmp_path):
    claude_session(tmp_path, assistant("m"))
    running = subagent(tmp_path, "a1", {"agentType": "executor", "description": "build it", "model": "sonnet"},
                       {**assistant("claude-sonnet-5-6"), "isSidechain": True})
    subagent(tmp_path, "a2", {"agentType": "explore", "model": "haiku", "finished": True}, age=30)
    subagent(tmp_path, "a3", "not json", age=3600)
    subagent(tmp_path, "a4", {"description": "yesterday"}, age=90_000)
    got = facts(tmp_path, "claude", by_id())["subagents"]
    assert [s["id"] for s in got] == ["a1", "a2", "a3"]  # newest first, nothing older than a day
    assert got[0] == {"id": "a1", "label": "build it", "model": "claude-sonnet-5-6", "changed_at": running.stat().st_mtime, "active": True}
    assert (got[1]["label"], got[1]["model"], got[1]["active"]) == ("explore", "haiku", False)
    assert (got[2]["label"], got[2]["model"], got[2]["active"]) == (None, None, False)


def test_at_most_twenty_subagents_and_no_symlinked_ones(tmp_path):
    claude_session(tmp_path, assistant("m"))
    for n in range(25):
        subagent(tmp_path, f"a{n:02}", {"description": "d\x1b" * 500}, age=n)
    outside = write(tmp_path / "outside.jsonl", assistant("leak"))
    (tmp_path / f".claude/projects/-work/{SID}/subagents/agent-link.jsonl").symlink_to(outside)
    got = facts(tmp_path, "claude", by_id())["subagents"]
    assert [s["id"] for s in got] == [f"a{n:02}" for n in range(20)]
    assert len(got[0]["label"]) <= 200 and "\x1b" not in got[0]["label"]


def test_a_changed_file_is_read_again_and_an_unchanged_one_is_not(tmp_path, monkeypatch):
    path = claude_session(tmp_path, assistant("one"))
    reader, reads = sessions.SessionReader(tmp_path), []
    real = sessions._tail
    monkeypatch.setattr(sessions, "_tail", lambda p, n: reads.append(p) or real(p, n))
    assert reader.facts("claude", by_id())["model"] == reader.facts("claude", by_id())["model"] == "one"
    assert len(reads) == 1
    write(path, assistant("one"), assistant("two-longer"))
    assert reader.facts("claude", by_id())["model"] == "two-longer" and len(reads) == 2


def test_overview_passes_on_only_the_contract_fields(tmp_path):
    claude_session(tmp_path, assistant("m"))
    rect = {"x": 0, "y": 0, "width": 8, "height": 4}
    snapshot = {
        "workspaces": [{"workspace_id": "w1", "label": "l", "number": 1, "active_tab_id": "w1:t1", "focused": True}],
        "tabs": [{"tab_id": "w1:t1", "workspace_id": "w1", "label": "1", "number": 1, "pane_count": 1}],
        "layouts": [{"tab_id": "w1:t1", "zoomed": False, "area": rect, "splits": [],
                     "panes": [{"pane_id": "w1:p1", "focused": True, "rect": rect}]}],
        "panes": [{"pane_id": "w1:p1", "terminal_id": "term_1", "tab_id": "w1:t1", "workspace_id": "w1", "agent": "claude",
                   "agent_status": "idle", "cwd": "/work", "focused": True, "terminal_title_stripped": "stripped",
                   "tokens": {"secret": 1}, "agent_session": by_id()},
                  {"pane_id": "w1:p2", "title": "own", "terminal_title_stripped": "stripped", "agent_session": by_id()}],
    }
    got = sessions.overview(snapshot, sessions.SessionReader(tmp_path))
    assert got["workspaces"] == [{"workspace_id": "w1", "label": "l", "number": 1, "active_tab_id": "w1:t1"}]
    assert got["tabs"] == [{"tab_id": "w1:t1", "workspace_id": "w1", "label": "1", "number": 1}]
    assert got["layouts"] == [{"tab_id": "w1:t1", "zoomed": False, "area": rect, "panes": [{"pane_id": "w1:p1", "rect": rect}]}]
    first, second = got["panes"]
    assert set(first) == {"session_key", "pane_id", "terminal_id", "tab_id", "workspace_id", "agent", "agent_status", "label", "title", "cwd",
                          "focused", "model", "provider", "changed_at", "parent_pane_id", "subagents"}
    assert (first["model"], first["title"], first["label"], first["parent_pane_id"]) == ("m", "stripped", None, None)
    assert (second["title"], second["model"], second["subagents"]) == ("own", None, [])


def test_a_failing_reader_never_fails_the_overview(tmp_path, monkeypatch):
    def broken(self, agent, session):
        raise RuntimeError("boom")
    monkeypatch.setattr(sessions.SessionReader, "_read", broken)
    got = sessions.overview({"panes": [{"pane_id": "w1:p1", "agent": "claude", "agent_session": by_id()}, "junk"]},
                            sessions.SessionReader(tmp_path))
    assert got["panes"][0]["model"] is None and len(got["panes"]) == 1
    assert got["workspaces"] == got["tabs"] == got["layouts"] == []


def test_old_files_are_removed_and_a_full_store_refuses(tmp_path, monkeypatch):
    first = Path(sessions.save_file("a.txt", b"12345", tmp_path))
    store = first.parents[1]
    (store / "notes").mkdir()  # not ours
    for folder in (first.parent, store / "notes"):
        os.utime(folder, (0, 0))
    second = Path(sessions.save_file("b.txt", b"12345", tmp_path))
    assert not first.exists() and second.exists() and (store / "notes").exists()
    monkeypatch.setattr(sessions, "MAX_STORED_BYTES", 9)
    with pytest.raises(sessions.StoreFull):
        sessions.save_file("c.txt", b"12345", tmp_path)
    assert second.exists()


def test_session_key_distinguishes_replacements_without_exposing_ids_or_paths(tmp_path):
    reader = sessions.SessionReader(tmp_path)

    def key(value, agent="claude", kind="id"):
        item = {"agent": agent, "agent_session": {"kind": kind, "value": value}}
        return sessions.overview({"panes": [item]}, reader)["panes"][0].get("session_key")

    first = key("private-session")
    assert first and first == key("private-session")
    assert first != key("replacement") and first != key("private-session", "codex")
    assert "private" not in first and "private" not in key("/private/example.jsonl", kind="path")
    assert key("") is None and key(None) is None and key("x", kind="unknown") is None
