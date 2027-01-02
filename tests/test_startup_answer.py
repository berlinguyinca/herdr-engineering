import pytest

from herdr_engineering.answer_target import AnswerTarget
from herdr_engineering.terminal_gateway import answer_request


def test_unidentified_codex_startup_requires_exact_folder_screen_and_target():
    fields = dict(
        workspace="w", tab="t", pane="p", terminal="term", agent="codex", startup="/project"
    )
    pane = dict(
        workspace_id="w", tab_id="t", pane_id="p", terminal_id="term", agent="codex", cwd="/project"
    )
    screen = [
        "Folder access",
        "/project",
        "Trust this folder?",
        "› 1. Trust and continue",
        "  2. Back to Agent Command Center",
        "Enter to confirm · Esc to exit",
    ]
    target = AnswerTarget.parse(fields, "p")
    assert target.matches([pane])
    assert not target.matches([dict(pane, cwd="/other")])
    assert not target.matches([dict(pane, agent_session={"kind": "id", "value": "later"})])
    assert not target.matches([pane, pane])
    assert target.permits(*answer_request({"screen": screen, "keys": ["enter"]}))
    assert not target.permits(screen, ["enter", "enter"], None)
    assert not target.permits(screen, None, "hello")
    assert not target.permits(["other"], ["enter"], None)
    with pytest.raises(ValueError):
        AnswerTarget.parse(dict(fields, agent="pi"), "p")
