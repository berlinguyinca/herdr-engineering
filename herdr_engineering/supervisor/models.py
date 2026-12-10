"""Value types shared by the supervisor modules (all frozen; enums instead of strings)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

LOCAL_MACHINE = "local"


class Harness(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    PI = "pi"
    OTHER = "other"

    @classmethod
    def from_agent(cls, agent: str | None) -> Harness:
        name = (agent or "").lower()
        for member in (cls.CLAUDE, cls.CODEX, cls.PI):
            if name == member.value:
                return member
        return cls.OTHER


class PromptKind(StrEnum):
    PERMISSION = "permission"
    CONTINUE_CONFIRM = "continue_confirm"
    QUESTION_CHOICE = "question_choice"
    QUESTION_FREEFORM = "question_freeform"
    ERROR_STALL = "error_stall"
    USAGE_LIMIT = "usage_limit"
    AUTH_REQUIRED = "auth_required"
    UNSENT_INPUT = "unsent_input"
    SUSPECT_INJECTION = "suspect_injection"
    DONE_IDLE = "done_idle"
    NONE = "none"


class Verdict(StrEnum):
    APPROVE = "approve"
    ESCALATE = "escalate"
    IGNORE = "ignore"


@dataclass(frozen=True)
class PaneRef:
    machine: str
    pane_id: str
    agent: str
    harness: Harness
    cwd: str | None
    title: str | None
    status: str
    session_id: str | None = None
    state_change_seq: int | None = None
    focused: bool = False

    @property
    def key(self) -> str:
        return f"{self.machine}/{self.pane_id}"


@dataclass(frozen=True)
class ContextRecord:
    """What a session works on and where it came from (see context.py)."""

    objective: str | None
    repo: str | None
    branch: str | None
    pr_links: tuple[str, ...]
    handed_off_from: str | None
    last_assistant_sentence: str | None
    drift_note: str | None = None


@dataclass(frozen=True)
class Finding:
    pane: PaneRef
    kind: PromptKind
    excerpt: str
    proposed_keys: tuple[str, ...]
    verdict: Verdict
    rule_id: str
    reason: str
    action: str | None = None
    context: ContextRecord | None = None
