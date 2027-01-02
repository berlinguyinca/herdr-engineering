"""Mac login startup and local repair of missed Codex SessionStart reports."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID

HOME = Path.home()
HERDR = HOME / ".local/bin/herdr"
STORE = HOME / ".local/share/herdr-session-recovery"


def jobs(home: Path, python: Path) -> dict[str, dict]:
    program = home / ".local/share/herdr-session-recovery/mac_session_recovery.py"
    path = f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    result = {}
    for action in ("login", "audit"):
        label = f"com.herdr.session-recovery.{action}"
        job = dict(
            Label=label,
            RunAtLoad=True,
            WorkingDirectory=str(home),
            EnvironmentVariables={"PATH": path, "SHELL": "/bin/zsh"},
            ProgramArguments=[str(python), "-I", str(program), action],
        )
        if action == "audit":
            job["StartInterval"] = 60
        result[label] = job
    return result


def install() -> None:
    os.umask(0o077)
    STORE.mkdir(parents=True, exist_ok=True)
    agents = HOME / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    paths = {STORE / Path(__file__).name: Path(__file__).read_bytes()}
    for label, job in jobs(HOME, Path(sys.executable)).items():
        paths[agents / f"{label}.plist"] = plistlib.dumps(job)
    for path, body in paths.items():
        if path.exists() and path.read_bytes() != body:
            raise SystemExit(f"Existing file differs: {path}")
    for path, body in paths.items():
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(body)


def candidate(agent: str | None, session: dict | None) -> bool:
    return agent == "codex" and session is None


def unique_thread(values: list[str]) -> str | None:
    ids = set(values)
    if len(ids) != 1:
        return None
    value = ids.pop()
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True, timeout=10, stderr=subprocess.DEVNULL)


def api(*args: str) -> dict:
    return json.loads(command(str(HERDR), "--session", "default", *args))["result"]


def binding(pane_id: str, expected: str | None = None) -> tuple[str, int, int, Path] | None:
    pane = api("pane", "get", pane_id)["pane"]
    if expected is not None:
        ref = pane.get("agent_session") or {}
        if pane.get("agent") != "codex" or ref.get("kind") != "id" or ref.get("value") != expected:
            return None
    elif not candidate(pane.get("agent"), pane.get("agent_session")):
        return None
    rows = api("pane", "process-info", "--pane", pane_id)["process_info"]["foreground_processes"]
    if len(rows) != 1 or rows[0]["name"] != "codex":
        return None
    pid = int(rows[0]["pid"])
    if not all(
        isinstance(d, str) and Path(d).is_absolute() for d in (rows[0].get("cwd"), pane.get("cwd"))
    ):
        return None
    cwd = Path(rows[0]["cwd"]).resolve(strict=True)
    if pid <= 0 or cwd != Path(pane["cwd"]).resolve(strict=True):
        return None
    return pane["terminal_id"], pid, start_time(pid), cwd


def start_time(pid: int) -> int:
    stamp = command("/bin/ps", "-p", str(pid), "-o", "lstart=").strip()
    started = dt.datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y").replace(tzinfo=dt.UTC)
    return int(started.timestamp())


def identity(pid: int, started: int, cwd: Path, *, home: Path = HOME) -> str | None:
    root = home / ".codex"
    logs, state = root / "logs_2.sqlite", root / "state_5.sqlite"
    with sqlite3.connect(logs.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
        db.execute("ATTACH DATABASE ? AS records", (state.as_uri() + "?mode=ro",))
        rows = db.execute(
            """SELECT DISTINCT process_uuid, thread_id FROM logs
               WHERE process_uuid LIKE ? AND ts >= ? AND thread_id IS NOT NULL LIMIT 2""",
            (f"pid:{pid}:%", started),
        ).fetchall()
        thread = unique_thread([row[1] for row in rows])
        if len(rows) != 1 or not thread:
            return None
        record = db.execute(
            """SELECT cwd, rollout_path FROM records.threads WHERE id = ?
               AND archived = 0 AND source IN ('cli','vscode')""",
            (thread,),
        ).fetchone()
    if (
        not record
        or not all(isinstance(v, str) and Path(v).is_absolute() for v in record)
        or not cwd.is_absolute()
        or not cwd.is_dir()
        or not Path(record[0]).is_dir()
        or Path(record[0]).resolve(strict=True) != cwd
    ):
        return None
    rollout = record[1]
    path = Path(rollout).resolve(strict=True)
    if not path.is_relative_to((root / "sessions").resolve()) or not path.is_file():
        return None
    with path.open("rb") as stream:
        first = json.loads(stream.readline(1024 * 1024))
    if (
        isinstance(first, dict)
        and first.get("type") == "session_meta"
        and isinstance(first.get("payload"), dict)
        and first["payload"].get("id") == thread
    ):
        return thread
    return None


def repair(pane_id: str, check: bool) -> bool:
    before = binding(pane_id)
    if not before:
        return False
    thread = identity(*before[1:])
    if (
        not thread
        or binding(pane_id) != before
        or identity(*before[1:]) != thread
        or binding(pane_id) != before
    ):
        return False
    if check:
        return True
    # No session-start override. An existing conversation must win a race with this report.
    command(
        str(HERDR),
        "--session",
        "default",
        "pane",
        "report-agent-session",
        pane_id,
        "--agent",
        "codex",
        "--source",
        "herdr:codex",
        "--seq",
        str(time.time_ns()),
        "--agent-session-id",
        thread,
    )
    return binding(pane_id, expected=thread) == before


def should_start(action: str, running: bool, layout: Path) -> bool:
    return action == "login" and not running and layout.is_file()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "login", "audit", "check"])
    action = parser.parse_args().action
    if action == "install":
        install()
        return
    servers = json.loads(command(str(HERDR), "session", "list", "--json"))["sessions"]
    running = any(row["default"] and row["running"] for row in servers)
    if should_start(action, running, HOME / ".config/herdr/session.json"):
        os.execv(HERDR, [str(HERDR), "server"])
    if not running or action == "login":
        return
    os.environ.update(LC_ALL="C", TZ="UTC")
    missing = verified = 0
    for pane in api("pane", "list")["panes"]:
        if not candidate(pane.get("agent"), pane.get("agent_session")):
            continue
        missing += 1
        try:
            verified += repair(pane["pane_id"], action == "check")
        except (
            KeyError,
            OSError,
            TypeError,
            ValueError,
            subprocess.SubprocessError,
            sqlite3.Error,
        ):
            continue
    print(f"missing={missing} verified={verified}")
    if missing != verified:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
