"""The publication route of the terminal gateway: who may ask, for which session, and what is recorded. Herdr is a
stand-in program that prints a snapshot; git, the remote and the publication are those of test_session_publication."""

from __future__ import annotations

import json
import sys
from uuid import uuid4

import pytest

pytest.importorskip("aiohttp")

from herdr_engineering.fabric_access import Identity  # noqa: E402
from herdr_engineering.terminal_gateway import Gateway, GatewayConfigError, parse_config  # noqa: E402
from herdr_engineering.terminal_gateway_sessions import _session_key  # noqa: E402
from tests.test_session_publication import World, git  # noqa: E402
from tests.test_terminal_gateway import IPAD, PHONE, audit, config, drive  # noqa: E402

PANE = {
    "pane_id": "w1:p1",
    "terminal_id": "term_1",
    "workspace_id": "w1",
    "tab_id": "w1:t1",
    "agent": "claude",
    "agent_status": "idle",
    "agent_session": {"kind": "id", "value": "conversation-1"},
}
KEY = _session_key(PANE)


class Desk(World):
    def __init__(self, tmp) -> None:
        super().__init__(tmp)
        self.panes = tmp / "panes.json"
        self.show([])
        herdr = tmp / "herdr"
        herdr.write_text(
            f"#!{sys.executable}\nimport json\nprint(json.dumps({{'result': {{'snapshot': "
            f"{{'panes': json.load(open({str(self.panes)!r}))}}}}}}))\n"
        )
        herdr.chmod(0o755)
        self.herdr = str(herdr)

    def show(self, others: list[dict], **mine) -> None:
        self.panes.write_text(json.dumps([{**PANE, "cwd": str(self.repo), **mine}, *others]))

    def gateway(self, who: Identity = IPAD, **kw) -> Gateway:
        cfg = config(
            self.tmp,
            herdr_bin=self.herdr,
            review_roots=(self.repo,),
            **{"publish_roots": (self.repo,), **kw},
        )
        gateway = Gateway(
            cfg, whois=lambda ip: who, env={**self.env, "HOME": str(self.tmp / "home")}
        )
        gateway.publication.gh = self.publisher.gh
        return gateway


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return Desk(tmp_path)


REVIEW, PUBLISH = "/v1/panes/w1:p1/review", "/v1/panes/w1:p1/review/publish"


def payload(review: dict, **changes) -> dict:
    return {
        "mode": "draft",
        "branch": review["branch"],
        "revision": review["revision"],
        "commit_message": "Grow beans",
        "title": "Beans",
        "description": "Why",
        **changes,
    }


def test_review_then_publish_as_the_app_does_it(desk):
    desk.edit()

    async def scenario(client):
        features = (await (await client.get("/v1/overview")).json())["features"]
        assert "session_review_v1" in features and "draft_pr_v1" in features
        review = await (await client.get(REVIEW)).json()
        assert (
            review["session_key"] == KEY
            and review["publication"]["available"]
            and "+two" in review["changes"]
        )
        body = payload(review, request_id=identifier)
        answer = await client.post(PUBLISH, json=body, headers={"X-Herdr-Session": KEY})
        assert answer.status == 201 and (await answer.json())["number"] == 40
        again = await client.post(PUBLISH, json=body, headers={"X-Herdr-Session": KEY})
        assert again.status == 200 and len(desk.prs()) == 1

    async def check(client):
        response = await client.get(
            f"{REVIEW}/outcomes/{identifier}", headers={"X-Herdr-Session": KEY}
        )
        data = await response.json()
        assert data["state"] == "completed" and data["action"] == "publish"
        assert data["result"]["number"] == 40 and data["result"]["request_id"] == identifier
        assert len(desk.prs()) == 1

    identifier = str(uuid4())
    drive(desk.gateway(), scenario)
    drive(desk.gateway(), check)
    before, after = audit(desk.tmp)[:2]
    assert (before["action"], before["node"], before["pane"], before["branch"]) == (
        "session.publish",
        IPAD.node,
        "w1:p1",
        "feat/green-beans",
    )
    assert after["status"] == 201 and "Grow beans" not in json.dumps([before, after])


