"""A handover is confirmed once and associated with exactly one turn."""

from uuid import uuid4

import pytest

from herdr_engineering.native_handover import DestinationChanged, Jobs
from herdr_engineering.terminal_gateway_sessions import _session_key


def sample(name):
    pane = dict(
        workspace_id="w",
        tab_id="tab",
        pane_id=name,
        terminal_id="t" + name,
        agent="pi",
        agent_session={"kind": "id", "value": name},
        agent_status="idle",
    )
    target = dict(
        workspace="w",
        tab="tab",
        pane=name,
        terminal="t" + name,
        agent="pi",
        session=_session_key(pane),
    )
    return pane, target


def scenario():
    a, source = sample("a")
    b, destination = sample("b")
    body = dict(
        source=source, destination=destination, context="Check the garden", request_id=str(uuid4())
    )
    return [a, b], body


def test_prepare_review_cancel_and_expire():
    panes, body = scenario()
    jobs = Jobs()
    job = jobs.prepare("owner", body, panes, now=0)
    assert job.status == "ready"
    assert jobs.prepare("owner", body, panes, now=1) is job
    assert jobs.find("other", job.id, now=2) is None
    assert jobs.find("owner", job.id, now=2) is job
    with pytest.raises(ValueError):
        jobs.prepare("owner", dict(body, context="different"), panes, now=2)
    job.cancel()
    assert job.status == "cancelled"
    with pytest.raises(DestinationChanged):
        job.begin(job.prompt, panes)
    assert jobs.find("owner", job.id, now=86400) is None


def test_claim_checks_both_ends_every_time():
    panes, body = scenario()
    for field in ["workspace_id", "pane_id", "tab_id", "terminal_id", "agent", "agent_session"]:
        for i in [0, 1]:
            job = Jobs().prepare("owner", body, panes, now=0)
            changed = panes.copy()
            changed[i] = {**changed[i], field: "replaced"}
            with pytest.raises(DestinationChanged):
                job.begin(job.prompt, changed)
    job = Jobs().prepare("owner", body, panes, now=0)
    with pytest.raises(DestinationChanged):
        job.begin("unreviewed text", panes)
    for text in ["/permissions", "  /model", "a\x00b", "", "x" * 50000]:
        with pytest.raises(ValueError):
            Jobs().prepare("owner", dict(body, context=text), panes, now=0)
    with pytest.raises(DestinationChanged):
        Jobs().prepare("owner", body, [panes[0], dict(panes[1], agent_status="blocked")], now=0)


def test_accepted_is_not_complete_and_duplicate_dispatch_is_impossible():
    panes, body = scenario()
    job = Jobs().prepare("owner", body, panes, now=0)
    prompt = job.prompt
    assert body["context"] in prompt
    job.begin(prompt, panes)
    with pytest.raises(DestinationChanged):
        job.begin(prompt, panes)
    job.finish("submitted")
    user = {"role": "user", "text": prompt}
    response = {"role": "assistant", "text": job.tag + "\nReviewed"}
    assert job.result([response]) is None
    assert job.result([user, user, response]) is None
    assert job.result([user, {"role": "user", "text": "next"}, response]) is None
    assert job.result([user, response, response]) is None
    assert job.result([user, response]) == "Reviewed"
    assert job.prompt is None


def test_capability_defaults_off_and_rejects_ssh(tmp_path):
    from herdr_engineering.terminal_gateway import Gateway, GatewayConfigError, parse_config

    config = {"bind": "100.64.0.8", "users": ["operator"]}
    assert not parse_config(config, state_dir=tmp_path).native_handover
    enabled = dict(config, native_handover=True)
    gate = Gateway(parse_config(enabled, state_dir=tmp_path))
    assert gate.can_delegate("control")
    assert not gate.can_delegate("observe")
    for bad in (dict(enabled, ssh_host="example"), dict(enabled, native_handover="yes")):
        with pytest.raises(GatewayConfigError):
            parse_config(bad, state_dir=tmp_path)


def test_preview_expiry_and_restart_do_not_authorize_dispatch():
    panes, body = scenario()
    jobs = Jobs()
    job = jobs.prepare("owner", body, panes, now=0)
    text = job.prompt
    assert jobs.find("owner", job.id, now=300).status == "expired"
    assert "prompt" not in job.response()
    with pytest.raises(DestinationChanged):
        job.begin(text, panes)
    assert Jobs().find("owner", job.id) is None


def test_confirmation_cannot_alias_another_session_or_owner():
    panes, body = scenario()
    jobs = Jobs()
    original = jobs.prepare("owner", body, panes, now=0)
    other = jobs.prepare("other", body, panes, now=0)
    assert original.id != other.id
    assert original.prompt != other.prompt
    with pytest.raises(ValueError):
        jobs.prepare("owner", dict(body, source=body["destination"]), panes, now=0)
    with pytest.raises(ValueError):
        jobs.prepare("owner", dict(body, source=dict(body["source"], session="")), panes, now=0)
    original.begin(original.prompt, panes)
    with pytest.raises(DestinationChanged):
        original.cancel()
    original.finish("unknown")
    assert "prompt" not in original.response()
    assert jobs.prepare("owner", body, panes, now=5).status == "unknown"
