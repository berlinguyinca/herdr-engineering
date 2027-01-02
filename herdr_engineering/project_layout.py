"""Explicit host-local layout changes for the native project workspace."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .terminal_gateway_sessions import _session_key

if TYPE_CHECKING:
    from .terminal_gateway import Gateway


def same_terminal(item: dict, live: dict) -> bool:
    return (
        item["terminal"] == live.get("terminal_id")
        and item.get("agent") == live.get("agent")
        and (not live.get("agent") or bool(item.get("session")))
        and item.get("session") == _session_key(live)
    )


def matching(item: dict, live: dict) -> bool:
    return same_terminal(item, live) and all(
        item[k] == live.get(k + "_id") for k in ("workspace", "tab", "pane")
    )


def _safe(value: object, limit: int = 64) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.strip() == value
        and not value.startswith("-")
        and all(unicodedata.category(c)[0] not in "CZ" or c == " " for c in value)
    )


@dataclass(frozen=True)
class Layout:
    project: str
    panes: tuple[dict, ...]

    @classmethod
    def parse(cls, body: object) -> Layout:
        if (
            not isinstance(body, dict)
            or set(body) != {"confirmed", "project", "panes"}
            or body["confirmed"] is not True
        ):
            raise ValueError
        panes = body["panes"]
        if not _safe(body["project"]) or not isinstance(panes, list) or not 1 <= len(panes) <= 128:
            raise ValueError
        required = {"workspace", "tab", "pane", "terminal", "purpose"}
        for item in panes:
            if not isinstance(item, dict) or not required <= item.keys() <= required | {
                "session",
                "agent",
            }:
                raise ValueError
            if not all(_safe(item[k], 64 if k == "purpose" else 128) for k in required):
                raise ValueError
            if item.get("agent") is not None or item.get("session") is not None:
                if not _safe(item.get("agent")) or not _safe(item.get("session"), 128):
                    raise ValueError
        if any(len({item[k] for item in panes}) != len(panes) for k in ("terminal", "pane")):
            raise ValueError
        return cls(body["project"], tuple(panes))

    async def apply(self, gateway: Gateway) -> dict:
        from .terminal_gateway import HerdrError

        verified = 0
        workspace = None
        tabs: dict[str, str] = {}
        counts: dict[str, int] = {}

        async def snapshot():
            return {p["terminal_id"]: p for p in (await gateway._snapshot())["panes"]}

        try:
            current = await snapshot()
            if not all(matching(item, current.get(item["terminal"], {})) for item in self.panes):
                return {"moved": 0, "complete": False}
            for item in self.panes:
                if not matching(item, current.get(item["terminal"], {})):
                    break
                purpose = item["purpose"]
                if not workspace:
                    args = ["--new-workspace", "--label", self.project, "--tab-label", purpose]
                elif purpose not in tabs:
                    args = ["--new-tab", "--workspace", workspace, "--label", purpose]
                else:
                    direction = "right" if counts[purpose] % 2 else "down"
                    args = ["--tab", tabs[purpose], "--split", direction]
                await gateway._herdr("pane", "move", item["pane"], *args, "--no-focus")
                current = await snapshot()
                moved = current.get(item["terminal"], {})
                if not same_terminal(item, moved):
                    break
                workspace = workspace or moved["workspace_id"]
                tabs.setdefault(purpose, moved["tab_id"])
                if moved["workspace_id"] != workspace or moved["tab_id"] != tabs[purpose]:
                    break
                counts[purpose] = counts.get(purpose, 0) + 1
                verified += 1
        except (HerdrError, KeyError, TypeError):
            # An ambiguous move must never be retried automatically.
            pass
        return {"moved": verified, "complete": verified == len(self.panes)}
