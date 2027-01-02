"""The conversation as text, from invented records in each harness's format, and its route."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

from herdr_engineering import terminal_gateway_conversation as conversation  # noqa: E402
from herdr_engineering.terminal_gateway_sessions import SessionReader  # noqa: E402
from tests.test_terminal_gateway_sessions import SID, by_id, by_path, write  # noqa: E402

ROOT = Path(__file__).parents[1]
AT = "2026-12-01T10:00:00.000Z"
EPOCH = 1796119200.0


def user(content, uuid="u1", **extra) -> dict:
    return {"type": "user", "uuid": uuid, "timestamp": AT, "message": {"role": "user", "content": content}, **extra}


def said(content, mid="m1", uuid="a1", **extra) -> dict:
    return {"type": "assistant", "uuid": uuid, "timestamp": AT,
            "message": {"role": "assistant", "id": mid, "model": "claude-x", "content": content}, **extra}


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def read(home: Path, agent: str, session: dict, limit: int = 30) -> dict | None:
    return conversation.conversation(SessionReader(home), agent, session, limit)


def claude(home: Path, *records) -> Path:
    return write(home / f".claude/projects/-work/{SID}.jsonl", *records)


def spoken(found: dict) -> list[tuple[str, str]]:
    return [(m["role"], m["text"]) for m in found["messages"]]


def test_claude_keeps_only_what_a_person_wrote_and_what_the_agent_said(tmp_path):
    claude(
        tmp_path,
        user("fix the bug", origin={"kind": "human"}, promptSource="typed"),
        said([{"type": "thinking", "thinking": "hmm"}], uuid="a0"),
        said([text("Looking.")], uuid="a1"),
        said([{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}], uuid="a2"),
        user([{"type": "tool_result", "tool_use_id": "t", "content": "output"}], uuid="u2", toolUseResult={"x": 1}),
        said([text("Done.")], uuid="a3"),
        user("meta", uuid="u3", isMeta=True),
        user("<system-reminder>\nremember\n</system-reminder>", uuid="u4"),
        user("<command-name>/clear</command-name>\n<command-args></command-args>", uuid="u5"),
        user("<local-command-stdout>ok</local-command-stdout>", uuid="u6"),
        user("This session is being continued", uuid="u7", isCompactSummary=True),
        user([text("[Request interrupted by user]")], uuid="u8"),
        user("<task-notification>x</task-notification>", uuid="u9", origin={"kind": "task-notification"}, promptSource="system"),
        user("another agent says", uuid="u10", origin={"kind": "peer"}, promptSource="system"),
        user("subagent prompt", uuid="u11", isSidechain=True),
        said([text("subagent answer")], mid="m9", uuid="a9", isSidechain=True),
        user([text("<system-reminder>r</system-reminder>\nand this <div> too"), {"type": "image", "source": {}}], uuid="u12"),
        user('<pasted_content id="1">\nthe log\n</pasted_content id="1">\nwhy?', uuid="u13", origin={"kind": "human"}),
        {"type": "attachment", "uuid": "q1", "timestamp": AT, "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"}, "prompt": "typed while busy"}},
        {"type": "attachment", "uuid": "q2", "timestamp": AT, "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "peer"}, "isMeta": True, "prompt": "not a person"}},
        {"type": "attachment", "uuid": "q3", "timestamp": AT, "attachment": {
            "type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification/>"}},
        {"type": "system", "subtype": "compact_boundary"}, "not json",
    )
    found = read(tmp_path, "claude", by_id())
    assert spoken(found) == [("user", "fix the bug"), ("assistant", "Looking.\n\nDone."), ("user", "and this <div> too"),
                             ("user", "the log\n\nwhy?"), ("user", "typed while busy")]
    assert found["more"] is False
    assert found["messages"][0] == {"id": "u1", "role": "user", "text": "fix the bug", "at": EPOCH}
    assert found["messages"][1]["id"] == "m1"


def notice(content, uuid, level, **extra) -> dict:
    return {"type": "system", "subtype": "informational", "uuid": uuid, "timestamp": AT, "level": level, "content": content, **extra}


def test_claude_says_why_it_stopped(tmp_path):
    limit = "You've hit your weekly limit \u00b7 resets 10am"
    claude(
        tmp_path,
        user("what next?"),
        said([{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}], uuid="a0"),
        said([text(limit)], mid="m8", uuid="a8", isApiErrorMessage=True, error="rate_limit"),
        notice("Usage limit reached \u00b7 continuing automatically at 10am", "n1", "notice"),
        notice("Unknown command: /nosuch", "n2", "warning"),
        notice("Compacted while idle", "n3", "notice"),
        notice("not for a person", "n4", "warning", isMeta=True),
        notice("a subagent's", "n5", "warning", isSidechain=True),
        notice(None, "n6", "warning"),
        said([text("No response requested.")], mid="m9", uuid="a9", isApiErrorMessage=False)
        | {"message": {"id": "m9", "model": "<synthetic>", "content": [text("No response requested.")]}},
    )
    found = read(tmp_path, "claude", by_id())
    assert found is not None
    assert [(m["role"], m["text"], m.get("notice")) for m in found["messages"]] == [
        ("user", "what next?", None),
        ("assistant", limit, True),
        ("assistant", "Usage limit reached \u00b7 continuing automatically at 10am", True),
        ("assistant", "Unknown command: /nosuch", True),
    ]
    assert all("work" not in m for m in found["messages"])


def test_codex(tmp_path):
    def message(role, value, **extra):
        kind = "output_text" if role == "assistant" else "input_text"
        return {"timestamp": AT, "type": "response_item", "payload": {
            "type": "message", "role": role, "content": [{"type": kind, "text": value}], **extra}}
    pictured = message("user", "look")
    pictured["payload"]["content"] = [{"type": "input_text", "text": "<image name=[Image #1]>"}, {"type": "input_image"},
                                      {"type": "input_text", "text": "</image>"}, {"type": "input_text", "text": "look"}]
    write(tmp_path / f".codex/sessions/2026/rollout-x-{SID}.jsonl",
          {"type": "session_meta", "payload": {"id": SID}},
          message("developer", "rules"), message("user", "# AGENTS.md instructions for /x\n..."),
          message("user", "<environment_context>\n</environment_context>"), message("user", "hello", id="msg_1"),
          {"timestamp": AT, "type": "response_item", "payload": {"type": "reasoning", "summary": []}},
          {"timestamp": AT, "type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{}"}},
          {"timestamp": AT, "type": "response_item", "payload": {"type": "agent_message", "content": [{"type": "input_text", "text": "child"}]}},
          message("assistant", "working on it", id="msg_2", phase="commentary"), message("assistant", "done", id="msg_3"),
          message("user", "<turn_aborted>\n</turn_aborted>"), pictured)
    found = read(tmp_path, "codex", by_id())
    assert spoken(found) == [("user", "hello"), ("assistant", "working on it"), ("assistant", "done"), ("user", "look")]
    assert [m["id"] for m in found["messages"][:3]] == ["msg_1", "msg_2", "msg_3"] and found["messages"][3]["id"]
    assert found["messages"][0]["at"] == EPOCH


def test_pi(tmp_path):
    def message(role, content, rid):
        return {"type": "message", "id": rid, "timestamp": AT, "message": {"role": role, "content": content}}
    path = write(tmp_path / ".pi/agent/sessions/--work--/2026_s.jsonl", {"type": "session", "id": "s"},
                 message("system", "rules", "0"), message("user", [text("hi")], "1"),
                 message("assistant", [{"type": "thinking", "thinking": "x"}, text("hello"), {"type": "toolCall", "name": "bash"}], "2"),
                 message("toolResult", [text("out")], "3"), {"type": "compaction", "summary": "s"},
                 {"type": "custom_message", "content": "note"}, message("assistant", [], "4"))
    assert read(tmp_path, "pi", by_path(path))["messages"][1]["work"] == {"commands": 1}
    assert spoken(read(tmp_path, "pi", by_path(path))) == [("user", "hi"), ("assistant", "hello")]


def test_opencode(tmp_path):
    db = tmp_path / ".local/share/opencode/opencode.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("create table session (id text, time_updated integer)")
    con.execute("create table message (id text, session_id text, time_created integer, data text)")
    con.execute("create table part (id text, message_id text, session_id text, time_created integer, data text)")
    con.execute("insert into session values ('ses_1', 1)")

    def add(mid, role, *parts, **info):
        con.execute("insert into message values (?, 'ses_1', ?, ?)", (mid, 1796119200000, json.dumps({"role": role, **info})))
        for n, part in enumerate(parts):
            con.execute("insert into part values (?, ?, 'ses_1', ?, ?)", (f"{mid}{n}", mid, n, json.dumps(part)))
    add("m1", "user", text("question"), {**text("injected"), "synthetic": True}, {"type": "file"})
    add("m2", "assistant", {"type": "reasoning", "text": "x"}, text("answer"), {"type": "tool", "tool": "bash"})
    add("m3", "assistant", text("the summary"), summary=True, mode="compaction")
    add("m4", "assistant", {"type": "step-finish"})
    con.commit()
    con.close()
    found = read(tmp_path, "opencode", by_id("ses_1"))
    assert found["messages"][1]["work"] == {"commands": 1}
    assert spoken(found) == [("user", "question"), ("assistant", "answer")] and found["messages"][0]["at"] == EPOCH
    assert read(tmp_path, "opencode", by_id("ses_1"), 1) == {"messages": found["messages"][1:], "more": True}
    assert read(tmp_path, "opencode", by_id("ses_none")) is None


def test_the_last_ones_only_and_long_ones_are_cut(tmp_path):
    claude(tmp_path, *[user(f"n{n}", uuid=f"u{n}") for n in range(10)])
    found = read(tmp_path, "claude", by_id(), 3)
    assert [m["text"] for m in found["messages"]] == ["n7", "n8", "n9"] and found["more"] is True
    claude(tmp_path, *[user("é" * 100_000, uuid=f"u{n}") for n in range(40)])
    found = read(tmp_path, "claude", by_id(), 100)
    assert all(len(m["text"].encode()) <= 64 * 1024 for m in found["messages"])
    assert sum(len(m["text"].encode()) for m in found["messages"]) <= 1024 * 1024 and found["more"] is True
    assert found["messages"][-1]["id"] == "u39"


def test_only_the_end_of_a_large_record_is_read(tmp_path):
    filler = user([{"type": "tool_result", "content": "x" * 1_000_000}], toolUseResult=True)
    claude(tmp_path, user("too far", uuid="old"), *[filler] * 20, user("near", uuid="new"))
    assert read(tmp_path, "claude", by_id()) == {"messages": [{"id": "new", "role": "user", "text": "near", "at": EPOCH}], "more": True}


def test_no_record_no_conversation(tmp_path):
    outside = write(tmp_path / "outside.jsonl", user("leak"))
    for agent, session in ((None, None), ("claude", by_id()), ("vim", by_id()), ("claude", by_path(outside)), ("claude", by_id("../x"))):
        assert read(tmp_path, agent, session) is None, (agent, session)


# ------------------------------------------------------------------------------------------------------------ the route
def test_work_is_counts_before_the_reply_only(tmp_path):
    def call(name):
        return {"type": "tool_use", "name": name, "input": {"file_path": "private.txt", "command": "secret"}}

    claude(tmp_path, user("go"), said([call("Edit"), call("Edit"), call("Bash"), call("private-tool")]),
           said([call("Read")], isSidechain=True), user("result", toolUseResult={"x": 1}),
           said([text("done")], mid="m2"), said([text("later")], mid="m3"),
           said([call("Read")]), user("next"), said([text("ok")], mid="m4"))
    found = read(tmp_path, "claude", by_id())
    assert [m.get("work") for m in found["messages"]] == [None, {"edits": 2, "commands": 1, "other": 1}, None, None, None]
    assert "private" not in json.dumps(found) and "secret" not in json.dumps(found)


def test_codex_work_survives_pagination(tmp_path):
    def item(kind, **fields):
        return {"type": "response_item", "payload": {"type": kind, **fields}}

    write(tmp_path / f".codex/sessions/2026/rollout-x-{SID}.jsonl",
          item("function_call", name="exec_command", arguments="secret"),
          item("custom_tool_call", name="apply_patch", input="private"),
          item("function_call_output", output="secret"),
          item("message", role="assistant", content=[{"type": "output_text", "text": "ok"}]))
    found = read(tmp_path, "codex", by_id(), 1)
    assert found["messages"][0]["work"] == {"commands": 1, "edits": 1}
    assert "private" not in json.dumps(found) and "secret" not in json.dumps(found)
