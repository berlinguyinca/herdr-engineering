"""One local prompt per fresh Herdr pane. Only a fixed launcher crosses the PTY."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def command(kind: str, answer: Path) -> list[str]:
    if kind == "pi":
        return [
            "pi",
            "--provider",
            "metabolomics",
            "--model",
            "qwen4",
            "-p",
            "--no-session",
            "--no-tools",
        ]
    if kind == "codex":
        return [
            "codex",
            "exec",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "--output-last-message",
            str(answer),
            "-",
        ]
    raise ValueError("unsupported harness")


def worker() -> None:
    """Run via exec in the new terminal. The controller owns and removes the directory."""
    root = Path(os.environ.pop("HERDR_JOB_DIR"))
    state = "failed"
    code = None
    try:
        config = json.loads((root / "request").read_text())
        if os.environ.get("HERDR_PANE_ID") != config["pane_id"]:
            state = "wrong_pane"
            return
        answer = root / "answer"
        kind = config["kind"]
        with (root / "prompt").open("rb") as prompt, (root / "stdout").open("wb") as out:
            proc = subprocess.run(
                command(kind, answer),
                cwd=config["cwd"],
                stdin=prompt,
                stdout=out,
                timeout=config["timeout"],
                check=False,
            )
        code = proc.returncode
        if kind == "pi":
            (root / "stdout").replace(answer)
        if code == 0 and answer.is_file() and answer.stat().st_size:
            state = "completed"
    except subprocess.TimeoutExpired:
        state = "timeout"
    except (OSError, ValueError, KeyError, TypeError):
        state = "launch_failed"
    finally:
        pending = root / "pending"
        pending.write_text(json.dumps({"state": state, "exit_code": code}))
        pending.replace(root / "done")


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "agent-pane", help="run a local prompt from stdin in a fresh pane and return JSON"
    )
    parser.add_argument("kind", choices=["pi", "codex"])
    parser.add_argument("--parent", default=os.environ.get("HERDR_PANE_ID"))
    parser.add_argument("--timeout", default="180")
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    row: dict[str, object] = {
        "session_id": uuid.uuid4().hex,
        "pane_id": None,
        "exit_code": None,
        "state": "failed",
        "result": None,
        "closed": False,
    }
    try:
        try:
            args.timeout = int(args.timeout)
        except ValueError:
            args.timeout = 0
        prompt = sys.stdin.buffer.read(65537)
        if not prompt.strip() or len(prompt) > 65536:
            row["state"] = "invalid_prompt"
        elif not args.parent or not 1 <= args.timeout <= 3600:
            row["state"] = "invalid_request"
        else:
            from .handoff_subagent_registry import state_root

            base = state_root(os.environ).resolve() / "agent-pane"
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=base) as directory:
                execute(args, row, Path(directory), prompt)
    except (OSError, ValueError):
        row["state"] = "io_error"
    print(json.dumps(row))
    return 0 if row["state"] == "completed" and row["closed"] else 1


def execute(args: argparse.Namespace, row: dict[str, object], root: Path, prompt: bytes) -> None:
    from .side_pane.herdr import SideHerdr

    cli = SideHerdr()
    (root / "prompt").write_bytes(prompt)
    pane = cli.split(
        args.parent,
        0.6,
        {
            "HERDR_JOB_DIR": str(root),
            "HERDR_JOB_PYTHON": sys.executable,
            "HERDR_JOB_SCRIPT": str(Path(__file__).resolve()),
        },
    )
    if not pane:
        row["state"] = "split_failed"
        return
    row["pane_id"] = pane.pane_id
    try:
        (root / "request").write_text(
            json.dumps(
                {
                    "kind": args.kind,
                    "pane_id": pane.pane_id,
                    "timeout": args.timeout,
                    "cwd": os.getcwd(),
                }
            )
        )
        current = cli.pane(pane.pane_id)
        if (
            not current
            or current.terminal_id != pane.terminal_id
            or not cli.run_in(pane.pane_id, 'exec "$HERDR_JOB_PYTHON" -I "$HERDR_JOB_SCRIPT"')
        ):
            row["state"] = "launch_failed"
            return
        deadline = time.monotonic() + args.timeout + 10
        next_probe = time.monotonic() + 5
        while not (root / "done").exists():
            if time.monotonic() >= deadline:
                row["state"] = "timeout"
                return
            if time.monotonic() >= next_probe:
                current = cli.pane(pane.pane_id)
                if not current or current.terminal_id != pane.terminal_id:
                    if (root / "done").exists():
                        break
                    row["state"] = "pane_lost"
                    return
                next_probe = time.monotonic() + 5
            time.sleep(0.25)
        row.update(json.loads((root / "done").read_text()))
        if row["state"] == "completed":
            row["result"] = (root / "answer").read_text()
    finally:
        current = cli.pane(pane.pane_id)
        if current and current.terminal_id == pane.terminal_id:
            row["closed"] = cli.close(pane.pane_id)
        if not row["closed"]:
            from .handoff_controller.herdr_cli import HerdrCli
            from .side_pane.herdr import parse_panes

            reply = HerdrCli()._run(["pane", "list"], 5)
            panes = parse_panes(reply.stdout) if reply and reply.returncode == 0 else None
            row["closed"] = panes is not None and all(
                p.terminal_id != pane.terminal_id for p in panes
            )


if __name__ == "__main__":
    worker()