def test_only_a_device_that_may_type_publishes_and_only_for_the_current_session(desk):
    desk.edit()

    async def watcher(client):
        assert "draft_pr_v1" not in (await (await client.get("/v1/overview")).json())["features"]
        assert (await client.post(PUBLISH, json={}, headers={"X-Herdr-Session": KEY})).status == 403

    drive(desk.gateway(PHONE), watcher)

    async def scenario(client):
        review = await (await client.get(REVIEW)).json()
        body = payload(review)
        assert (await client.post(PUBLISH, json=body)).status == 409
        assert (
            await client.post(PUBLISH, json=body, headers={"X-Herdr-Session": "b" * 64})
        ).status == 409
        headers = {"X-Herdr-Session": KEY}
        assert (await client.post(PUBLISH, data=json.dumps(body), headers=headers)).status == 415
        assert (
            await client.post(
                PUBLISH, data=b"{", headers={**headers, "Content-Type": "application/json"}
            )
        ).status == 400
        assert (
            await client.post(
                PUBLISH, json=payload(review, project_id="x", session_id="y"), headers=headers
            )
        ).status == 409
        desk.show([], agent_session={"kind": "id", "value": "another"})
        assert (await client.post(PUBLISH, json=body, headers=headers)).status == 409
        desk.show([{**PANE, "pane_id": "w1:p2", "agent_status": "working", "cwd": str(desk.repo)}])
        answer = await client.post(PUBLISH, json=body, headers=headers)
        assert answer.status == 409 and "agent" in (await answer.json())["error"]

    drive(desk.gateway(), scenario)
    assert desk.remote() == "" and git(desk.repo, "status", "--porcelain") == "M a.txt"


def test_a_web_page_and_a_gateway_without_an_audit_log_publish_nothing(desk):
    desk.edit()
    (desk.tmp / "audit.jsonl").mkdir()

    async def scenario(client):
        review = await (await client.get(REVIEW)).json()
        headers = {"X-Herdr-Session": KEY}
        listed = await client.post(
            PUBLISH, json=payload(review), headers={**headers, "Origin": "https://dash.example"}
        )
        assert listed.status == 403
        assert (await client.post(PUBLISH, json=payload(review), headers=headers)).status == 503

    drive(desk.gateway(origins=frozenset({"https://dash.example"})), scenario)
    assert desk.remote() == ""


def test_nothing_is_published_while_another_change_is_being_made(desk):
    desk.edit()
    gateway = desk.gateway()

    async def scenario(client):
        review = await (await client.get(REVIEW)).json()
        async with gateway._changes:  # a restore holds it
            answer = await client.post(
                PUBLISH, json=payload(review), headers={"X-Herdr-Session": KEY}
            )
        assert answer.status == 409 and "change" in (await answer.json())["error"]

    drive(gateway, scenario)
    assert desk.remote() == "" and git(desk.repo, "status", "--porcelain") == "M a.txt"


def test_without_publish_roots_the_review_stays_read_only_and_nothing_is_offered(desk):
    desk.edit()

    async def scenario(client):
        assert "draft_pr_v1" not in (await (await client.get("/v1/overview")).json())["features"]
        review = await (await client.get(REVIEW)).json()
        assert review["commit_message"] == "Update 1 tracked file" and "publication" not in review
        assert (
            await client.post(PUBLISH, json=payload(review), headers={"X-Herdr-Session": KEY})
        ).status == 404

    drive(desk.gateway(publish_roots=()), scenario)
    assert desk.remote() == ""


