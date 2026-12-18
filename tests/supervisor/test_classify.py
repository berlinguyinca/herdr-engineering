from pathlib import Path

import pytest

from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.models import Harness, PromptKind

FIXTURES = Path(__file__).parent / "fixtures"

# fixture -> (harness, kind). Real captures first, synthetic_* are built from documented formats.
EXPECTED = {
    "claude_idle.txt": (Harness.CLAUDE, PromptKind.DONE_IDLE),
    "claude_done.txt": (Harness.CLAUDE, PromptKind.DONE_IDLE),
    "claude_login_prompt.txt": (Harness.CLAUDE, PromptKind.AUTH_REQUIRED),
    "pi_idle.txt": (Harness.PI, PromptKind.DONE_IDLE),
    "pi_retryable_error.txt": (Harness.PI, PromptKind.ERROR_STALL),
    "codex_idle.txt": (Harness.CODEX, PromptKind.DONE_IDLE),
    "codex_usage_limit.txt": (Harness.CODEX, PromptKind.USAGE_LIMIT),
    "synthetic_claude_bash_permission_pytest.txt": (Harness.CLAUDE, PromptKind.PERMISSION),
    "synthetic_claude_bash_permission_force_push.txt": (Harness.CLAUDE, PromptKind.PERMISSION),
    "synthetic_claude_bash_permission_git_status.txt": (Harness.CLAUDE, PromptKind.PERMISSION),
    "synthetic_claude_bash_permission_with_description.txt": (Harness.CLAUDE, PromptKind.PERMISSION),
    "synthetic_claude_edit_permission.txt": (Harness.CLAUDE, PromptKind.PERMISSION),
    "synthetic_claude_question_choice.txt": (Harness.CLAUDE, PromptKind.QUESTION_CHOICE),
    "synthetic_claude_freeform_question.txt": (Harness.CLAUDE, PromptKind.QUESTION_FREEFORM),
    "synthetic_codex_command_approval.txt": (Harness.CODEX, PromptKind.PERMISSION),
    "synthetic_codex_command_approval_rm.txt": (Harness.CODEX, PromptKind.PERMISSION),
    "synthetic_pi_continue_confirm.txt": (Harness.PI, PromptKind.CONTINUE_CONFIRM),
    "synthetic_claude_usage_limit_banner.txt": (Harness.CLAUDE, PromptKind.USAGE_LIMIT),
    "synthetic_claude_unsent_input.txt": (Harness.CLAUDE, PromptKind.UNSENT_INPUT),
    "synthetic_claude_stale_login_old_error.txt": (Harness.CLAUDE, PromptKind.AUTH_REQUIRED),
    "synthetic_pi_stream_ended_loop.txt": (Harness.PI, PromptKind.STREAM_ENDED_LOOP),
    "synthetic_pi_stream_ended_single.txt": (Harness.PI, PromptKind.ERROR_STALL),
    "synthetic_pi_redraw_garbled.txt": (Harness.PI, PromptKind.REDRAW_GARBLED),
    "synthetic_claude_ci_unit_gates_hang.txt": (Harness.CLAUDE, PromptKind.CI_UNIT_GATES_HANG),
    "synthetic_claude_ci_unit_gates_running.txt": (Harness.CLAUDE, PromptKind.DONE_IDLE),
}


def read(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_every_fixture_is_covered():
    assert {p.name for p in FIXTURES.glob("*.txt")} == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_fixture_kind(name):
    harness, kind = EXPECTED[name]
    assert classify(read(name), harness).kind is kind


def test_bash_permission_extracts_command_and_keys():
    result = classify(read("synthetic_claude_bash_permission_pytest.txt"), Harness.CLAUDE)
    assert result.action is not None and result.action.startswith("python -m pytest tests/test_widget.py")
    assert result.proposed_keys == ("enter",)
    assert "Do you want to proceed?" in result.excerpt


def test_force_push_command_is_extracted():
    result = classify(read("synthetic_claude_bash_permission_force_push.txt"), Harness.CLAUDE)
    assert result.action is not None and "git push --force origin main" in result.action


def test_edit_permission_action_names_the_file():
    result = classify(read("synthetic_claude_edit_permission.txt"), Harness.CLAUDE)
    assert result.action == "edit src/widget.py"


def test_codex_command_and_keys():
    result = classify(read("synthetic_codex_command_approval.txt"), Harness.CODEX)
    assert result.action == "make -C cdf2ms lint"
    assert result.proposed_keys == ("y",)


def test_pi_confirm_keys():
    result = classify(read("synthetic_pi_continue_confirm.txt"), Harness.PI)
    assert result.proposed_keys == ("y", "enter")


def test_choice_question_proposes_no_keys():
    result = classify(read("synthetic_claude_question_choice.txt"), Harness.CLAUDE)
    assert result.proposed_keys == ()
    assert result.action == "Which database should the new service use?"


def test_ansi_codes_are_ignored():
    text = "\x1b[1mDo you want to proceed?\x1b[0m\n\x1b[36m❯ 1. Yes\x1b[0m\n  2. No\n"
    assert classify("Bash command\n\n  ls\n\n" + text, Harness.CLAUDE).kind is PromptKind.PERMISSION


def test_prose_mentioning_limits_is_not_an_error():
    text = "⏺ The weekly limit message you saw is from the API.\n\n❯\n"
    assert classify(text, Harness.CLAUDE).kind is PromptKind.DONE_IDLE


def test_empty_screen_is_none():
    assert classify("", Harness.CLAUDE).kind is PromptKind.NONE


def test_a_long_codex_edit_prompt_is_not_cut_before_a_guarded_path_can_show():
    filler = "  " + " ".join(f"file{i}.py" for i in range(40))
    screen = ("  Would you like to make the following edits?\n\n" + filler + "\n  .claude/settings.json\n\n"
              "› 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n")
    result = classify(screen, Harness.CODEX)
    assert result.kind is PromptKind.PERMISSION and result.action is not None
    assert ".claude/settings.json" in result.action
