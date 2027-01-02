"""Explicit identity binding for human answers to a displayed prompt."""

import pytest

from herdr_engineering.terminal_gateway import AnswerTarget
from herdr_engineering.terminal_gateway_sessions import _session_key


def test_scoped_answer_requires_one_matching_session():
    live = dict(
        workspace_id="w",
        tab_id="t",
        pane_id="p",
        terminal_id="term",
        agent="pi",
        agent_session={"kind": "id", "value": "original"},
    )
    fields = dict(
        workspace="w", tab="t", pane="p", terminal="term", agent="pi", session=_session_key(live)
    )
    target = AnswerTarget.parse(fields, "p")
    assert target.matches([live])
    assert not target.matches([])
    assert not target.matches([live, live])
    for key in ("workspace_id", "tab_id", "pane_id", "agent", "terminal_id"):
        assert not target.matches([{**live, key: "different"}])
    assert not target.matches([{**live, "agent_session": {"kind": "id", "value": "replacement"}}])
    for bad in (
        None,
        123,
        {},
        dict(fields, session=""),
        dict(fields, session=None),
        dict(fields, extra=1),
        dict(fields, pane="another"),
        dict(fields, agent=[]),
    ):
        with pytest.raises(ValueError):
            AnswerTarget.parse(bad, "p")


def test_plain_shell_cannot_be_replaced_by_an_agent():
    fields = dict(workspace="w", tab="t", pane="p", terminal="term")
    target = AnswerTarget.parse(fields, "p")
    live = {key + "_id": value for key, value in fields.items()}
    assert target.matches([live])
    assert not target.matches([dict(live, agent="pi")])
