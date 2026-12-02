# ruff: noqa: F811  (pytest fixtures are imported by name)
"""The operator is told when someone waits for access: once per person, then a daily reminder, never with an email."""
import asyncio
from datetime import UTC, datetime

from herdr_engineering.control_plane.access_watch import LINK, TEXT, notify_waiting
from herdr_engineering.control_plane.assistant import (
    AssistantService,
    AssistantStore,
    PostgresStoreBackend,
    assistant_config,
)
from tests.control_plane.test_access_api import registry_pg, s  # noqa: F401 - imported fixtures

DAY = 86400.0
T0 = datetime(2026, 12, 2, 10, 0, tzinfo=UTC).timestamp()


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


class Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, key, text, link):
        self.calls.append((key, text, link))


def run(pending, rec, now):
    return asyncio.run(notify_waiting(pending, rec, now=now))


def test_notifies_once_per_new_pending():
    rec = Recorder()
    pending = [{"user_id": "bob", "email": "bob@example.org", "since": iso(T0 - 60)}]
    assert run(pending, rec, T0) == 1
    assert rec.calls == [("access-waiting:bob", TEXT, LINK)]
    assert TEXT == "Someone is waiting for access" and LINK == "#/access"


def test_daily_reminder_while_pending():
    rec = Recorder()
    pending = [{"user_id": "bob", "email": None, "since": iso(T0 - 2 * DAY)}]
    run(pending, rec, T0)
    assert [c[0] for c in rec.calls] == ["access-waiting:bob", "access-waiting:bob:2026-12-02"]
    rec.calls.clear()
    run(pending, rec, T0 + DAY)
    assert [c[0] for c in rec.calls] == ["access-waiting:bob", "access-waiting:bob:2026-12-03"]


def test_no_email_in_text():
    rec = Recorder()
    run([{"user_id": "bob@example.org", "email": "bob@example.org", "since": iso(T0 - 3 * DAY)}], rec, T0)
    for _key, text, link in rec.calls:
        assert "@" not in text and "bob" not in text and "bob" not in link


def test_wired_into_web_with_real_collab_and_survives_restart(s, registry_pg):
    server = s.env.server
    cfg = assistant_config({"personal_assistant": {"enabled": True,
                                                   "persistence": {"dsn": registry_pg["dsn"]}}})

    def service():
        return AssistantService(config=cfg, store=AssistantStore(persist_backend=PostgresStoreBackend(registry_pg["dsn"])))

    server.assistant = service()
    tenant, user = server.assistant.tenant_for("key:x"), None
    server.access_watch_tick()
    (owner,) = {n.user_id for n in server.assistant.store.notifications.values()}
    user = owner
    rows = server.assistant.list_notifications(tenant_id=tenant, user_id=user)
    assert [(n.key, n.text, n.link) for n in rows] == [("access-waiting:bob", TEXT, LINK)]
    server.assistant = service()                       # a restart: state is re-read from Postgres
    server.assistant.store.load_persisted()
    server.access_watch_tick()
    assert len(server.assistant.list_notifications(tenant_id=tenant, user_id=user)) == 1


def test_unreachable_collab_skips_the_tick(s):
    server = s.env.server
    server.collab_operator_url = "http://127.0.0.1:9"
    assert server.access_watch_tick() == 0
