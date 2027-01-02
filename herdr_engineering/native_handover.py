"""User-reviewed, process-local handovers. Only explicit dispatch can send a prompt."""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from .answer_target import AnswerTarget


class DestinationChanged(Exception):
    """The exact review cannot be used anymore."""


def digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


def _endpoint(value: object) -> AnswerTarget:
    if not isinstance(value, dict) or not isinstance(value.get("pane"), str):
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}", value["pane"]):
        raise ValueError
    target = AnswerTarget.parse(value, value["pane"])
    if not target.fields.get("session"):
        raise ValueError
    return target


@dataclass
class Job:
    owner: str
    request_id: str
    source: AnswerTarget
    destination: AnswerTarget
    created: float
    context_digest: bytes = field(repr=False)
    id: str = field(default_factory=lambda: str(uuid4()))
    status: str = "ready"
    prompt: str | None = field(default=None, repr=False)
    submitted_digest: bytes | None = field(default=None, repr=False)

    @property
    def tag(self) -> str:
        return "[HerdR " + self.id.upper() + "]"

    def response(self) -> dict:
        value: dict[str, str | None] = {
            "id": self.id,
            "request_id": self.request_id,
            "status": self.status,
        }
        if self.status == "ready":
            value["prompt"] = self.prompt
        return value

    def check(self, panes: list[dict], *, idle: bool = False) -> None:
        if not self.source.matches(panes) or not self.destination.matches(panes):
            raise DestinationChanged
        if idle:
            current = next(p for p in panes if p.get("pane_id") == self.destination.fields["pane"])
            if current.get("agent_status") not in ("idle", "done"):
                raise DestinationChanged

    def cancel(self) -> None:
        if self.status == "ready":
            self.finish("cancelled")
        elif self.status in ("submitted", "unknown", "answered"):
            self.finish("tracking_stopped")
        elif self.status not in ("cancelled", "tracking_stopped"):
            raise DestinationChanged

    def begin(self, reviewed: str, panes: list[dict]) -> None:
        if self.status != "ready" or self.prompt is None or reviewed != self.prompt:
            raise DestinationChanged
        self.check(panes, idle=True)
        self.submitted_digest = digest(reviewed)
        self.finish("sending")

    def finish(self, status: str) -> None:
        self.status = status
        self.prompt = None

    def result(self, messages: list[dict]) -> str | None:
        if self.status not in ("submitted", "unknown", "answered"):
            return None
        starts = [
            i
            for i, m in enumerate(messages)
            if m.get("role") == "user"
            and isinstance(m.get("text"), str)
            and digest(m["text"]) == self.submitted_digest
        ]
        if len(starts) != 1:
            return None
        prefix = self.tag + "\n"
        answers = []
        for msg in messages[starts[0] + 1 :]:
            if msg.get("role") == "user":
                break
            value = msg.get("text")
            if (
                msg.get("role") == "assistant"
                and isinstance(value, str)
                and value.startswith(prefix)
            ):
                answers.append(value[len(prefix) :].strip())
        if len(answers) == 1 and 0 < len(answers[0].encode()) <= 100000:
            return answers[0]
        return None


class Jobs:
    """Bounded memory. A restart invalidates handles instead of replaying any action."""

    def __init__(self) -> None:
        self.entries: dict[str, Job] = {}

    def _expire(self, now: float) -> None:
        for job in list(self.entries.values()):
            if now - job.created >= 86400:
                self.entries.pop(job.id, None)
            elif job.status == "ready" and now - job.created >= 300:
                job.finish("expired")

    def find(self, owner: str, identifier: str, *, now: float | None = None) -> Job | None:
        self._expire(time.monotonic() if now is None else now)
        job = self.entries.get(identifier)
        return job if job and job.owner == owner else None

    def prepare(
        self, owner: str, body: dict, panes: list[dict], *, now: float | None = None
    ) -> Job:
        if not isinstance(body, dict) or set(body) != {
            "source",
            "destination",
            "context",
            "request_id",
        }:
            raise ValueError
        text = body["context"]
        if (
            not isinstance(text, str)
            or not text.strip()
            or text.lstrip().startswith("/")
            or len(text.encode()) > 48000
            or any(unicodedata.category(c) == "Cc" and c not in "\n\t" for c in text)
        ):
            raise ValueError
        if not isinstance(body["request_id"], str):
            raise ValueError
        request_id = str(UUID(body["request_id"]))
        source, dest = _endpoint(body["source"]), _endpoint(body["destination"])
        if (
            source.fields["terminal"] == dest.fields["terminal"]
            or source.fields["session"] == dest.fields["session"]
        ):
            raise ValueError
        now = time.monotonic() if now is None else now
        self._expire(now)
        for old in self.entries.values():
            if old.owner == owner and old.request_id == request_id:
                if (
                    old.source != source
                    or old.destination != dest
                    or old.context_digest != digest(text)
                ):
                    raise ValueError
                return old
        if len(self.entries) >= 512 or sum(j.owner == owner for j in self.entries.values()) >= 128:
            raise ValueError
        job = Job(owner, request_id, source, dest, now, digest(text))
        job.check(panes, idle=True)
        job.prompt = (
            job.tag
            + "\n"
            + text
            + "\n\nBegin your final reply with this exact line, then give the result on the following lines:\n"
            + job.tag
        )
        self.entries[job.id] = job
        return job
