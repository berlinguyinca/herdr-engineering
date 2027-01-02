"""Durable, scoped receipts. A pending receipt never implicitly retries a write."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from .checkpoint_files import private_write


class Conflict(Exception):
    """The id is taken, or the previous attempt cannot safely be replayed."""


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass
class Outcome:
    state_dir: Path
    owner: str
    checkout: Path
    session: str
    pane: str
    request_id: str
    _lease: int | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            not self.owner
            or not isinstance(self.request_id, str)
            or str(UUID(self.request_id)) != self.request_id.lower()
        ):
            raise ValueError("An owner and a request UUID are required")

    @property
    def _path(self) -> Path:
        key = _digest(
            [self.owner, str(self.checkout), self.session, self.pane, self.request_id.lower()]
        )
        return self.state_dir / key / "receipt.json"

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self._path.read_bytes())
        except FileNotFoundError:
            return {"state": "unknown"}

    def read(self) -> dict[str, Any]:
        record = self._load()
        if record["state"] == "pending":
            # The directory survives atomic replacement of receipt.json. A kernel lock is
            # released even on SIGKILL. After acquiring it, re-read to close the race with finish.
            fd = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    record = self._load()
                    if record["state"] == "pending":
                        record = {"state": "unknown"}
            finally:
                os.close(fd)
        record.pop("fingerprint", None)
        record.pop("status", None)
        return {**record, "request_id": self.request_id, "session_key": self.session}

    def begin(self, action: str, body: dict) -> tuple[int, dict] | None:
        fingerprint = _digest([action, body])
        try:
            self._path.parent.mkdir(parents=True, mode=0o700)
        except FileExistsError:
            known = self._load()
            if known.get("fingerprint") == fingerprint:
                if known["state"] == "completed":
                    return (201 if action == "restore" else 200), known["result"]
                if known["state"] == "refused":
                    return known["status"], {"error": known["error"]}
            raise Conflict("Request already in use. Check its outcome before continuing.") from None
        fd = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            private_write(
                self._path,
                json.dumps(
                    {"state": "pending", "action": action, "fingerprint": fingerprint}
                ).encode(),
            )
            os.fsync(fd)
            state = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(state)
            finally:
                os.close(state)
        except BaseException:
            os.close(fd)
            raise
        self._lease = fd
        return None

    def close(self) -> None:
        if self._lease is not None:
            fd, self._lease = self._lease, None
            os.close(fd)

    def finish(self, status: int, result: dict) -> None:
        if self._lease is None:
            raise Conflict("No claim on this receipt")
        try:
            self._finish(status, result)
            os.fsync(self._lease)
        finally:
            self.close()

    def _finish(self, status: int, result: dict) -> None:
        record = self._load()
        if record["state"] != "pending":
            raise Conflict("No pending receipt")
        if 200 <= status < 300:
            record.update(state="completed", result=result)
        elif 400 <= status < 500:
            record.update(
                state="refused", error=result.get("error", "Request refused"), status=status
            )
        else:
            return  # A lost answer or failed service may have already changed the checkout.
        private_write(self._path, json.dumps(record).encode())
