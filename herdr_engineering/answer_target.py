"""Bind an answer to the native session observed by a control client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .project_layout import matching


@dataclass(frozen=True)
class AnswerTarget:
    fields: dict[str, str]

    @classmethod
    def parse(cls, fields: object, pane: str) -> AnswerTarget:
        required = {"workspace", "tab", "pane", "terminal"}
        if (
            not isinstance(fields, dict)
            or set(fields)
            not in (required, required | {"agent", "session"}, required | {"agent", "startup"})
            or (
                "startup" in fields
                and (
                    fields.get("agent") != "codex"
                    or not isinstance(fields["startup"], str)
                    or not fields["startup"].startswith("/")
                )
            )
            or fields["pane"] != pane
            or not all(
                isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()
                for value in fields.values()
            )
        ):
            raise ValueError("invalid answer target")
        return cls(dict(fields))

    def matches(self, panes: list[dict[str, Any]]) -> bool:
        candidates = [
            current
            for current in panes
            if isinstance(current, dict)
            and (
                current.get("pane_id") == self.fields["pane"]
                or current.get("terminal_id") == self.fields["terminal"]
            )
        ]
        if len(candidates) != 1:
            return False
        current = candidates[0]
        if "startup" not in self.fields:
            return matching(self.fields, current)
        return (
            current.get("agent") == "codex"
            and not current.get("agent_session")
            and current.get("cwd") == self.fields["startup"]
            and all(
                current.get(k + "_id") == self.fields[k]
                for k in ("workspace", "tab", "pane", "terminal")
            )
        )

    def permits(self, screen: list[str], keys: list[str] | None, text: str | None) -> bool:
        if "startup" not in self.fields:
            return True
        lines = ["".join(row.split()) for row in screen]
        return (
            text is None
            and keys in (["up"], ["down"], ["esc"], ["enter"], ["up", "enter"], ["down", "enter"])
            and "Folderaccess" in lines
            and "".join(self.fields["startup"].split()) in lines
            and any(line.startswith("Trustthisfolder?") for line in lines)
            and any(line.lstrip("›❯ ") == "1.Trustandcontinue" for line in lines)
            and any(line.lower().startswith("entertoconfirm") for line in lines)
        )
