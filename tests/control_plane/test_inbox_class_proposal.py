"""The decision and its draft policy commit together, with no authority implied."""

import json
from dataclasses import replace

import pytest

from herdr_engineering.control_plane import decision_routes as routes
from herdr_engineering.control_plane import policy_classes as pc
from tests.control_plane.test_decision_routes import database as private_database
from tests.control_plane.test_decision_routes import decisions as private_decisions
from tests.control_plane.test_decision_routes import draft

database = private_database
decisions = private_decisions


def action():
    return pc.ActionRequest(
        actor="launcher",
        action_type="restart_session",
        target=pc.Target("service", "worker"),
        estimated_cost=2.5,
        currency="USD",
        project="agar",
        milestone="enrollment",
    )


def test_approve_as_class_is_a_narrow_proposal_not_an_active_grant(decisions):
    server, call, conn, run = decisions
    request = action()
    key = routes.submit_action(server, draft(proposed_class=None), request, source_ref="one")
    assert key == routes.submit_action(
        server, draft(proposed_class=None), request, source_ref="one"
    )
    item = call()[1]["items"][0]
    assert "internal-only" not in json.dumps(item)
    terms = item["class_proposal"]
    assert terms["scope"] == {"services": ["worker"]}
    assert terms["action_types"] == ["restart_session"]
    assert terms["spend_ceiling"] == 2.5
    assert terms["project"] == "agar" and terms["milestone"] == "enrollment"
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 0
    choice = {"resolution": "approve_as_class"}
    path = f"/{key}/resolve"
    assert call(path, {**choice, "via": "tap", "scope": {"services": ["other"]}})[0] == 400
    status, shown = call(f"/{key}/show", choice)
    assert status == 200 and shown["class_proposal"] == terms
    status, result = call(path, {**choice, "via": "voice", "confirmation": shown["confirmation"]})
    assert status == 200 and result["proposal"]["state"] == "proposed"
    assert not result["proposal"]["active"]
    stored = run(conn.fetchrow("SELECT * FROM console_policy_change"))
    assert stored["operation"] == "propose" and json.loads(stored["body"]) == terms
    assert call(path, {**choice, "via": "tap"})[0] == 409
    other = routes.submit_action(server, draft(proposed_class=None), request, source_ref="two")
    assert call(f"/{other}/resolve", {**choice, "via": "tap"})[0] == 409
    assert call("/count")[1]["count"] == 1
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 1
    assert call(f"/{other}/resolve", {"resolution": "deny", "via": "tap"})[0] == 200


def test_proposal_requires_matching_project_price_and_safe_scope(decisions):
    server, call, _, _ = decisions
    for bad in (
        replace(action(), project="other"),
        replace(action(), estimated_cost=None),
        replace(action(), milestone="other"),
        replace(action(), target=pc.Target("project", "different-project")),
    ):
        with pytest.raises(ValueError):
            routes.submit_action(server, draft(proposed_class=None), bad, source_ref="invalid")
    assert call("/count")[1]["count"] == 0


def test_private_action_binding_is_stable_and_credentials_never_reach_inbox(decisions):
    server, call, _, _ = decisions
    item = draft(proposed_class=None)
    routes.submit_action(server, item, action(), source_ref="a")
    with pytest.raises(routes.InboxError):
        routes.submit_action(server, item, replace(action(), actor="another"), source_ref="a")
    with pytest.raises(ValueError):
        routes.submit_action(
            server, item, replace(action(), actor=next(iter(server._keys))), source_ref="b"
        )
    assert call("/count")[1]["count"] == 1
    assert "launcher" not in json.dumps(call()[1])
