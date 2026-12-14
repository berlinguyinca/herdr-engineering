"""The fixed drain order typed into a session whose context is nearly full.

Step 4 names the exact command: a session that sees nothing to commit otherwise stops without a
briefing (qwen4 did, in the end-to-end run), and `herdr-handoff create` records the source pane
the controller matches the briefing by only when `--source-pane` is given. The same
briefing ID is used for takeover so the controller can reuse a successor the agent
has already launched."""
from .base import Harness

SOURCE_LAUNCH_CONSTRAINT = "Source launches successor"

DRAIN_ORDER_KNOWN = (
    "Context is nearly full; hand off now. "
    "1) Start no new work. "
    "2) Wait for your subagents to finish. "
    "3) If you changed files, commit and push them to the feature branch, never main. "
    "4) Always, even with nothing to commit, write the briefing: herdr-handoff create --source-pane \"$HERDR_PANE_ID\" --target-harness {target} --goal \"<the task>\" --resume-point \"<the next step>\" "
    f'--constraint "{SOURCE_LAUNCH_CONSTRAINT}"\n'
    "Include one --completed, --remaining, --decision, --risk or --next-command per item. "
    "5) Use the ID returned by create: herdr-handoff takeover <handoff_id> --keep-source. "
    "Stop only after the successor is confirmed. If takeover fails, report the blocker. "
    "Your successor may ask you questions; answer them."
)

DRAIN_ORDER_UNKNOWN_SUBAGENTS = (
    "Context is nearly full; hand off now. "
    "1) Start no new work. "
    "2) List your background agents, then wait for them to finish. "
    "3) If you changed files, commit and push them to the feature branch, never main. "
    "4) Always, even with nothing to commit, write the briefing: herdr-handoff create --source-pane \"$HERDR_PANE_ID\" --target-harness {target} --goal \"<the task>\" --resume-point \"<the next step>\" "
    f'--constraint "{SOURCE_LAUNCH_CONSTRAINT}"\n'
    "Include one --completed, --remaining, --decision, --risk or --next-command per item. "
    "5) Use the ID returned by create: herdr-handoff takeover <handoff_id> --keep-source. "
    "Stop only after the successor is confirmed. If takeover fails, report the blocker. "
    "Your successor may ask you questions; answer them."
)


def drain_order(subagents_known: bool, handoff_target: Harness) -> str:
    template = DRAIN_ORDER_KNOWN if subagents_known else DRAIN_ORDER_UNKNOWN_SUBAGENTS
    return template.format(target=handoff_target.value)
