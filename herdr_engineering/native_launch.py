"""Per-launch choices, entirely configured by the gateway operator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .terminal_gateway_sessions import AGENT_KINDS

if TYPE_CHECKING:
    from .terminal_gateway import GatewayConfig


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    checkout: Path


def profiles(raw: object) -> dict[str, dict[str, tuple[str, ...]]]:
    if not isinstance(raw, dict):
        raise ValueError
    result: dict[str, dict[str, tuple[str, ...]]] = {}
    for agent, options in raw.items():
        if agent not in AGENT_KINDS or not isinstance(options, dict):
            raise ValueError
        result[agent] = {}
        for permission, args in options.items():
            if (
                permission not in ("approval", "full")
                or not isinstance(args, list)
                or not 1 <= len(args) <= 16
            ):
                raise ValueError
            if not all(
                isinstance(arg, str) and arg.isprintable() and 0 < len(arg) <= 128 for arg in args
            ):
                raise ValueError
            result[agent][permission] = tuple(args)
    return result


def prepare(cfg: GatewayConfig, body: dict, source: dict, session: str | None) -> Launch:
    keys = {
        "agent",
        "action",
        "from_pane",
        "terminal_id",
        "workspace_id",
        "session_key",
        "permission",
        "checkout",
        "cwd",
        "tab_id",
    }
    if not isinstance(body, dict) or set(body) != keys or cfg.ssh_host:
        raise ValueError
    if (
        not body["terminal_id"]
        or not body["from_pane"]
        or body["from_pane"] != source.get("pane_id")
    ):
        raise ValueError
    if (
        any(body[k] != source.get(k) for k in ("terminal_id", "workspace_id", "cwd", "tab_id"))
        or body["session_key"] != session
    ):
        raise ValueError
    if (
        body["action"] not in ("newWorkspace", "newTab", "splitRight", "splitDown")
        or body["agent"] not in AGENT_KINDS
    ):
        raise ValueError
    if not isinstance(body["cwd"], str) or not Path(body["cwd"]).is_absolute():
        raise ValueError
    cwd = Path(body["cwd"]).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError
    worktree = body["checkout"] == "new_worktree"
    if worktree:
        if body["action"] != "newWorkspace" or cwd not in cfg.worktree_roots:
            raise ValueError
    elif body["checkout"] != "current":
        raise ValueError
    if body["permission"] == "inherit" and worktree:
        return Launch((), cwd)
    if body["permission"] not in ("approval", "full"):
        raise ValueError
    args = cfg.launch_profiles.get(body["agent"], {}).get(body["permission"])
    if not args:
        raise ValueError
    return Launch(args, cwd)
