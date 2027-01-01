# ruff: noqa: F811  (pytest fixtures are imported by name)
"""The operator is told when someone waits for access: once per person, then a daily reminder, never with an email."""
import asyncio
import hashlib
import logging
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
KEY = "access-waiting:" + hashlib.sha256(b"bob").hexdigest()[:16]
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
    assert rec.calls == [(KEY, TEXT, LINK)]
    assert TEXT == "Someone is waiting for access" and LINK == "#/access"


def test_daily_reminder_while_pending():
    rec = Recorder()
    pending = [{"user_id": "bob", "email": None, "since": iso(T0 - 2 * DAY)}]
    run(pending, rec, T0)
    assert [c[0] for c in rec.calls] == [KEY, f"{KEY}:2026-12-02"]
    rec.calls.clear()
    run(pending, rec, T0 + DAY)
    assert [c[0] for c in rec.calls] == [KEY, f"{KEY}:2026-12-03"]


def test_no_email_in_text():
    rec = Recorder()
    run([{"user_id": "bob@example.org", "email": "bob@example.org", "since": iso(T0 - 3 * DAY)}], rec, T0)
    for key, text, link in rec.calls:
        assert key.startswith("access-waiting:")
        assert "@" not in text + key and "bob" not in text + key + link


def test_wired_into_web_with_real_collab_and_survives_restart(s, registry_pg):
    server = s.env.server
    cfg = assistant_config({"personal_assistant": {"enabled": True, "persistence": {"dsn": registry_pg["dsn"]}}})

    def service():
        return AssistantService(config=cfg, store=AssistantStore(persist_backend=PostgresStoreBackend(registry_pg["dsn"])))

    def read():
        status, body = s.get("/api/v1/assistant-notifications")      # as the operator API key, end to end
        assert status == 200
        return [(n["key"], n["text"], n["link"], n["state"]) for n in body["notifications"]]

    server.assistant = service()
    assert server.access_watch_tick(now=s.clock.t) == 1
    assert read() == [(KEY, TEXT, LINK, "ready")]
    server.assistant = service()                       # a restart: state is re-read from Postgres
    server.assistant.store.load_persisted()
    server.access_watch_tick(now=s.clock.t)
    assert len(read()) == 1


def test_quiet_hours_do_not_hold_it(s, registry_pg):
    server = s.env.server
    cfg = assistant_config({"personal_assistant": {"enabled": True}})
    night = datetime(2026, 12, 2, 23, 30, tzinfo=UTC)
    server.assistant = AssistantService(config=cfg, now=lambda: night)
    server.access_watch_tick(now=s.clock.t)
    states = [n.state for n in server.assistant.store.notifications.values()]
    assert states == ["ready"]


def test_a_day_later_the_tick_adds_one_reminder(s):
    """The tick runs on the time it is given, so the daily reminder follows the collab clock, not the wall clock."""
    server = s.env.server
    server.assistant = AssistantService(config=assistant_config({"personal_assistant": {"enabled": True}}))
    assert server.access_watch_tick(now=s.clock.t) == 1
    later = s.clock.t + DAY + 60
    assert server.access_watch_tick(now=later) == 2
    day = datetime.fromtimestamp(later, UTC).date().isoformat()
    assert sorted(n.key for n in server.assistant.store.notifications.values()) == [KEY, f"{KEY}:{day}"]


def test_startup_says_when_the_assistant_is_off(s, caplog):
    """The fixture's web server has collab but a disabled assistant; its startup (setup phase) must have said so."""
    assert any(r.levelno == logging.WARNING and "access-waiting notifications are off" in r.getMessage()
               for r in caplog.get_records("setup"))


def test_unreachable_collab_skips_the_tick(s):
    server = s.env.server
    server.collab_operator_url = "http://127.0.0.1:9"
    assert server.access_watch_tick() == 0


def test_a_configured_listener_off_loopback_is_read(s):
    """The deployed dashboard reaches the collab listener over http at the host's private address, which the CLI's
    loopback rule refused: the Access page answered 502 and nobody was told that someone waits."""
    server = s.env.server
    server.assistant = AssistantService(config=assistant_config({"personal_assistant": {"enabled": True}}))
    server.collab_operator_url = server.collab_operator_url.replace("127.0.0.1", "0.0.0.0")     # not a loopback literal
    status, body = s.get("/api/v1/access")
    assert status == 200 and [r["user_id"] for r in body["waiting"]] == ["bob"]
    assert server.access_watch_tick(now=s.clock.t) == 1


def test_a_malformed_configured_listener_is_a_clean_502(s):
    s.env.server.collab_operator_url = "collab-public"        # no scheme
    assert s.get("/api/v1/access")[0] == 502
    assert s.env.server.access_watch_tick(now=s.clock.t) == 0
