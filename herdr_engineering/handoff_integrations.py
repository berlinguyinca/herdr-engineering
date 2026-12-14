"""Herdr's agent-state integrations, which the handoff controller cannot work without.

`herdr agent get|list` reports an agent's session (`agent_session`) only when the harness runs Herdr's integration for it
(`herdr integration install pi|claude|codex|opencode`). Without it the controller finds no session for the pane and skips it
(`handoff.skipped` reason `no_session`): the session is never handed off, and nothing else says so. This module installs the
four integrations and reports, for `handoff auto check`, `handoff controller status` and `doctor`, both (a) a harness that
runs in a pane while its integration is missing and (b) live agent panes the controller skipped as `no_session`.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from .fabric_join_setup import Item, _home
from .handoff_controller.events import HandoffEvent
from .handoff_controller.herdr_cli import AgentPane, harness_for_agent_name

TARGETS = ("pi", "claude", "codex", "opencode")
TARGET = "herdr integration"
_STATUS_LINE = re.compile(r"^(?P<name>[a-z0-9-]+): (?P<state>.*?)(?: \((?P<path>/[^)]*)\))?$")


def fix_command(target: str | None = None) -> str:
    return f"herdr integration install {target}" if target else "herdr-eng handoff auto install"


def _herdr(path: str | None = None) -> str | None:
    return shutil.which("herdr", path=path)


def _run(args: Sequence[str], env: Mapping[str, str] | None, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout_s, check=False,
                              env=None if env is None else dict(env))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def parse_status(text: str) -> dict[str, str]:
    """`herdr integration status` as {name: state}; state is `installed` for any installed or current line, else the text
    Herdr printed (`not installed`, `outdated ...`)."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = _STATUS_LINE.match(line.strip())
        if match is None:
            continue
        state = match["state"].strip()
        found[match["name"]] = "not installed" if state.startswith("not installed") else ("outdated" if "outdated" in state else "installed")
    return found


def integration_status(env: Mapping[str, str] | None = None, herdr: str | None = None) -> dict[str, str] | None:
    """{name: state} for every integration Herdr knows, None when Herdr cannot be asked."""
    exe = herdr or _herdr(None if env is None else env.get("PATH", ""))
    done = _run([exe, "integration", "status"], env) if exe else None
    return parse_status(done.stdout) if done is not None and done.returncode == 0 else None


def install(home: Path | None = None, *, dry_run: bool = False, path: str | None = None,
            env: Mapping[str, str] | None = None) -> list[Item]:
    """`herdr integration install` for pi, claude, codex and opencode, under `home` when given (Herdr writes below $HOME).
    A harness whose own config directory does not exist is skipped (Herdr refuses to install into a harness that is not
    there). Idempotent: Herdr rewrites an integration only when its version moved."""
    exe = _herdr(path)
    if exe is None:
        return [Item(TARGET, "skipped", "herdr is not on PATH; run `herdr integration install pi|claude|codex|opencode` where it is")]
    base = dict(os.environ if env is None else env)
    if home is not None:
        base["HOME"] = str(_home(home))
    before = integration_status(base, exe) or {}
    items: list[Item] = []
    for target in TARGETS:
        state = before.get(target)
        if dry_run:
            items.append(Item(f"{TARGET} {target}", "unchanged" if state == "installed" else "skipped",
                              "already installed" if state == "installed" else f"would run `{fix_command(target)}`"))
            continue
        done = _run([exe, "integration", "install", target], base)
        if done is None or done.returncode != 0:
            why = (done.stderr or done.stdout).strip().splitlines()[:1] if done is not None else ["herdr did not run"]
            items.append(Item(f"{TARGET} {target}", "skipped", (why[0] if why else "install failed")[:200]))
        else:
            after = (integration_status(base, exe) or {}).get(target)
            items.append(Item(f"{TARGET} {target}", "unchanged" if state == "installed" and after == "installed" else "installed",
                              "agent-state integration"))
    return items


def running_harnesses(panes: Sequence[AgentPane] | None) -> set[str]:
    return {h.value for p in panes or [] if (h := harness_for_agent_name(p.name)) is not None}


def no_session_panes(events: Sequence[HandoffEvent], panes: Sequence[AgentPane]) -> list[tuple[str, str]]:
    """(pane id, harness) of the live agent panes whose latest word in the event log is `no_session`: the controller has
    never seen their session (a later `session_found` or any chain event clears it)."""
    listed = {p.pane_id for p in panes if harness_for_agent_name(p.name) is not None}
    last: dict[str, HandoffEvent] = {}
    for e in events:
        if e.pane_id in listed:
            last[e.pane_id] = e
    return sorted((pane, e.harness.value) for pane, e in last.items()
                  if e.event == "handoff.skipped" and e.reason == "no_session")


def findings(events: Sequence[HandoffEvent], panes: Sequence[AgentPane] | None, status: Mapping[str, str] | None) -> list[Item]:
    """The health rows: `missing` (a failure, with the fix command) for a running harness without its integration and for a
    live pane the controller skipped as `no_session`; `ok` when neither; `skipped` when Herdr cannot be asked."""
    if panes is None or status is None:
        return [Item(TARGET, "skipped", "Herdr did not answer; cannot tell whether the agent-state integrations are installed")]
    items = [Item(f"{TARGET} {name}", "missing",
                  f"{name} runs in a pane but Herdr's integration is not installed, so the controller cannot see its session "
                  f"and never hands it off; fix: {fix_command(name)}")
             for name in sorted(running_harnesses(panes)) if name in TARGETS and status.get(name, "not installed") != "installed"]
    skipped = no_session_panes(events, panes)
    if skipped:
        listing = ", ".join(f"{pane} ({harness})" for pane, harness in skipped)
        items.append(Item("handoff sessions", "missing",
                          f"the controller skipped live agent panes as no_session: {listing}; their sessions are not handed "
                          f"off. Fix: {fix_command()} (then restart the agent in the pane)"))
    return items or [Item(TARGET, "ok", "every running harness has its integration and every live pane has a session")]
