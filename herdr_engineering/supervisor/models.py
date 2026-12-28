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
    STREAM_ENDED_LOOP = "stream_ended_loop"
    REDRAW_GARBLED = "redraw_garbled"
    WORKING_STALLED = "working_stalled"
    CI_UNIT_GATES_HANG = "ci_unit_gates_hang"
    DONE_IDLE = "done_idle"
    NONE = "none"


class Remediation(StrEnum):
    """A known fix for a stall. In this version a remediation is only proposed in a finding; nothing runs it."""

    RESTART_PI_SESSION = "restart_pi_session"
    RETRY_PROMPT = "retry_prompt"
    EMPTY_COMMIT_RETRIGGER_CI = "empty_commit_retrigger_ci"
    FALLBACK_SONNET = "fallback_sonnet"
    ESCALATE = "escalate"


# The stall kinds that carry a remediation, and the fix usually known for each (see `recommend`).
STALL_KINDS = frozenset({PromptKind.STREAM_ENDED_LOOP, PromptKind.REDRAW_GARBLED, PromptKind.WORKING_STALLED,
                         PromptKind.CI_UNIT_GATES_HANG})


def recommend(kind: PromptKind, harness: Harness) -> Remediation | None:
    """The catalogued fix for a stall: pi sessions restart, CI hangs get an empty commit (see AGENTS.md)."""
    if kind not in STALL_KINDS:
        return None
    if kind is PromptKind.CI_UNIT_GATES_HANG:
        return Remediation.EMPTY_COMMIT_RETRIGGER_CI
    if harness is not Harness.PI:
        return Remediation.ESCALATE
    return Remediation.RETRY_PROMPT if kind is PromptKind.WORKING_STALLED else Remediation.RESTART_PI_SESSION


class CiAction(StrEnum):
    """What the supervisor may PROPOSE for a pull request. Nothing in this version executes any of them."""

    RETRIGGER_EMPTY_COMMIT = "retrigger_empty_commit"
    FIX_AND_PUSH = "fix_and_push"
    SHIP_VIA_HERDR_ENG = "ship_via_herdr_eng"
    MERGE_WHEN_GREEN = "merge_when_green"
    ESCALATE = "escalate"
    NONE = "none"  # nothing for the supervisor or a human to do now (waiting, or GitHub merges)


# The actions that push a commit or merge: the `ci:` policy section decides whether each is proposed or escalated.
CI_PUSHING_ACTIONS = frozenset({CiAction.RETRIGGER_EMPTY_COMMIT, CiAction.FIX_AND_PUSH, CiAction.SHIP_VIA_HERDR_ENG,
                                CiAction.MERGE_WHEN_GREEN})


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
    foreground_cwd: str | None = None  # where the foreground process runs; may differ from the pane's start cwd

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
    branch_read_at: float | None = None  # epoch seconds when `branch` was read from the checkout; None = unknown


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
    recommended: Remediation | None = None  # the catalogued fix for a stall
    remediation: Remediation | None = None  # what the policy lets the supervisor propose (default: escalate)
    gated_branch: str | None = None  # the branch a branch-gated approval was decided on; act() re-reads it before sending
    peer_approvable: bool = False  # ESCALATE only: the rule or reason code lets another session of the owner answer it
