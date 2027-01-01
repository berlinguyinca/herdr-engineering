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
            or set(fields) not in (required, required | {"agent", "session"})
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
        return len(candidates) == 1 and matching(self.fields, candidates[0])