def test_publish_roots_must_be_approved_checkouts(tmp_path):
    base = {"bind": "100.64.0.8", "users": ["reader"], "review_roots": [str(tmp_path)]}
    assert parse_config(
        {**base, "publish_roots": [str(tmp_path)]}, state_dir=tmp_path
    ).publish_roots == (tmp_path,)
    for bad in (
        {**base, "publish_roots": [str(tmp_path / "other")]},
        {**base, "publish_roots": "x"},
        {"bind": "100.64.0.8", "users": ["reader"], "publish_roots": [str(tmp_path)]},
    ):
        with pytest.raises(GatewayConfigError):
            parse_config(bad, state_dir=tmp_path)


def test_failed_push_releases_receipt_but_repeated_uuid_cannot_push(desk):
    desk.edit()
    desk.hook("pre-push", "echo attempt >> .git/push-attempts\nexit 1\n")
    identifier = str(uuid4())
    headers = {"X-Herdr-Session": KEY}
    body = {}

    async def publish(client):
        review = await (await client.get(REVIEW)).json()
        body.update(payload(review, request_id=identifier))
        response = await client.post(PUBLISH, json=body, headers=headers)
        assert response.status == 502
        reason = (await response.json())["error"]
        assert "new request ID" in reason and "Send the request again" not in reason

    async def recover(client):
        response = await client.get(f"{REVIEW}/outcomes/{identifier}", headers=headers)
        assert (await response.json())["state"] == "unknown"
        assert (await client.post(PUBLISH, json=body, headers=headers)).status == 409

    drive(desk.gateway(), publish)
    head = git(desk.repo, "rev-parse", "HEAD")
    drive(desk.gateway(), recover)
    assert git(desk.repo, "rev-parse", "HEAD") == head and not desk.remote()
    assert (desk.repo / ".git/push-attempts").read_text().splitlines() == ["attempt"]


def test_completed_project_publication_replays_after_revision_changes(desk):
    desk.edit()
    records = desk.tmp / "review.json"
    headers = {"X-Herdr-Session": KEY}
    scope = {"project_id": "garden", "session_id": "basket", "milestone_id": "spring"}
    body = {}

    async def publish(client):
        review = await (await client.get(REVIEW)).json()
        entry = {
            **scope,
            "checkout": str(desk.repo),
            "session_key": KEY,
            "branch": review["branch"],
            "revision": review["revision"],
        }
        records.write_text(json.dumps({"owner": IPAD.user, "sessions": [entry]}))
        records.chmod(0o600)
        scoped = await (await client.get(REVIEW)).json()
        assert all(scoped[k] == v for k, v in scope.items())
        body.update(payload(scoped, request_id=str(uuid4()), **scope))
        assert (await client.post(PUBLISH, json=body, headers=headers)).status == 201
        current = await (await client.get(REVIEW)).json()
        assert current["revision"] != review["revision"] and "project_id" not in current

    async def replay(client):
        calls = desk.log.read_bytes()
        repeated = await client.post(PUBLISH, json=body, headers=headers)
        assert repeated.status == 200
        assert (await repeated.json())["request_id"] == body["request_id"]
        assert desk.log.read_bytes() == calls
        for invalid in ({"project_id": "other"}, {"request_id": str(uuid4())}):
            response = await client.post(PUBLISH, json={**body, **invalid}, headers=headers)
            assert response.status == 409
        desk.show([], agent_session={"kind": "id", "value": "another"})
        assert (await client.post(PUBLISH, json=body, headers=headers)).status == 409

    drive(desk.gateway(review_records=records), publish)

    async def revoked(client):
        assert (await client.post(PUBLISH, json=body, headers=headers)).status == 403

    async def unapproved(client):
        assert (await client.post(PUBLISH, json=body, headers=headers)).status == 404

    commit = desk.remote()
    drive(desk.gateway(PHONE, review_records=records), revoked)
    drive(desk.gateway(review_records=records, publish_roots=(desk.tmp,)), unapproved)
    drive(desk.gateway(review_records=records), replay)
    assert len(desk.writes()) == 1 and len(desk.prs()) == 1
    assert desk.remote() == commit == git(desk.repo, "rev-parse", "HEAD")
