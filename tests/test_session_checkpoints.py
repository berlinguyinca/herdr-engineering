"""Per-turn checkpoints of a Claude Code conversation, on records in the format Claude Code 2.1 writes, real files and real git."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from herdr_engineering import checkpoint_claude as claude
from herdr_engineering import checkpoint_files as files

SID = "0f2b7c1e-1111-4222-8333-944445555666"


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


class Recorder:
    """Writes a transcript and its file backups the way Claude Code does while it edits files."""

    def __init__(self, home: Path, root: Path) -> None:
        self.root = root
        self.path = home / ".claude/projects/-work" / f"{SID}.jsonl"
        self.backups = home / ".claude/file-history" / SID
        self.path.parent.mkdir(parents=True)
        self.backups.mkdir(parents=True)
        self.n = 0
        self.last: str | None = None
        self.turn: str | None = None
        self.tracked: set[str] = set()

    def add(self, record: dict) -> None:
        with self.path.open("a") as out:
            out.write(json.dumps(record) + "\n")

    def entry(self, kind: str, content, **extra) -> str:
        self.n += 1
        ident = uid(self.n)
        self.add(
            {
                "type": kind,
                "uuid": ident,
                "parentUuid": self.last,
                "sessionId": SID,
                "cwd": str(self.root),
                "timestamp": "2026-12-01T10:00:00.000Z",
                "message": {"role": kind, "content": content},
                **extra,
            }
        )
        self.last = ident
        return ident

    def ask(self, text: str, **tracked) -> str:
        self.turn = self.entry("user", text)
        self.add(
            {
                "type": "file-history-snapshot",
                "messageId": self.turn,
                "isSnapshotUpdate": False,
                "snapshot": {
                    "messageId": self.turn,
                    "trackedFileBackups": {n: self.backup(n) for n in tracked},
                },
            }
        )
        self.tracked.update(tracked)
        return self.turn

    def backup(self, name: str) -> dict:
        source = self.root / name
        if not source.exists():
            return {"backupFileName": None, "version": 1}
        self.n += 1
        made = f"{self.n:016x}@v1"
        (self.backups / made).write_bytes(source.read_bytes())
        return {"backupFileName": made, "version": 1}

    def edit(self, name: str, content: str, *, failed: bool = False, answered: bool = True) -> None:
        """An editor tool: its call, the backup of a file not tracked yet, the write and the result."""
        target = self.root / name
        original = target.read_text() if target.is_file() else None
        self.n += 1
        call = f"toolu_{self.n}"
        said = self.entry(
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": call,
                    "name": "Write",
                    "input": {"file_path": str(target), "content": content},
                }
            ],
        )
        if (
            name not in self.tracked
        ):  # Claude Code writes a delta only for a file it does not track yet
            self.tracked.add(name)
            self.add(
                {
                    "type": "file-history-delta",
                    "messageId": said,
                    "snapshotMessageId": self.turn,
                    "trackingPath": name,
                    "backup": self.backup(name),
                }
            )
        if not failed and answered:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        if answered:
            self.entry(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": call,
                        "content": "done",
                        "is_error": failed,
                    }
                ],
                toolUseResult="Error"
                if failed
                else {
                    "type": "update",
                    "filePath": str(target),
                    "content": content,
                    "originalFile": original,
                },
            )

    def delegate(self, name: str, content: str) -> None:
        """An edit by a subagent: recorded in its own file, and Claude Code keeps no checkpoint for it."""
        folder = self.path.with_suffix("") / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        target = self.root / name
        records = [
            {
                "type": "assistant",
                "isSidechain": True,
                "timestamp": "2026-12-01T10:00:01.000Z",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "sub_1",
                            "name": "Write",
                            "input": {"file_path": str(target), "content": content},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "isSidechain": True,
                "timestamp": "2026-12-01T10:00:02.000Z",
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "sub_1", "content": "done"}]
                },
            },
        ]
        (folder / "agent-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
        target.write_text(content)

    def answer(self, text: str = "Done.") -> str:
        return self.entry("assistant", [{"type": "text", "text": text}])


@pytest.fixture
def work(tmp_path):
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    git(root, "init", "-q")
    (root / "a.txt").write_text("original\n")
    (root / ".gitignore").write_text("build/\n")
    git(root, "add", "a.txt", ".gitignore")
    git(root, "commit", "-qm", "init")
    return root


@pytest.fixture
def recorded(tmp_path, work):
    made = Recorder(tmp_path, work)
    first = made.ask("change a")
    made.edit("a.txt", "one\n")
    made.answer()
    second = made.ask("add b", **{"a.txt": True})
    made.edit("b.txt", "two\n")
    made.answer()
    third = made.ask("change a again", **{"a.txt": True, "b.txt": True})
    made.edit("a.txt", "three\n")
    made.answer()
    return made, first, second, third


def test_messages_are_listed_with_what_each_turn_changed(recorded):
    made, first, second, third = recorded
    history = claude.read(made.path)
    assert [(t.uuid, t.message) for t in history.turns] == [
        (first, "change a"),
        (second, "add b"),
        (third, "change a again"),
    ]
    plan = history.changes(made.root)
    assert "-original" in plan[first] and "+one" in plan[first] and "b.txt" not in plan[first]
    assert "+two" in plan[second] and "a.txt" not in plan[second]
    assert "-one" in plan[third] and "+three" in plan[third]


def test_the_state_before_a_message_is_what_the_files_were_then(recorded):
    made, first, second, third = recorded
    history = claude.read(made.path)
    assert history.targets(made.root, second).files == {"a.txt": b"one\n", "b.txt": None}
    assert history.targets(made.root, first).files == {"a.txt": b"original\n", "b.txt": None}
    assert history.targets(made.root, third).files == {
        "a.txt": b"one\n"
    }  # b.txt was not edited from there on


def test_fork_keeps_only_what_was_before_the_message_and_leaves_the_original(recorded):
    made, first, second, third = recorded
    before = made.path.read_bytes()
    new = claude.fork(made.path, claude.read(made.path), second)
    assert made.path.read_bytes() == before
    copy = made.path.with_name(f"{new}.jsonl")
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    records = [json.loads(line) for line in copy.read_text().splitlines()]
    entries = [r for r in records if "parentUuid" in r]
    assert [r["type"] for r in entries] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]  # the third is the tool's result
    assert entries[0]["message"]["content"] == "change a" and "add b" not in copy.read_text()
    assert all(r["sessionId"] == new for r in records)
    assert entries[0]["parentUuid"] is None and [r["parentUuid"] for r in entries[1:]] == [
        r["uuid"] for r in entries[:-1]
    ]
    assert claude.read(copy).turns[0].message == "change a"


def test_nothing_comes_before_the_first_message(recorded):
    made, first, *_ = recorded
    assert claude.fork(made.path, claude.read(made.path), first) is None


def test_a_rewound_branch_is_not_offered(tmp_path, work):
    made = Recorder(tmp_path, work)
    first = made.ask("keep")
    made.answer()
    stem = made.last
    made.ask("abandoned")
    made.answer()
    made.last = stem
    third = made.ask("instead")
    made.answer()
    history = claude.read(made.path)
    assert [t.uuid for t in history.turns] == [first, third]
    new = claude.fork(made.path, history, third)
    assert "abandoned" not in made.path.with_name(f"{new}.jsonl").read_text()


def test_files_that_must_not_be_touched_are_named_not_shown(tmp_path, work):
    made = Recorder(tmp_path, work)
    outside = tmp_path / "outside.txt"
    outside.write_text("mine\n")
    (work / "linked.txt").symlink_to(outside)
    first = made.ask("touch everything")
    for name in (
        ".env",
        ".envrc",
        "build/out.txt",
        "linked.txt",
        str(outside),
        ".git/config",
        "key.pem",
    ):
        made.add(
            {
                "type": "file-history-delta",
                "snapshotMessageId": first,
                "trackingPath": name,
                "backup": {"backupFileName": None, "version": 1},
            }
        )
    (work / ".env").write_text("TOKEN=hunter2\n")
    history = claude.read(made.path)
    diff = history.changes(work)[first]
    assert "hunter2" not in diff and "mine" not in diff and "outside the checkout" in diff
    found = history.targets(work, first)
    assert found.files == {} and set(found.skipped) == {
        ".env",
        ".envrc",
        "build/out.txt",
        "linked.txt",
        str(outside),
        ".git/config",
        "key.pem",
    }


def test_a_lost_backup_makes_the_files_unrestorable(recorded):
    made, first, *_ = recorded
    for each in made.backups.iterdir():
        each.unlink()
    with pytest.raises(files.Unrestorable):
        claude.read(made.path).targets(made.root, first)


def test_applying_saves_the_present_first_and_can_be_brought_back(tmp_path, work):
    (work / "a.txt").write_text("uncommitted\n")
    (work / "new.txt").write_text("untracked\n")
    (work / "staged.txt").write_text("staged\n")
    git(work, "add", "staged.txt")
    head, index = git(work, "rev-parse", "HEAD"), git(work, "diff", "--cached")
    saved = tmp_path / "saved"
    files.apply(work, {"a.txt": b"original\n", "new.txt": None, "deep/er.txt": b"made\n"}, saved)
    assert (work / "a.txt").read_text() == "original\n" and not (work / "new.txt").exists()
    assert (work / "deep/er.txt").read_text() == "made\n"
    assert (
        git(work, "rev-parse", "HEAD") == head
        and git(work, "diff", "--cached") == index
        and not git(work, "stash", "list")
    )
    files.apply(work, files.saved(saved), tmp_path / "again")
    assert (work / "a.txt").read_text() == "uncommitted\n" and (
        work / "new.txt"
    ).read_text() == "untracked\n"
    assert not (work / "deep/er.txt").exists()
    assert all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in saved.rglob("*"))


def test_a_failure_half_way_puts_back_what_was_written(tmp_path, work):
    (work / "locked").mkdir()
    (work / "locked/b.txt").write_text("b\n")
    (work / "locked").chmod(0o500)
    try:
        with pytest.raises(files.ApplyFailed) as failed:
            files.apply(
                work, {"a.txt": b"changed\n", "locked/b.txt": b"changed\n"}, tmp_path / "saved"
            )
        assert failed.value.rolled_back and (work / "a.txt").read_text() == "original\n"
        assert (work / "locked/b.txt").read_text() == "b\n"
    finally:
        (work / "locked").chmod(0o700)


def test_a_symlinked_folder_is_never_written_through(tmp_path, work):
    other = tmp_path / "other"
    other.mkdir()
    (work / "sub").symlink_to(other)
    with pytest.raises(files.ApplyFailed):
        files.apply(work, {"sub/x.txt": b"x"}, tmp_path / "saved")
    assert not list(other.iterdir())
    for bad in ("../x", "/etc/x", ".git/config", ""):
        with pytest.raises((files.ApplyFailed, files.Unrestorable)):
            files.apply(work, {bad: b"x"}, tmp_path / f"s{len(bad)}")


def test_a_file_only_carried_in_later_snapshots_is_left_to_the_person(recorded):
    made, _, second, third = recorded
    (made.root / "b.txt").write_text(
        "two\nmy hand edit\n"
    )  # Claude edited b.txt before the third message only
    history = claude.read(made.path)
    assert history.targets(made.root, third).files == {"a.txt": b"one\n"}
    assert "b.txt" not in history.changes(made.root)[third]


def test_an_edit_in_the_last_turn_is_restorable_without_a_later_snapshot(tmp_path, work):
    made = Recorder(tmp_path, work)
    first = made.ask("change a")
    made.edit("a.txt", "one\n")
    made.answer()
    second = made.ask("again", **{"a.txt": True})
    made.edit("a.txt", "two\n")  # already tracked: only the tool use says so
    found = claude.read(made.path).targets(work, second)
    assert found.files == {"a.txt": b"one\n"} and found.overwritten == []
    assert claude.read(made.path).targets(work, first).files == {"a.txt": b"original\n"}


@pytest.mark.parametrize("when", ["after the last edit", "between two edits"])
def test_a_persons_edit_under_claudes_is_announced(tmp_path, work, when):
    made = Recorder(tmp_path, work)
    first = made.ask("change a")
    made.edit("a.txt", "one\n")
    if when == "between two edits":
        (work / "a.txt").write_text("one\nmine\n")
        made.edit("a.txt", "one\nmine\ntwo\n")
    else:
        (work / "a.txt").write_text("one\nmine\n")
    history = claude.read(made.path)
    assert history.targets(work, first).overwritten == ["a.txt"]
    assert "# a.txt: also changed outside Claude's editing tools" in history.changes(work)[first]


def test_failed_interrupted_and_subagent_edits(tmp_path, work):
    made = Recorder(tmp_path, work)
    first = made.ask("try")
    made.edit("a.txt", "never\n", failed=True)
    made.edit("cut.txt", "never\n", answered=False)
    made.delegate("helper.txt", "by a subagent\n")
    (work / "a.txt").write_text("mine\n")
    found = claude.read(made.path).targets(work, first)
    assert found.files == {} and set(found.skipped) == {"cut.txt", "helper.txt"}
    assert "interrupted" in found.skipped["cut.txt"] and "subagent" in found.skipped["helper.txt"]


def test_putting_back_leaves_what_someone_else_wrote(work):
    (work / "a.txt").write_text("written\n")
    (work / "b.txt").write_text("someone else\n")
    before = {"a.txt": (b"before\n", 0o644), "b.txt": (b"before\n", 0o644)}
    assert files.put_back(work, before, {"a.txt": b"written\n", "b.txt": b"written\n"}) == ["b.txt"]
    assert (work / "a.txt").read_text() == "before\n" and (
        work / "b.txt"
    ).read_text() == "someone else\n"


def nested(work: Path, name: str, *, submodule: bool) -> None:
    """A repository inside the checkout, recorded by the outer one as a submodule or not at all."""
    inner = work / name
    inner.mkdir(exist_ok=True)
    git(inner, "init", "-q")
    (inner / "in.txt").write_text("in\n")
    git(inner, "add", "in.txt")
    git(inner, "commit", "-qm", "in")
    if submodule:
        git(work, "add", name)


@pytest.mark.parametrize("submodule", [True, False])
def test_a_file_in_another_repository_is_skipped_and_the_rest_restored(tmp_path, work, submodule):
    nested(work, "lib", submodule=submodule)
    made = Recorder(tmp_path, work)
    first = made.ask("change both")
    made.edit("a.txt", "one\n")
    made.edit("lib/in.txt", "changed\n")
    history = claude.read(made.path)
    found = history.targets(work, first)
    assert (
        found.files == {"a.txt": b"original\n"}
        and "another git repository" in found.skipped["lib/in.txt"]
    )
    assert "+one" in history.changes(work)[first]


def test_one_path_git_cannot_judge_does_not_stop_the_others(work):
    (work / "gone").mkdir()
    git(
        work, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},gone"
    )  # a submodule that is not checked out
    found = files.refused(work, ["gone/x.txt", "a.txt", "build/out.txt", "x" * 300, "bad\ud800"])
    assert set(found) == {"gone/x.txt", "build/out.txt", "x" * 300, "bad\ud800"}
    assert found["build/out.txt"] == "ignored by git" and "cannot say" in found["gone/x.txt"]


def test_a_backup_record_that_is_not_understood_never_deletes(tmp_path, work):
    made = Recorder(tmp_path, work)
    first = made.ask("change")
    (work / "b.txt").write_text("b\n")
    made.add(
        {
            "type": "file-history-delta",
            "snapshotMessageId": first,
            "trackingPath": "b.txt",
            "backup": {"version": 1},
        }
    )
    made.edit("a.txt", "one\n")
    history = claude.read(made.path)
    found = history.targets(work, first)
    assert found.files == {"a.txt": b"original\n"} and "not understood" in found.skipped["b.txt"]
    assert "-b" not in history.changes(work)[first]


def test_folders_that_hold_secrets_are_left_alone(work):
    secret = [
        "secrets/prod.yaml",
        "deploy/.secrets/x",
        ".aws/config",
        "home/.ssh/config",
        "Secrets/a.txt",
    ]
    assert set(files.refused(work, [*secret, "src/aws/config.py", "docs/secrets.md.d/x"])) == set(
        secret
    )


def test_restore_and_undo_require_exclusive_checkout(recorded, tmp_path):
    import asyncio

    from herdr_engineering.session_checkpoints import Checkpoints, Refused, Scope
    from herdr_engineering.terminal_gateway_sessions import SessionReader

    made, *_ = recorded
    api = Checkpoints(SessionReader(tmp_path), tmp_path / "state")
    scope = Scope(
        "owner",
        "session",
        {
            "agent": "claude",
            "agent_session": {"kind": "id", "value": SID},
            "agent_status": "idle",
            "pane_id": "pane",
        },
        made.root,
    )
    other = Scope("owner", "session", {**scope.pane, "pane_id": "different"}, made.root)
    reviewed = api.view(scope)
    assert reviewed["restore"]["modes"] == ["conversation"]
    assert "exclusive" in reviewed["restore"]["files_reason"]
    operation = api._new(scope, "conversation_and_files", files=["a.txt"])
    assert not api.operations(other)
    (made.root / "a.txt").write_text("later edit")
    with pytest.raises(Refused, match="exclusive"):
        asyncio.run(
            api.restore(scope, reviewed["checkpoints"][0]["id"], "conversation_and_files", None)
        )
    with pytest.raises(Refused, match="exclusive"):
        asyncio.run(api.undo(scope, operation["id"]))
    assert (made.root / "a.txt").read_text() == "later edit"
    assert api.operations(scope)[0]["status"] == "applying"
