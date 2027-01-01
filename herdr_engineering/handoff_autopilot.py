"""Automatic handoff triggers: the session hands itself off before a summarizer does.

The operator requirement this module exists to satisfy is narrow and absolute: a handoff
is never something the human has to ask for. Waiting for the human is what the earlier
"proactive trigger" design did - it wrote prose into the next turn's context and left the
decision, and the typing, with the agent. Here the harness boundary that *knows* a session
is nearly out of context (Pi's `turn_end` + `ctx.getContextUsage()`, Claude Code's `Stop`
hook reading its own transcript) is observed by installed code, the verdict is decided by
policy in this module, and the agent is told to run the `handoff` skill itself.

Design notes worth knowing before editing:

* The trigger point is the harness boundary, not this program's guess. Pi compacts inside
  the same session (see `pi-coding-agent/dist/core/compact.js`), so compaction is not a
  place to hand over; `turn_end` with a full context is, because the next turn is the one
  that would be summarized.
* Policy lives here and nowhere else. The shipped Pi extension carries no thresholds: it
  asks `herdr-eng handoff autopilot check` and does what the answer says. That keeps the
  TypeScript honest and lets one config file govern every harness.
* `check` never consumes a trigger; only `record` does, and only after the instruction was
  actually injected. A crash between the two re-arms the trigger, which is the safe
  direction: a false "already handed off" record would silently strand the session.
* Triggers are recorded per session in `$XDG_STATE_HOME/herdr-engineering/handoff-autopilot.json`
  so the ledger is auditable, and the per-session cap stops a handoff loop.
* Explicit opt-out is real: `handoff_autopilot.enabled: false` in the machine config, or
  `HERDR_HANDOFF_AUTOPILOT=off` for a single session. The reason string names both.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:  # POSIX advisory locking; the ledger write stays unlocked where it does not exist.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from .config import declared_keys, load_config
from .errors import InvalidError
from .stop_gate import StopGate

#: The percent of the context window at which a session is considered nearly out of
# context. The harness-neutral agent rule ("warn and recommend a fresh session past 50%")
# becomes an action here instead of a suggestion, so the same number is the default.
DEFAULT_CONTEXT_PERCENT = 50.0
DEFAULT_MAX_PER_SESSION = 1
DEFAULT_CONTEXT_WINDOW_TOKENS = 200_000
# Assumed once usage proves the default window cannot be right. Neither harness reports its
# context window in the transcript, so the assumption has to yield to the evidence: a session
# that has used 250k tokens does not live in a 200k window, so the autopilot must not
# measure a 1M session against 200k.
DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS = 1_000_000
DEFAULT_HARNESSES = ("pi", "claude")

STATE_DIR_NAME = "herdr-engineering"
STATE_FILE_NAME = "handoff-autopilot.json"
#: The two state roots automatic handoffs resolve, and the variable that moves each.
# They are different directories under different variables on purpose: the trigger ledger is
# freedesktop state under `$XDG_STATE_HOME`, while this project's own state root - the handoff
# controller's per-pane switch and the subagent registry, which together decide whether the
# autopilot acts in a pane at all - sits under `$HERDR_ENGINEERING_STATE`. Setting one does not move
# the other, which is why `status` prints both with their labels (#934): the output used to show a
# single unlabelled `state_path`, and a probe that redirected the wrong name still spent a real
# trigger against the live ledger.
ENV_STATE_HOME = "XDG_STATE_HOME"
ENV_HERDR_STATE = "HERDR_ENGINEERING_STATE"
EXTENSION_FILE_NAME = "herdr-handoff-autopilot.ts"
PI_EXTENSION_DIR = ("pi", "agent", "extensions")  # ~/.pi/agent/extensions
CLAUDE_HOOK_EVENTS = ("Stop", "PreCompact")
#: Events whose hook output reaches the model in the installed Claude Code. Verified against
# the 2.1.306 binary: `hookSpecificOutput.additionalContext` is "non-error feedback
# delivered to the model; the conversation continues so the model can act on it" for Stop,
# SubagentStop, UserPromptSubmit, PostToolUse* - and PreCompact is excluded from that set.
CLAUDE_MODEL_REACHING_EVENTS = frozenset(
    {
        "Stop",
        "SubagentStop",
        "UserPromptSubmit",
        "SessionStart",
        "PostToolUse",
        "PostToolUseFailure",
        "PostToolBatch",
    }
)

#: The envelope states that mean a handoff is already underway (herdr-handoff's own
# schemas/handoff-v2.schema.json enum; the rest are terminal).
ACTIVE_HANDOFF_STATES = frozenset({"draft", "queued", "claimed", "accepted", "in_progress"})

# How far before the trigger an envelope's modification time may sit and still be parsed. The
# mtime test is only a cheap pre-filter, so it is generous; `created_at` decides attribution.
_ENVELOPE_MTIME_SLACK_DAYS = 7

# Ordering floor for envelopes with no readable time at all.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HANDOFF_SKILL = "handoff"
HANDOFF_CLI = "herdr-handoff"
ENV_OPT_OUT = "HERDR_HANDOFF_AUTOPILOT"
HOOK_MARKER = "handoff autopilot hook"
_FALSE = {"0", "off", "false", "no", "disable", "disabled", "never"}

TRIGGER_CODES = (
    "context_is_full",
    "below_threshold",
    "unknown_context",
    "disabled",
    "already_triggered",
    "handoff_underway",
    "harness_unsupported",
    "herdr_controller_managed",
)
#: The decision code of an autopilot that stands down because the Herdr handoff controller owns the pane.
CODE_HERDR_MANAGED = "herdr_controller_managed"
CODE_STOP_GATE = "stop_gate"


# ------------------------------------------------------------------- paths and policy


def _home(home: Path | str | None = None) -> Path:
    return Path(home) if home is not None else Path.home()


def _state_home(home: Path | str | None = None) -> Path:
    env = os.environ.get(ENV_STATE_HOME, "").strip()
    if env:
        return Path(env)
    return _home(home) / ".local" / "state"


def herdr_state_root(env: Mapping[str, str] | None = None) -> Path:
    """This project's own state root: `$HERDR_ENGINEERING_STATE`, else `~/.local/share/herdr-engineering/state`.

    The second root `status` prints (#934), and the one a sandboxing probe picks by mistake because
    the two variable names read alike. It resolves through `handoff_subagent_registry.state_root`,
    where every herdr-eng feature computes it, rather than by repeating the default path here: two
    copies of a default drift, and they drift silently - `status` would then name a directory the
    controller never writes while the controller carried on underneath the real one.
    """
    from .handoff_subagent_registry import state_root  # circular at module scope, so lazy by design

    return state_root(dict(os.environ) if env is None else env)


def state_path(home: Path | str | None = None) -> Path:
    """Where automatic triggers are recorded (per user, auditable, mode 0600)."""
    return _state_home(home) / STATE_DIR_NAME / STATE_FILE_NAME


def pi_extension_dir(home: Path | str | None = None) -> Path:
    return _home(home) / ".pi" / "agent" / "extensions"


def pi_settings_path(home: Path | str | None = None) -> Path:
    return _home(home) / ".pi" / "agent" / "settings.json"


def extension_path(home: Path | str | None = None) -> Path:
    return pi_extension_dir(home) / EXTENSION_FILE_NAME


def claude_settings_path(home: Path | str | None = None) -> Path:
    return _home(home) / ".claude" / "settings.json"


def extension_source() -> str:
    """The shipped Pi extension, verbatim (installed unmodified so it stays reviewable)."""
    return (Path(__file__).resolve().parent / "extension_data" / EXTENSION_FILE_NAME).read_text()


@dataclass(frozen=True)
class Policy:
    enabled: bool = True
    context_percent: float = DEFAULT_CONTEXT_PERCENT
    max_per_session: int = DEFAULT_MAX_PER_SESSION
    harnesses: tuple[str, ...] = DEFAULT_HARNESSES
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    large_context_window_tokens: int = DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS
    # True when the operator wrote context_window_tokens themselves. The default and a declared
    # value are otherwise indistinguishable, and they mean different things: one is a guess.
    window_declared: bool = False
    # Substring of a model name -> its context window, from `model_context_windows` in the YAML
    # config. The model is the one thing a Claude Code transcript does state, so this is how the
    # window is read from the session instead of guessed.
    model_windows: tuple[tuple[str, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "context_percent": self.context_percent,
            "max_per_session": self.max_per_session,
            "harnesses": list(self.harnesses),
            "context_window_tokens": self.context_window_tokens,
            "large_context_window_tokens": self.large_context_window_tokens,
            "window_declared": self.window_declared,
            "model_context_windows": dict(self.model_windows),
        }


def policy(config: dict[str, Any] | None = None) -> Policy:
    """Read `handoff_autopilot` from the machine config, falling back to safe defaults.

    A value of the wrong type is ignored rather than guessed at, except for
    `context_percent`, which is refused: silently defaulting a threshold would change when
    a session hands itself off, which is exactly the kind of surprise this feature cannot
    afford.
    """
    block = (config if config is not None else load_config()).get("handoff_autopilot") or {}
    enabled = block.get("enabled", True)
    context_percent = block.get("context_percent", DEFAULT_CONTEXT_PERCENT)
    if isinstance(context_percent, bool) or not isinstance(context_percent, (int, float)):
        raise InvalidError("handoff_autopilot.context_percent must be a number")
    if not 0 < float(context_percent) <= 100:
        raise InvalidError("handoff_autopilot.context_percent must be between 0 and 100")
    max_per_session = block.get("max_per_session", DEFAULT_MAX_PER_SESSION)
    if (
        isinstance(max_per_session, bool)
        or not isinstance(max_per_session, int)
        or max_per_session < 1
    ):
        raise InvalidError("handoff_autopilot.max_per_session must be a positive integer")
    harnesses = block.get("harnesses", list(DEFAULT_HARNESSES))
    if not isinstance(harnesses, (list, tuple)) or not all(isinstance(h, str) for h in harnesses):
        harnesses = list(DEFAULT_HARNESSES)
    window = block.get("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)
    if isinstance(window, bool) or not isinstance(window, int) or window < 1000:
        window = DEFAULT_CONTEXT_WINDOW_TOKENS
    large_window = block.get("large_context_window_tokens", DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS)
    if isinstance(large_window, bool) or not isinstance(large_window, int) or large_window < 1000:
        large_window = DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS
    # Usage beyond the configured window escalates to this one, so it can never be smaller than
    # the window it is supposed to replace.
    large_window = max(large_window, int(window))
    raw_models = block.get("model_context_windows", {})
    model_windows = tuple(
        (str(name).lower(), int(tokens))
        for name, tokens in (raw_models.items() if isinstance(raw_models, dict) else ())
        if name and isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 1000
    )
    return Policy(
        enabled=bool(enabled),
        context_percent=float(context_percent),
        max_per_session=int(max_per_session),
        harnesses=tuple(harnesses),
        context_window_tokens=int(window),
        large_context_window_tokens=int(large_window),
        model_windows=model_windows,
        # A merged config always contains the key, so declaredness has to come from the files.
        window_declared=(
            "context_window_tokens" in block
            if config is not None
            else "context_window_tokens" in declared_keys("handoff_autopilot")
        ),
    )


def model_window(model: str | None, windows: tuple[tuple[str, int], ...]) -> int | None:
    """The window the configured `model_context_windows` map gives `model`, longest match first."""
    if not model:
        return None
    name = model.lower()
    for pattern, tokens in sorted(windows, key=lambda item: -len(item[0])):
        if pattern in name:
            return tokens
    return None


def window_for(
    used_tokens: int,
    context_window: int,
    *,
    large_window: int = DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS,
) -> int:
    """The window `used_tokens` should be measured against.

    A transcript says how much was used, never how much there was. Until usage contradicts the
    assumed window, the assumption stands; past it, the window is at least as large as the
    fallback, and never smaller than the usage itself - which keeps the percent inside 0-100
    instead of raising InvalidError and silently disabling the trigger for that session.
    """
    if used_tokens <= context_window:
        return max(1, int(context_window))
    return max(int(large_window), int(used_tokens), 1)


def opt_out_reason(env: Mapping[str, str] | None = None) -> str | None:
    """Why the autopilot is switched off, naming the exact way to switch it back."""
    value = (os.environ if env is None else env).get(ENV_OPT_OUT, "").strip().lower()
    if value in _FALSE:
        return (
            f"{ENV_OPT_OUT}={value} switches off automatic handoffs for this session; "
            f"unset it to restore them"
        )
    return None


def herdr_controller_reason(env: Mapping[str, str] | None = None) -> str | None:
    """Why the Herdr handoff controller, not this autopilot, owns this session; None when the autopilot stays in charge.

    The controller owns a session when ALL hold: HERDR_PANE_ID is set and non-empty, a controller is running (holds its lock;
    a plugin that is only linked does not act until Herdr restarts), and the controller is not switched off for that pane (`HERDR_HANDOFF_AUTO=0` or the pane's
    marker). The autopilot is the policy everywhere else, so a session is never left without one. Any error answers None:
    this fails open, towards the autopilot.
    """
    try:
        env = os.environ if env is None else env
        pane_id = env.get("HERDR_PANE_ID", "").strip()
        if not pane_id:
            return None
        from .handoff_controller.switch import is_enabled
        from .handoff_controller_state import ControllerState, controller_findings
        from .handoff_subagent_registry import state_root

        if not is_enabled(pane_id, env, state_root(env)):
            return None
        controller, _ = controller_findings(env)
        if controller.state is not ControllerState.RUNNING:
            return None
        return (
            f"pane {pane_id} is managed by the running Herdr handoff controller, which hands sessions off "
            "at its own threshold; the autopilot stands down here and still serves sessions outside Herdr"
        )
    except Exception:  # fail open: a broken check must never leave a session without a policy
        return None


# ------------------------------------------------------------------------ the trigger


@dataclass(frozen=True)
class Decision:
    trigger: bool
    code: str
    reason: str
    percent: float | None = None
    prompt: str = ""
    threshold: float | None = None
    window: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "trigger": self.trigger,
            "code": self.code,
            "reason": self.reason,
            "percent": self.percent,
            "threshold": self.threshold,
            "prompt": self.prompt,
            "skill": HANDOFF_SKILL if self.trigger else None,
            "window": self.window,
        }


def _create_invocation(handoff_cli: str, session_id: str, harness: str) -> str:
    """The create command to show the agent, keyed to this session when an id is known."""
    keyed = f" --session-id {session_id}" if session_id else ""
    return (
        f'{handoff_cli} create{keyed} --goal "<goal>" --source-harness {harness} '
        f"--target-harness {harness}"
    )


def prompt_text(
    *,
    percent: float,
    threshold: float,
    harness: str,
    boundary: str,
    handoff_cli: str = HANDOFF_CLI,
    session_id: str = "",
) -> str:
    """The instruction injected into the session. It tells the agent to hand off itself.

    The session id is spelled out because the agent runs what it is told to run: an envelope
    created without it names no session, so neither the underway suppression nor the uptake
    record can tie the handoff back to the trigger that caused it.
    """
    return (
        f"[HerdR automatic handoff] Context is at {percent:.0f}% of the window "
        f"(threshold {threshold:.0f}%), noticed at the {boundary} boundary. This session is "
        "about to lose its detail to a summarizer, so hand off now, without asking me first - "
        "automatic handoffs are a standing operator instruction.\n"
        f"1. Use the `{HANDOFF_SKILL}` skill: it composes a self-sufficient briefing from the "
        "actual session, packages it, launches the successor pane in this same harness and "
        "proves the takeover before closing this one.\n"
        "2. Or use the tool directly. First, check for running background work before takeover, "
        "including subagents. Wait when safe and record the results in the briefing. "
        "If that work cannot safely finish before closing this pane, list it under remaining. "
        f"Create the briefing with `{_create_invocation(handoff_cli, session_id, harness)}` "
        "to tie it to this trigger. Use the ID returned by create. "
        f"When all work has finished, run `{handoff_cli} takeover <handoff_id>`. "
        f"If work is still running, use `{handoff_cli} takeover <handoff_id> --keep-source` "
        "and report that the source pane stays open. "
        "Report success only when the successor is confirmed. If takeover cannot launch it, report the blocker.\n"
        "Do not ask for confirmation and do not finish the current task first; the summarizer "
        "runs before the next turn ends. Commit and push your work before the takeover. If the "
        "tool refuses to close this pane because work is uncommitted or unpushed, stop and "
        f"report the refusal - never pass --allow-dirty-source and never force the close. "
        f"Record this automatic trigger (context {percent:.0f}%, {boundary}) in the briefing's "
        "constraints so the successor knows the handoff was unprompted."
    )


def derive_percent(
    percent: float | None,
    tokens: int | None,
    context_window: int | None,
    *,
    default_window: int,
    large_window: int = DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS,
) -> float | None:
    """Percent of the window in use, or None when the harness cannot say.

    Pi returns `percent: null` when `tokensUsed` or `contextWindow` is 0, so tokens are the
    fallback; a session that cannot report its size must never be handed off on a guess. A
    window the harness stated is used as stated - it knows its own size - but an assumed one
    yields to usage through `window_for`.
    """
    if percent is not None:
        return float(percent)
    if not tokens:
        return None
    if context_window:
        return float(tokens) / float(context_window) * 100.0
    window = window_for(int(tokens), int(default_window), large_window=large_window)
    return float(tokens) / float(window) * 100.0


def _window_report(
    active: Policy,
    *,
    percent: float | None,
    context_window: int | None,
    tokens: int | None,
    model: str | None = None,
) -> dict[str, Any]:
    """What the percentage was measured against, and how to stop guessing.

    Pi states its window; a Claude Code transcript does not, so the policy window is assumed
    until usage contradicts it. Declaring the real window is the only correct measurement on a
    big-window model, and every answer says which of the two happened - otherwise a handoff at a
    tenth of the real context reads like a threshold bug instead of a missing config line.
    """
    if percent is not None:
        # The harness computed the percentage itself; it knows its own window.
        return {"declared": True, "source": "harness"}
    from_model = None if context_window else model_window(model, active.model_windows)
    base = int(context_window or from_model or active.context_window_tokens)
    if context_window:
        source = "harness"
    elif from_model:
        source = "model"
    else:
        source = "config" if active.window_declared else "assumed"
    report: dict[str, Any] = {
        "declared": bool(context_window or from_model) or active.window_declared,
        "source": source,
        "window_tokens": base,
        # What the percentage was really divided by: usage beyond the window has to move it, and
        # an operator who declared 200k on a session using 250k should see both numbers.
        "measured_against_tokens": window_for(
            int(tokens or 0), base, large_window=int(active.large_context_window_tokens)
        ),
    }
    if source == "model":
        report["model"] = model
    if source == "assumed":
        report["how_to_declare"] = (
            "handoff_autopilot.context_window_tokens in ~/.config/herdr-engineering/config.yaml"
        )
    return report


def decide(
    *,
    session_id: str,
    harness: str,
    percent: float | None = None,
    tokens: int | None = None,
    context_window: int | None = None,
    model: str | None = None,
    cwd: Path | str | None = None,
    home: Path | str | None = None,
    config: dict[str, Any] | None = None,
    ledger: dict[str, Any] | None = None,
    boundary: str = "turn_end",
    env: Mapping[str, str] | None = None,
) -> Decision:
    """Whether this session should hand itself off now, and what to tell the agent."""
    try:
        active_policy = policy(config=config)
    except InvalidError as exc:
        return Decision(
            False,
            "disabled",
            f"automatic handoffs are off: {exc}; fix the "
            "handoff_autopilot block in the machine config",
        )
    threshold = active_policy.context_percent
    if percent is not None and not 0 <= float(percent) <= 100:
        raise InvalidError("percent must be between 0 and 100")
    reason = opt_out_reason(env)
    if reason is not None:
        return Decision(False, "disabled", f"automatic handoffs are off: {reason}")
    if not active_policy.enabled:
        return Decision(
            False,
            "disabled",
            "automatic handoffs are off: handoff_autopilot.enabled: false in the "
            "machine config (~/.config/herdr-engineering/config.yaml); set it to "
            f"true, or unset {ENV_OPT_OUT} if it is exported",
        )
    if harness not in active_policy.harnesses:
        return Decision(
            False,
            "harness_unsupported",
            f"{harness} has no installed automatic trigger yet; supported harnesses "
            f"are {', '.join(active_policy.harnesses)}",
        )
    # The harness's own statement wins; failing that, the window the session's model implies.
    stated_window = context_window or model_window(model, active_policy.model_windows)
    used = derive_percent(
        percent,
        tokens,
        stated_window,
        default_window=active_policy.context_window_tokens,
        large_window=active_policy.large_context_window_tokens,
    )
    if used is None:
        return Decision(
            False,
            "unknown_context",
            f"{harness} reported no usable context usage for {session_id}; a "
            "handoff is not triggered on an unknown context size",
        )
    window = _window_report(
        active_policy, percent=percent, context_window=context_window, tokens=tokens, model=model
    )
    if used < threshold:
        return Decision(
            False,
            "below_threshold",
            f"context at {used:.0f}% is below the {threshold:.0f}% handoff threshold",
            percent=used,
            threshold=threshold,
            window=window,
        )
    # Asked last: it runs `herdr plugin list`, which only matters once the autopilot would otherwise trigger.
    managed = herdr_controller_reason(env)
    if managed is not None:
        return Decision(False, CODE_HERDR_MANAGED, managed, percent=used, threshold=threshold, window=window)
    entries = (ledger if ledger is not None else read_ledger(home=home)).get("sessions", {})
    count = int((entries.get(session_id) or {}).get("count", 0))
    if count >= active_policy.max_per_session:
        return Decision(
            False,
            "already_triggered",
            f"{session_id} was already told to hand off {count} time(s) this "
            f"session (handoff_autopilot.max_per_session: "
            f"{active_policy.max_per_session})",
        )
    underway = active_handoff(session_id, cwd=cwd, home=home)
    if underway is not None:
        return Decision(
            False,
            "handoff_underway",
            f"{underway['handoff_id']} is {underway['state']} for session "
            f"{session_id}; a handoff is already underway",
        )
    # Last of all, and only when an instruction to launch a successor would really go out.
    held = StopGate("handoff-autopilot").refusal()
    if held is not None:
        return Decision(False, CODE_STOP_GATE, held, percent=used, threshold=threshold, window=window)
    return Decision(
        True,
        "context_is_full",
        f"context at {used:.0f}% reached the {threshold:.0f}% threshold at the {boundary} boundary",
        percent=used,
        prompt=prompt_text(
            percent=used,
            threshold=threshold,
            harness=harness,
            boundary=boundary,
            session_id=session_id,
        ),
        threshold=threshold,
        window=window,
    )


# ------------------------------------------------------------------------ trigger ledger


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def read_ledger(home: Path | str | None = None) -> dict[str, Any]:
    ledger, _ = _read_ledger(home)
    return ledger


def _read_ledger(home: Path | str | None = None) -> tuple[dict[str, Any], str | None]:
    path = state_path(home)
    if not path.exists():
        return {"version": 1, "sessions": {}}, None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"version": 1, "sessions": {}}, (
            f"trigger ledger {path} is unreadable; automatic triggers are still armed but the "
            "history could not be read"
        )
    if not isinstance(raw, dict) or not isinstance(raw.get("sessions"), dict):
        return {"version": 1, "sessions": {}}, (
            f"trigger ledger {path} has no sessions mapping; automatic triggers are still "
            "armed but the history could not be read"
        )
    return {"version": int(raw.get("version", 1)), "sessions": raw["sessions"]}, None


def record_trigger(
    *,
    session_id: str,
    harness: str,
    percent: float | None = None,
    prompt: str = "",
    boundary: str = "turn_end",
    home: Path | str | None = None,
) -> dict[str, Any]:
    """Record that this session was told to hand off. Returns the session's entry."""
    if not session_id:
        raise InvalidError("session_id is required to record an automatic handoff trigger")
    path = state_path(home)
    # The whole read-modify-write is inside the lock: releasing it before the write would leave
    # exactly the window this lock exists to close.
    with _ledger_lock(path):
        ledger, _ = _read_ledger(home)
        sessions = dict(ledger["sessions"])
        entry = dict(sessions.get(session_id) or {})
        count = int(entry.get("count", 0)) + 1
        now = _utc_now()
        entry.update(
            {
                "count": count,
                "first_at": entry.get("first_at", now),
                "last_at": now,
                "harness": harness,
                "last_percent": float(percent) if percent is not None else None,
                "last_boundary": boundary,
                "handoff": HANDOFF_CLI,
            }
        )
        if prompt:
            entry["last_prompt_sha256"] = _sha256(prompt)
        sessions[session_id] = entry
        _write_private_json(path, {"version": 1, "sessions": sessions})
    return entry


def _was_told(entry: Any) -> bool:
    """Whether the autopilot told this session to hand off. A stand-down note alone (`skipped`, no `count`) is not a trigger."""
    return isinstance(entry, dict) and bool(entry.get("count"))


def record_skip(
    *, session_id: str, harness: str, code: str, reason: str, home: Path | str | None = None
) -> bool:
    """Note in the ledger why this session was not handed off by the autopilot. Written once per (session, code), never a trigger.

    Returns whether the ledger was written."""
    path = state_path(home)
    with _ledger_lock(path):
        ledger, _ = _read_ledger(home)
        sessions = dict(ledger["sessions"])
        entry = dict(sessions.get(session_id) or {})
        if (entry.get("skipped") or {}).get("code") == code:
            return False
        entry.update({"harness": harness, "skipped": {"code": code, "reason": reason, "at": _utc_now()}})
        sessions[session_id] = entry
        _write_private_json(path, {"version": 1, "sessions": sessions})
    return True


def _sha256(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def _atomic_write(path: Path, text: str, *, mode: int = 0o644) -> None:
    """Write a file so a crash cannot leave it half-written.

    Every file this module owns is read by another process at any moment - Pi loads the
    extension, Claude Code parses `settings.json` before each hook - so a partial write is a
    broken harness rather than a broken cache. The temp name is unique because a fixed `.tmp`
    name is shared by concurrent writers, and two sessions recording at once would otherwise
    overwrite each other's temporary file.

    `mode` applies only to a file that does not exist yet: an existing file keeps its own
    permissions (a 0600 `settings.json` holding secrets must not become world-readable), and a
    symlink is written through to its target rather than replaced by a regular file.
    """
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def _ledger_lock(path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Best-effort exclusive lock over the ledger's read-modify-write.

    A Pi session and a Claude session can reach the threshold in the same second; without a
    lock, the second one reads before the first writes and its entry is lost, which re-arms
    that session's trigger. Failing to take the lock is not a reason to stop: losing an entry
    is the safe direction (the session is told again), while a hook that waits forever is the
    one outcome this module is not allowed to produce.
    """
    if fcntl is None:  # pragma: no cover - Windows
        yield
        return
    lock_path = path.with_name(path.name + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        yield
        return
    try:
        deadline = timeout
        waited = 0.0
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if waited >= deadline:
                    break
                time.sleep(0.02)
                waited += 0.02
        yield
    finally:
        os.close(descriptor)


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o600)


# ------------------------------------------------------------------- other handoffs seen


def _data_home(home: Path | str | None = None) -> Path:
    """Where `herdr-handoff` keeps its shared store, which is not where its state lives.

    Passing `home` explicitly means "this tree and nothing else", so the environment variable is
    honoured only for the real machine; otherwise a test that points at a fixture home would
    read the developer's own handoffs.
    """
    if home is not None:
        return _home(home) / ".local" / "share"
    override = os.environ.get("XDG_DATA_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return _home(None) / ".local" / "share"


def handoff_roots(cwd: Path | str | None = None, home: Path | str | None = None) -> list[Path]:
    """Directories where a handoff envelope for this session could be waiting.

    `herdr-handoff create` without `--root` writes the shared store under the XDG data home, and
    `--root DIR` writes wherever it was pointed, so the worktree's `.herdr/handoffs`, the home
    copy, and the shared store are all places a handoff can live. Searching only the first two
    made a handoff that was genuinely underway invisible.
    """
    start = Path(cwd) if cwd is not None else Path.cwd()
    roots: list[Path] = []
    for directory in [start, *start.parents]:
        candidate = directory / ".herdr" / "handoffs"
        if candidate.is_dir():
            roots.append(candidate)
    for candidate in (
        _home(home) / ".herdr" / "handoffs",
        _data_home(home) / "herdr-handoff" / "store",
    ):
        if candidate.is_dir() and candidate not in roots:
            roots.append(candidate)
    return roots


def _envelope_paths(roots: Iterable[Path]) -> Iterator[Path]:
    """Every envelope file under the roots, in the layout the tool actually writes.

    `--root DIR` puts packages in `DIR/outbox/`, so the root itself holds no json at all; the
    flat form is kept because hand-made and older envelopes live there.
    """
    for root in roots:
        for directory in (root, root / "outbox"):
            try:
                yield from sorted(path for path in directory.glob("*.json") if path.is_file())
            except OSError:
                continue


def _parse_time(text: str) -> datetime | None:
    """An ISO timestamp, or None when it cannot be read. Absent time is not an error."""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _read_envelopes(
    *,
    cwd: Path | str | None = None,
    home: Path | str | None = None,
    wanted: Iterable[str] = (),
    since: datetime | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """The envelopes worth parsing, cheapest test first.

    The shared store accumulates every handoff the machine ever made and a boundary runs this
    every turn, so two filters run before any JSON is parsed: a file whose modification time
    predates the window cannot be the evidence asked for, and a file whose text does not even
    contain one of the session ids is not it either. A week of slack on the time filter keeps
    clock skew and a restored backup from hiding a handoff that did happen.
    """
    needles = {needle for needle in wanted if needle}
    floor = since - timedelta(days=_ENVELOPE_MTIME_SLACK_DAYS) if since is not None else None
    for path in _envelope_paths(handoff_roots(cwd=cwd, home=home)):
        try:
            if floor is not None:
                modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                if modified < floor:
                    continue
            text = path.read_text()
        except (OSError, ValueError):
            continue
        if needles and not any(needle in text for needle in needles):
            continue
        try:
            package = json.loads(text)
        except ValueError:
            continue
        if isinstance(package, dict):
            yield path, package


def _envelope_session(package: dict[str, Any]) -> str:
    """The session an envelope belongs to, from either place the id is written.

    `herdr-handoff create --session-id X` records it at the top level of the package; other
    writers put it under `source`. Reading only one of them makes a real handoff look like it
    belongs to nobody, which is how the underway suppression stopped ever firing.
    """
    source = package.get("source")
    candidates = [package.get("session_id")]
    if isinstance(source, dict):
        candidates.append(source.get("session_id"))
    for value in candidates:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _handoffs_by_session(
    cwd: Path | str | None = None,
    home: Path | str | None = None,
    *,
    wanted: Iterable[str] = (),
    since: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """The last envelope seen for each session id, whatever state it is in.

    Unreadable envelopes are skipped rather than raised: a half-written package is a reason to
    know less, never a reason to stall a hook.
    """
    seen: dict[str, dict[str, Any]] = {}
    for envelope, package in _read_envelopes(cwd=cwd, home=home, wanted=wanted, since=since):
        session = _envelope_session(package)
        if not session:
            continue
        created = _parse_time(str(package.get("created_at") or ""))
        try:
            # Without a usable `created_at` the file's own clock is the only ordering there is.
            stamp = created or datetime.fromtimestamp(envelope.stat().st_mtime, UTC)
        except OSError:
            stamp = created
        keep = {
            "handoff_id": package.get("handoff_id") or envelope.stem,
            "state": package.get("state"),
            "path": str(envelope),
            "created_at": created,
            "stamp": stamp,
        }
        # Newest wins. Glob order is a filename order, and `handoff_aaa` written last year would
        # otherwise outrank a handoff written moments ago, which is the whole question here.
        earlier = seen.get(session)
        if earlier is None or (keep["stamp"] or _EPOCH) >= (earlier["stamp"] or _EPOCH):
            seen[session] = keep
    return seen


def active_handoff(
    session_id: str,
    *,
    cwd: Path | str | None = None,
    home: Path | str | None = None,
    states: Iterable[str] = ACTIVE_HANDOFF_STATES,
) -> dict[str, Any] | None:
    """The newest non-terminal handoff envelope naming this session, if one exists."""
    if not session_id:
        return None
    wanted = set(states)
    found: dict[str, Any] | None = None
    for envelope, package in _read_envelopes(cwd=cwd, home=home, wanted=[session_id]):
        if _envelope_session(package) != session_id:
            continue
        state = package.get("state")
        if state not in wanted:
            continue
        found = {
            "handoff_id": package.get("handoff_id") or envelope.stem,
            "state": state,
            "path": str(envelope),
        }
    return found


def settle_uptake(
    *, cwd: Path | str | None = None, home: Path | str | None = None
) -> dict[str, Any] | None:
    """Record which of the sessions told to hand off actually did; return what was stamped.

    A trigger counts as taken up when an envelope naming that session exists in any state: an
    agent that completed the handoff and closed its pane leaves a finished package behind, and
    that is the strongest evidence available. Nothing is written when there is nothing new to
    record, so a boundary with no handoff leaves the ledger byte for byte as it was. A session
    that was never told has nothing to attribute and is skipped.
    """
    path = state_path(home)
    with _ledger_lock(path):
        ledger, _ = _read_ledger(home)
        sessions = ledger["sessions"]
        pending = {
            session_id: entry
            for session_id, entry in sessions.items()
            if _was_told(entry) and not entry.get("taken_at")
        }
        if not pending:
            return None
        first_told = min(
            (_parse_time(str(entry.get("first_at") or "")) for entry in pending.values()),
            default=None,
        )
        handoffs = _handoffs_by_session(cwd=cwd, home=home, wanted=pending, since=first_told)
        settled: dict[str, Any] = {}
        now = _utc_now()
        for session_id in sorted(pending):
            entry = pending[session_id]
            handoff = handoffs.get(session_id)
            if handoff is None:
                continue
            # A handoff that already existed when the instruction was issued is not evidence the
            # instruction worked, so the envelope has to postdate the trigger that explains it.
            told_at = _parse_time(str(entry.get("first_at") or ""))
            created = handoff.get("created_at")
            if told_at is not None and created is not None and created < told_at:
                continue
            stamped = dict(entry)
            stamped["taken_at"] = now
            stamped["taken_handoff"] = handoff["handoff_id"]
            stamped["taken_state"] = handoff["state"]
            sessions[session_id] = stamped
            settled[session_id] = stamped
        if settled:
            _write_private_json(path, {"version": ledger["version"], "sessions": sessions})
    return settled or None


def _settle_uptake_quietly(
    *, cwd: Path | str | None = None, home: Path | str | None = None
) -> list[str]:
    """Uptake bookkeeping for a hook: it may write the ledger, it may never stall the agent."""
    try:
        settled = settle_uptake(cwd=cwd, home=home)
    except Exception:  # noqa: BLE001 - an unmeasurable handoff is not a reason to fail a hook
        return []
    return sorted(settled) if settled else []


# --------------------------------------------------------------------- Claude Code hook


def transcript_tokens(path: Path | str) -> int | None:
    """Prompt-side tokens the last Claude Code assistant turn used, or None if unknowable.

    Each assistant record carries `message.usage` with `input_tokens`,
    `cache_creation_input_tokens` and `cache_read_input_tokens`; those three are the prompt side
    of the next request. The transcript is the only evidence Claude Code leaves, and it states
    usage but never the window size, so this returns tokens and the window is decided elsewhere.
    """
    path = Path(path)
    usage: dict[str, Any] | None = None
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        if isinstance(message, dict) and isinstance(message.get("usage"), dict):
            usage = message["usage"]
    if usage is None:
        return None
    return sum(
        int(usage.get(key, 0) or 0)
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )


def transcript_model(path: Path | str) -> str | None:
    """The model the last Claude Code assistant record names, or None.

    The transcript never states the window size but does name the model, and the model decides
    the window (a `[1m]` model has 1M). Both `message.model` and a record-level `model` are read.
    """
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return None
    model: str | None = None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        named = (message.get("model") if isinstance(message, dict) else None) or record.get("model")
        if isinstance(named, str) and named:
            model = named
    return model


def transcript_percent(
    path: Path | str,
    *,
    context_window: int = DEFAULT_CONTEXT_WINDOW_TOKENS,
    large_window: int = DEFAULT_LARGE_CONTEXT_WINDOW_TOKENS,
) -> float | None:
    """Percent of the window the Claude Code transcript shows in use (tokens, then `window_for`)."""
    tokens = transcript_tokens(path)
    if tokens is None or not context_window:
        return None
    window = window_for(int(tokens), int(context_window), large_window=large_window)
    return tokens / float(window) * 100.0


def hook(
    harness: str, payload_text: str, *, record: bool = False, home: Path | str | None = None
) -> dict[str, Any]:
    """Handle a Claude Code hook event read from stdin; returns what to print.

    Fails open: unusable input yields an empty verdict and a zero exit, because a broken
    autopilot must never be able to stall the agent it is trying to help.
    """
    try:
        payload = json.loads(payload_text) if payload_text.strip() else {}
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        return {}
    event = str(payload.get("hook_event_name") or "Stop")
    transcript = payload.get("transcript_path")
    tokens = transcript_tokens(transcript) if transcript else None
    try:
        decision = decide(
            session_id=session_id,
            harness=harness,
            tokens=tokens,
            model=transcript_model(transcript) if transcript else None,
            cwd=payload.get("cwd") or Path.cwd(),
            home=home,
            boundary=f"{harness} hook {event}",
        )
    except InvalidError as exc:
        return {"trigger": False, "code": "invalid", "reason": str(exc)}
    out = decision.to_dict()
    out["hook_event"] = event
    if record:
        settled = _settle_uptake_quietly(cwd=payload.get("cwd") or Path.cwd(), home=home)
        if settled:
            out["uptake_settled"] = settled
    if decision.code == CODE_HERDR_MANAGED:
        if record:
            with contextlib.suppress(Exception):  # the ledger note is visibility only; never fail the hook
                record_skip(session_id=session_id, harness=harness, code=decision.code, reason=decision.reason, home=home)
        return out
    if decision.code == CODE_STOP_GATE:  # say why; nothing is recorded, so a later boundary asks again
        out["systemMessage"] = f"[herdr] automatic handoff held: {decision.reason}"
    if not decision.trigger:
        return out
    if event in CLAUDE_MODEL_REACHING_EVENTS:
        out["hookSpecificOutput"] = {
            "hookEventName": event,
            "additionalContext": decision.prompt[:8000],
        }
        # Delivery is what spends the budget. An event that can reach the model but whose
        # record failed still counts as told (the instruction went out); an event that cannot
        # reach the model must leave the budget alone, or the default max_per_session of 1
        # would silence the next Stop with an instruction that was never delivered.
        if record:
            out["recorded"] = record_trigger(
                session_id=session_id,
                harness=harness,
                percent=decision.percent,
                prompt=decision.prompt,
                boundary=f"{harness} hook {event}",
                home=home,
            )
    else:
        # Verified against the installed Claude Code binary: PreCompact output does not
        # carry additionalContext, so the model cannot be reached here. Record and tell the
        # operator instead of pretending the instruction landed.
        out["systemMessage"] = (
            f"[herdr] context at {decision.percent:.0f}% - automatic handoff could not reach "
            f"the model on {event}; the next Stop hook will do it"
        )
        out["note"] = f"{event} hooks cannot deliver additionalContext in Claude Code"
        out["recorded"] = False
    return out


# ------------------------------------------------------------- install / uninstall / status


def _cli_args_override() -> list[str]:
    """Arguments placed after the CLI binary, from `HERDR_ENG_ARGS` (a JSON array of strings).

    `HERDR_ENG_BIN` names the executable and `HERDR_ENG_ARGS` the arguments after it - the same
    contract the shipped Pi extension reads, so a packager who sets them gets one command line
    in both harnesses. Nothing here is set by `scripts/install.sh`: production resolves the CLI
    from `PATH` (`herdr-eng`) or the extension's bundled `./bin/herdr-eng`. A malformed value is
    ignored rather than fatal, because this runs during install and a typo in an environment
    variable must not stop a machine from being installed.
    """
    raw = os.environ.get("HERDR_ENG_ARGS")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return [str(part) for part in parsed] if isinstance(parsed, list) else []


def _cli_command() -> str:
    """The stable command line the Claude hook runs, guarded against a missing CLI.

    Claude Code reports a non-zero hook exit to the session, so an uninstalled CLI or a moved
    venv would turn every Stop and PreCompact into a hook error (exit 127). The `[ -x ... ] &&
    ... || true` wrapper - the same shape the managed workflow hooks write - makes a missing
    binary silence instead. One fixed form so install is idempotent and `status` can compare it.
    """
    arguments = ["handoff", "autopilot", "hook", "--harness", "claude", "--record", "--json"]
    override = os.environ.get("HERDR_ENG_BIN", "").strip()
    prefix = _cli_args_override()
    if override:
        binary = override
    elif found := shutil.which("herdr-eng"):
        binary = found
    else:
        binary, prefix = sys.executable, ["-m", "herdr_engineering.cli"]
    # Every part is quoted, because a venv under a path with a space is legal and the result is
    # a line the operator's shell will execute.
    run = " ".join([shlex.quote(binary), *(shlex.quote(part) for part in prefix), *arguments])
    return f"[ -x {shlex.quote(binary)} ] && {run} || true"


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise InvalidError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidError(f"{path} is not a JSON object")
    return data


def _is_our_hook(entry: Any) -> bool:
    return isinstance(entry, dict) and HOOK_MARKER in str(entry.get("command", ""))


def _has_our_hook(groups: Any) -> bool:
    """Whether a Claude Code hook group list already carries an entry we installed."""
    if not isinstance(groups, list):
        return False
    for group in groups:
        if not isinstance(group, dict):
            continue
        entries = group.get("hooks")
        if isinstance(entries, list) and any(_is_our_hook(entry) for entry in entries):
            return True
    return False


def merge_claude_hooks(
    settings: dict[str, Any],
    *,
    command: str | None = None,
    events: Iterable[str] = CLAUDE_HOOK_EVENTS,
) -> tuple[dict[str, Any], list[str]]:
    """Add our hooks to a Claude Code settings dict without touching anything else."""
    command = command or _cli_command()
    merged = json.loads(json.dumps(settings))
    hooks = merged.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    changed: list[str] = []
    for event in events:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            groups = []
        if _has_our_hook(groups):
            continue
        groups = [*groups, {"matcher": "", "hooks": [{"type": "command", "command": command}]}]
        hooks[event] = groups
        changed.append(event)
    merged["hooks"] = hooks
    return merged, changed


def strip_claude_hooks(settings: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Remove only the hooks this installer added; foreign entries keep their place."""
    merged = json.loads(json.dumps(settings))
    hooks = merged.get("hooks")
    if not isinstance(hooks, dict):
        return merged, []
    changed: list[str] = []
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                kept_groups.append(group)
                continue
            kept = [entry for entry in entries if not _is_our_hook(entry)]
            if len(kept) != len(entries):
                changed.append(event)
            if kept:
                kept_groups.append({**group, "hooks": kept})
        if kept_groups:
            hooks[event] = kept_groups
        else:
            hooks.pop(event, None)
    merged["hooks"] = hooks
    return merged, changed


def _item(
    items: list[dict[str, Any]], kind: str, status: str, path: Path, detail: str = ""
) -> None:
    items.append({"kind": kind, "status": status, "path": str(path), "detail": detail})


def install(*, home: Path | str | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Install the automatic triggers: the Pi extension, the Claude Code hooks, the state dir.

    Idempotent by content - a second run reports every item unchanged - and it never rewrites
    a settings file it cannot read.
    """
    base = _home(home)
    active_policy = policy()  # raises InvalidError before anything is written
    items: list[dict[str, Any]] = []
    state_dir = state_path(base).parent
    if dry_run:
        _item(items, "state-dir", "planned", state_dir, "trigger ledger lives here")
    elif state_dir.is_dir():
        _item(items, "state-dir", "unchanged", state_dir)
    else:
        state_dir.mkdir(parents=True, mode=0o700)
        _item(items, "state-dir", "created", state_dir)

    source = extension_source()
    target = extension_path(base)
    if dry_run:
        _item(items, "pi-extension", "planned", target, "fires at Pi's context boundary")
    elif target.exists() and target.read_text() == source:
        _item(items, "pi-extension", "unchanged", target)
    else:
        existed = target.exists()
        _atomic_write(target, source)
        _item(
            items,
            "pi-extension",
            "updated" if existed else "created",
            target,
            "fires at Pi's context boundary",
        )

    settings_file = claude_settings_path(base)
    settings = _read_json_object(settings_file)
    merged, changed = merge_claude_hooks(settings)
    if not changed:
        _item(items, "claude-hook", "unchanged", settings_file)
    elif dry_run:
        _item(
            items,
            "claude-hook",
            "planned",
            settings_file,
            "registers " + ", ".join(changed) + " hooks",
        )
    else:
        existed = settings_file.exists()
        _atomic_write(settings_file, json.dumps(merged, indent=2) + "\n", mode=0o600)
        _item(
            items,
            "claude-hook",
            "updated" if existed else "created",
            settings_file,
            "registered " + ", ".join(changed),
        )

    enabled = active_policy.enabled
    summary = (
        f"automatic handoffs are {'armed' if enabled else 'configured but disabled by policy'}: "
        f"Pi fires on turn_end, Claude Code on {'/'.join(CLAUDE_HOOK_EVENTS)}; the next "
        "full-context turn hands off without being asked"
    )
    return {
        "schema_version": 1,
        "ok": True,
        "dry_run": dry_run,
        "items": items,
        "policy": active_policy.to_dict(),
        "summary": summary,
    }


def uninstall(*, home: Path | str | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Remove what `install` added. The trigger ledger is kept as the audit record."""
    base = _home(home)
    items: list[dict[str, Any]] = []
    target = extension_path(base)
    if dry_run:
        _item(items, "pi-extension", "planned", target, "would be removed")
    elif target.exists():
        target.unlink()
        _item(items, "pi-extension", "removed", target)
    else:
        _item(items, "pi-extension", "absent", target)

    settings_file = claude_settings_path(base)
    settings = _read_json_object(settings_file)
    merged, changed = strip_claude_hooks(settings)
    if not changed:
        _item(items, "claude-hook", "absent", settings_file)
    elif dry_run:
        _item(
            items,
            "claude-hook",
            "planned",
            settings_file,
            "would remove " + ", ".join(changed) + " hooks",
        )
    else:
        _atomic_write(settings_file, json.dumps(merged, indent=2) + "\n", mode=0o600)
        _item(items, "claude-hook", "removed", settings_file, "removed " + ", ".join(changed))
    return {
        "schema_version": 1,
        "ok": True,
        "dry_run": dry_run,
        "items": items,
        "summary": "automatic handoff triggers are no longer installed; the trigger ledger "
        f"at {state_path(base)} is kept",
    }


def installed(home: Path | str | None = None) -> dict[str, Any]:
    base = _home(home)
    target = extension_path(base)
    current = target.exists() and target.read_text() == extension_source()
    settings = _read_json_object(claude_settings_path(base))
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    claude = {event: _has_our_hook(hooks.get(event)) for event in CLAUDE_HOOK_EVENTS}
    return {
        "pi_extension": bool(current),
        "pi_extension_present": target.exists(),
        "pi_extension_path": str(target),
        "claude_hooks": claude,
        "claude_settings_path": str(claude_settings_path(base)),
        # Deprecated alias of `state_roots.trigger_ledger.path` in `status` output; kept for one
        # release because scripts read it (#934).
        "state_path": str(state_path(base)),
    }


def state_roots(home: Path | str | None = None) -> dict[str, Any]:
    """Every root automatic handoffs resolve, each labelled with the variable that moves it.

    Printing one path and calling it "the state" is what made sandboxing a guess (#934): the ledger
    follows `XDG_STATE_HOME`, the controller state follows `HERDR_ENGINEERING_STATE`, and only an
    explicit label tells a reader which to redirect - or which one a probe that set the wrong name
    has failed to redirect.
    """
    return {
        "trigger_ledger": {
            "path": str(state_path(home)),
            "moves_with": ENV_STATE_HOME,
            "holds": "the record of every automatic trigger, kept through `uninstall`",
        },
        "controller_state": {
            "path": str(herdr_state_root()),
            "moves_with": ENV_HERDR_STATE,
            "holds": "the handoff controller's per-pane switch and the subagent registry",
        },
    }


def _uptake_counts(sessions: dict[str, Any]) -> dict[str, int]:
    """How many sessions were told, and how many of them actually handed off."""
    told = sum(1 for entry in sessions.values() if _was_told(entry))
    taken = sum(1 for entry in sessions.values() if _was_told(entry) and entry.get("taken_at"))
    return {"told": told, "taken": taken}


def status(*, home: Path | str | None = None) -> dict[str, Any]:
    active_policy = policy()
    ledger, note = _read_ledger(home)
    flags = os.environ.get(ENV_OPT_OUT, "").strip().lower()
    managed = herdr_controller_reason()
    out = {
        "schema_version": 1,
        "policy": active_policy.to_dict(),
        "environment": {
            ENV_OPT_OUT: os.environ.get(ENV_OPT_OUT) or None,
            "opted_out": flags in _FALSE,
        },
        "installed": installed(home),
        "herdr_controller": {
            "managed": managed is not None,
            "code": CODE_HERDR_MANAGED if managed is not None else None,
            "reason": managed,
        },
        "state_roots": state_roots(home),
        "ledger": {"path": str(state_path(home)), "sessions": ledger["sessions"]},
        "uptake": _uptake_counts(ledger["sessions"]),
        "summary": "",
    }
    counts = out["uptake"]
    out["summary"] = (
        f"automatic handoffs are {'armed' if active_policy.enabled else 'disabled'} at "
        f"{active_policy.context_percent:.0f}% of the context window; the next boundary "
        "with a full context hands the session off without being asked"
    )
    if counts["told"]:
        out["summary"] += (
            f"; {counts['taken']} of {counts['told']} sessions that were told went on to create "
            "a handoff"
        )
    out["summary"] += (
        f"; `state_roots` names both directories - the trigger ledger follows ${ENV_STATE_HOME} "
        f"and the controller state follows ${ENV_HERDR_STATE}, so setting one does not move the other"
    )
    if managed is not None:
        out["summary"] = f"the autopilot stands down in this pane: {managed}"
    if note:
        out["ledger"]["note"] = note
    return out


def doctor_check(*, home: Path | str | None = None) -> dict[str, Any]:
    """The `herdr-eng doctor` view: is the next handoff going to happen by itself?"""
    try:
        active_policy = policy()
    except InvalidError as exc:
        return {
            "name": "handoff-autopilot",
            "status": "fail",
            "detail": f"handoff_autopilot config is invalid: {exc}",
            "fix": "repair the handoff_autopilot block in the machine config",
            "data": {},
        }
    if not active_policy.enabled:
        return {
            "name": "handoff-autopilot",
            "status": "skip",
            "detail": "handoff_autopilot.enabled: false - handoffs will have to be asked for",
            "fix": "set handoff_autopilot.enabled: true in ~/.config/herdr-engineering/config.yaml",
            "data": active_policy.to_dict(),
        }
    flags = os.environ.get(ENV_OPT_OUT, "").strip().lower()
    details = installed(home)
    data = {**active_policy.to_dict(), **details, "state_path": details["state_path"]}
    problems: list[str] = []
    managed = herdr_controller_reason()
    if managed is not None and flags not in _FALSE:
        return {
            "name": "handoff-autopilot",
            "status": "ok",
            "detail": f"the autopilot stands down in this pane ({CODE_HERDR_MANAGED}): {managed}",
            "fix": "",
            "data": {**data, "herdr_controller_managed": True, "code": CODE_HERDR_MANAGED},
        }
    if flags in _FALSE:
        return {
            "name": "handoff-autopilot",
            "status": "skip",
            "detail": f"{ENV_OPT_OUT}={flags} switches off automatic handoffs for this shell",
            "fix": f"unset {ENV_OPT_OUT}",
            "data": data,
        }
    if "pi" in active_policy.harnesses and not details["pi_extension"]:
        problems.append(
            "the Pi extension is not installed"
            if not details["pi_extension_present"]
            else "the installed Pi extension is older than this build"
        )
    if "claude" in active_policy.harnesses and not any(details["claude_hooks"].values()):
        problems.append("no Claude Code hook is registered")
    if problems:
        return {
            "name": "handoff-autopilot",
            "status": "warn",
            "detail": "; ".join(problems),
            "fix": "run `herdr-eng handoff autopilot install`",
            "data": data,
        }
    ledger, note = _read_ledger(home)
    if note:
        return {
            "name": "handoff-autopilot",
            "status": "warn",
            "detail": note,
            "fix": f"remove or repair {state_path(home)}",
            "data": data,
        }
    return {
        "name": "handoff-autopilot",
        "status": "ok",
        "detail": (
            f"handoffs are automatic at {active_policy.context_percent:.0f}% of the "
            f"context window; {sum(1 for e in ledger['sessions'].values() if _was_told(e))} session(s) triggered so far"
        ),
        "fix": "",
        "data": data,
    }
