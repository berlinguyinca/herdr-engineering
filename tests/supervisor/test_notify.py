"""Escalation notifications: real FileSink, a real in-memory Notifier, a real process for the herdr sink."""

import json
import os
import stat

from herdr_engineering.attention import NotificationPolicy
from herdr_engineering.supervisor.models import Finding, PromptKind, Verdict
from herdr_engineering.supervisor.notify import (
    Delivery,
    EscalationNotifier,
    FileSink,
    HerdrSink,
    Notification,
    PhoneSink,
)
from tests.supervisor.memory_fleet import make_pane

NOW = 1_800_000_000.0
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


class MemoryNotifier:
    """A real Notifier that keeps what it was given."""

    def __init__(self) -> None:
        self.got: list[Notification] = []

    def notify(self, n: Notification) -> bool:
        self.got.append(n)
        return True


def finding(pane="w1:p1", excerpt="Run git push --force? (y/n)", action="git push --force origin x"):
    return Finding(make_pane(pane), PromptKind.PERMISSION, excerpt, (), Verdict.ESCALATE, "escalate-force-push",
                   "force push", action)


def notifier(tmp_path, quiet=None, minimum="notice", enabled=True, pushed=None):
    sink = MemoryNotifier() if pushed is None else pushed
    policy = NotificationPolicy(minimum_severity=minimum, quiet_hours=quiet, enabled=enabled)
    return EscalationNotifier(tmp_path, FileSink(tmp_path / "notifications.jsonl"), [sink], policy,
                              clock=lambda: NOW), sink


def test_escalation_goes_to_file_and_push_sinks(tmp_path):
    n, sink = notifier(tmp_path)
    assert n.escalation(finding()) is Delivery.DELIVERED
    [row] = [json.loads(x) for x in (tmp_path / "notifications.jsonl").read_text().splitlines()]
    assert row["key"].startswith("supervisor:local/w1:p1:") and row["severity"] == "warning"
    assert "needs a human" in row["title"] and row["ts"] == NOW
    assert [g.key for g in sink.got] == [row["key"]]


def test_same_prompt_is_deduped_across_processes(tmp_path):
    first, sink = notifier(tmp_path)
    assert first.escalation(finding()) is Delivery.DELIVERED
    again, sink2 = notifier(tmp_path)  # a new process: only the files carry state
    assert again.escalation(finding()) is Delivery.DEDUPED
    assert sink2.got == [] and len((tmp_path / "notifications.jsonl").read_text().splitlines()) == 1


def test_different_prompt_or_pane_is_not_deduped(tmp_path):
    n, sink = notifier(tmp_path)
    n.escalation(finding())
    assert n.escalation(finding(excerpt="Delete the database? (y/n)")) is Delivery.DELIVERED
    assert n.escalation(finding(pane="w1:p2")) is Delivery.DELIVERED
    assert len(sink.got) == 3


def test_dedupe_expires(tmp_path):
    n, sink = notifier(tmp_path)
    n.escalation(finding())
    later = EscalationNotifier(tmp_path, FileSink(tmp_path / "notifications.jsonl"), [sink],
                               NotificationPolicy(), clock=lambda: NOW + 25 * 3600)
    assert later.escalation(finding()) is Delivery.DELIVERED


def test_quiet_hours_keep_the_file_row_but_push_nothing(tmp_path):
    n, sink = notifier(tmp_path, quiet={"start": 0, "end": 23})  # all day, as the attention center defines it
    assert n.escalation(finding()) is Delivery.SUPPRESSED
    assert sink.got == [] and len((tmp_path / "notifications.jsonl").read_text().splitlines()) == 1


def test_disabled_and_severity_floor_suppress_push(tmp_path):
    n, sink = notifier(tmp_path, enabled=False)
    assert n.escalation(finding()) is Delivery.SUPPRESSED
    n2, sink2 = notifier(tmp_path / "b", minimum="error")  # a permission escalation is a warning
    assert n2.escalation(finding()) is Delivery.SUPPRESSED and sink2.got == []


def test_text_is_redacted_and_never_carries_the_screen(tmp_path):
    n, sink = notifier(tmp_path)
    n.escalation(finding(excerpt="SCREEN SECRET " + TOKEN, action="curl -H 'Authorization: Bearer " + TOKEN + "'"))
    text = (tmp_path / "notifications.jsonl").read_text()
    assert TOKEN not in text and "SCREEN SECRET" not in text and "[redacted]" in text


def test_phone_sink_is_off_and_sends_nothing(tmp_path):
    phone = PhoneSink()
    assert phone.configured() is False
    assert phone.notify(Notification("k", "t", "b", "error", NOW)) is False
    n, _ = notifier(tmp_path, pushed=phone)
    assert n.escalation(finding()) is Delivery.DELIVERED  # the file row is still written


def test_herdr_sink_runs_notification_show(tmp_path):
    log = tmp_path / "argv.txt"
    exe = tmp_path / "herdr"
    exe.write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a" >> {log}; done\n')
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    assert HerdrSink(str(exe)).notify(Notification("k", "pane needs you", "why", "warning", NOW)) is True
    assert log.read_text().splitlines()[:4] == ["notification", "show", "pane needs you", "--body"]
    assert "why" in log.read_text()


def test_herdr_sink_reports_failure_for_a_missing_binary(tmp_path):
    assert HerdrSink(str(tmp_path / "nope")).notify(Notification("k", "t", "b", "warning", NOW)) is False
    assert os.path.exists(tmp_path) is True
