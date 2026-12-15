"""Controller tunables."""
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ControllerConfig:
    drain_limit_pct: float = 80.0
    ceiling_margin_pts: float = 12.0
    drain_timeout_s: float = 1800.0
    briefing_timeout_s: float = 300.0
    max_attempts: int = 3
    pane_gone_after_s: float = 60.0  # a pane with an open chain that Herdr does not list this long ends the chain `pane_gone`
    # Pushing the session's branch before a handoff. Default: never push (a repo's own rules may forbid it, and the
    # controller cannot read them); the briefing then records the unpushed commits. A worktree is allowed to push only
    # when it, or the main checkout of its repository, is one of `push_allowed_repos` (directories); any other
    # worktree follows `push_default`.
    push_allowed_repos: tuple[str, ...] = ()
    push_default: bool = False
    # A session must never compact in place, so the trigger is the SMALLER of `drain_limit_pct` and the point where the
    # harness would compact, minus a margin (see `trigger.decide`).
    # Claude Code: the model catalogue's window is not where Claude Code compacts (it compacted at 238k and 374k of a
    # 1M window), so the trigger is an absolute token count; the ceiling is that count plus `claude_ceiling_margin_tokens`.
    claude_handoff_tokens: int = 180_000
    claude_ceiling_margin_tokens: int = 60_000
    # Pi: `compaction point - pi_handoff_margin_tokens` triggers (the compaction point is `window - reserve`; pi's control
    # socket reports the trigger itself, and `handoff_at` is computed from models.json only for a pi that does not).
    # The ceiling is the trigger plus `pi_ceiling_offset_tokens`.
    pi_handoff_margin_tokens: int = 8192
    pi_ceiling_offset_tokens: int = 4096
    # The kept source: after the successor is confirmed the source stays open for questions until the successor releases it
    # (`herdr-eng handoff release`); with no question and no release for this long the operator is notified and the source
    # is closed only when its worktree is clean.
    source_keep_hours: float = 24.0
    # A successor is handed off again only after its context grew this much past its first reading: a trigger point below a
    # fresh session's own starting context (system prompt + briefing) would otherwise hand off forever.
    successor_min_growth_tokens: int = 20_000
    no_session_recheck_s: float = 60.0  # a live agent pane whose session cannot be located is looked at again after this long

    @property
    def ceiling_pct(self) -> float:
        return self.drain_limit_pct + self.ceiling_margin_pts

    def ceiling_offset_tokens(self, harness: object) -> int:
        """Tokens above a harness's own trigger at which the session counts as over the ceiling."""
        return self.claude_ceiling_margin_tokens if getattr(harness, "value", harness) == "claude" else self.pi_ceiling_offset_tokens


def _positive(env: Mapping[str, str], name: str, kind: type[int] | type[float], default: float) -> float:
    try:
        value = kind(env[name])
    except (KeyError, ValueError):
        return default
    return value if value > 0 else default


def config_from_env(env: Mapping[str, str]) -> ControllerConfig:
    """The defaults, with the push policy from `HERDR_HANDOFF_PUSH_REPOS` (directories separated by `:`) and
    `HERDR_HANDOFF_PUSH_DEFAULT=1`; `HERDR_HANDOFF_CLAUDE_TOKENS` (Claude's absolute trigger) and
    `HERDR_HANDOFF_SOURCE_KEEP_HOURS` (how long a kept source waits for a release)."""
    repos = tuple(part for part in env.get("HERDR_HANDOFF_PUSH_REPOS", "").split(":") if part)
    base = ControllerConfig()
    return ControllerConfig(
        push_allowed_repos=repos, push_default=env.get("HERDR_HANDOFF_PUSH_DEFAULT") == "1",
        claude_handoff_tokens=int(_positive(env, "HERDR_HANDOFF_CLAUDE_TOKENS", int, base.claude_handoff_tokens)),
        source_keep_hours=_positive(env, "HERDR_HANDOFF_SOURCE_KEEP_HOURS", float, base.source_keep_hours))
