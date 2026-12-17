### Fix: Claude Code agent worktrees no longer block `herdr-eng fleet update`

- Why: `.claude/worktrees/` holds Claude Code subagent worktrees inside the checkout, and `herdr-eng fleet update` refuses to run while `git status --porcelain` prints anything, so a leftover agent worktree on the controller stopped every rollout until it was moved by hand.
- What users and agents see now: the directory is ignored, so a rollout is no longer blocked by it; the rest of `.claude/` stays visible.
- Tests: `tests/test_gitignore_agent_worktrees.py`.