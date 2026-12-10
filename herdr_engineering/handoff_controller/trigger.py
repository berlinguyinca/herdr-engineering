"""Trigger decision: what to do with a session given its context reading."""
from enum import StrEnum

from ..handoff_adapters.base import ContextReading, Harness
from .config import ControllerConfig


class Decision(StrEnum):
    NONE = "none"
    DRAIN = "drain"
    OVER_CEILING = "over_ceiling"


def thresholds(reading: ContextReading, cfg: ControllerConfig, harness: Harness | None = None) -> tuple[float, float]:
    """(drain, ceiling) in tokens: the window's percentages, lowered to the harness's own compaction point when that comes
    sooner. A session must hand off BEFORE its harness compacts it, so the trigger is the smallest of the candidates:
    - Claude Code: `claude_handoff_tokens` (its catalogue window is not where it compacts);
    - pi: the trigger its control socket reports (`reading.handoff_at_tokens`), else its compaction point from models.json
      minus `pi_handoff_margin_tokens`."""
    drain = reading.window_tokens * cfg.drain_limit_pct / 100
    ceiling = reading.window_tokens * cfg.ceiling_pct / 100
    own: float | None
    if harness is Harness.CLAUDE:
        own = float(cfg.claude_handoff_tokens)
    elif reading.handoff_at_tokens is not None:
        own = float(reading.handoff_at_tokens)
    elif reading.compaction_tokens is not None:  # pi without its control socket: the same formula, from models.json
        own = float(max(1, reading.compaction_tokens - cfg.pi_handoff_margin_tokens))
    else:
        own = None
    if own is not None:
        drain = min(drain, own)
        ceiling = min(ceiling, own + cfg.ceiling_offset_tokens(harness))
    return drain, ceiling


def decide(reading: ContextReading | None, cfg: ControllerConfig, harness: Harness | None = None) -> Decision:
    if reading is None:
        return Decision.NONE
    drain, ceiling = thresholds(reading, cfg, harness)
    used = reading.used_tokens
    if used >= ceiling:
        return Decision.OVER_CEILING
    if used >= drain or reading.handoff_due is True:
        return Decision.DRAIN
    return Decision.NONE
