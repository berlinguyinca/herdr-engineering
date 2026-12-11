"""Read-only Woodpecker log reads for a failing CI step, driven by the `targetUrl` of a gh status context.

A status context from Woodpecker links to `<origin>/repos/<repo id>/pipeline/<number>/<workflow pid>`. The repo id is
numeric, so no repo-name lookup is needed (the old path listed every repo first). The last segment is the workflow's
`pid` (its position in the pipeline), not its database id. The step log is `GET /api/repos/<id>/logs/<number>/<step id>`.

Hard rules: the token comes from a file (`~/.config/woodpecker/token`) and is sent only to an allowed origin over https
(plain http only for loopback, so tests can run a real local server); it is never printed, stored or returned, and every
returned line is redacted twice. A connection failure marks the reader `down`, so the remaining reads of a run fail
fast and are reported as `ci_unreachable`, distinct from a read that worked but could not explain the failure."""

from __future__ import annotations

import base64
import binascii
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .state import redact

TOKEN_FILE = Path("~/.config/woodpecker/token")
DEFAULT_ORIGIN = "https://ci.metabolomics.us"
LOG_TAIL_LINES = 25
CALL_TIMEOUT_S = 6.0
MAX_BODY_BYTES = 16 * 1024 * 1024
_URL = re.compile(r"/repos/(\d+)/pipeline/(\d+)(?:/(\d+))?/?$")
_FAILED = frozenset({"failure", "error", "killed"})
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class LogEvidence:
    """The tail of a failing step's log, already redacted, and whether the stored log was cut short. `unreachable` means
    Woodpecker could not be reached at all (nothing was read), which is not the same as a log that explained nothing."""

    step: str
    tail: tuple[str, ...]
    truncated: bool = False
    unreachable: bool = False
    log_url: str | None = None


@dataclass(frozen=True)
class PipelineUrl:
    origin: str
    repo_id: int
    number: int
    workflow_pid: int | None


def parse_target_url(url: str | None) -> PipelineUrl | None:
    parts = urllib.parse.urlsplit(url or "")
    found = _URL.search(parts.path)
    if not found or not parts.scheme or not parts.netloc:
        return None
    return PipelineUrl(f"{parts.scheme}://{parts.netloc}", int(found.group(1)), int(found.group(2)),
                       int(found.group(3)) if found.group(3) else None)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # a redirect could carry the token elsewhere
        return None


class _Unreachable(Exception):
    pass


class WoodpeckerLogReader:
    def __init__(self, token_file: Path = TOKEN_FILE, *, allowed_origins: frozenset[str] | None = None,
                 allow_loopback_http: bool = False, timeout_s: float = CALL_TIMEOUT_S) -> None:
        self._token_file = token_file.expanduser()
        self._origins = allowed_origins if allowed_origins is not None else frozenset({_configured_origin()})
        self._allow_loopback_http = allow_loopback_http
        self._timeout_s = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.down = False

    def _origin_ok(self, origin: str) -> bool:
        parts = urllib.parse.urlsplit(origin)
        if origin not in self._origins:
            return False
        return parts.scheme == "https" or (parts.scheme == "http" and self._allow_loopback_http
                                           and parts.hostname in _LOOPBACK)

    def _token(self) -> str | None:
        try:
            return self._token_file.read_text().strip() or None
        except OSError:
            return None

    def _get(self, origin: str, path: str, token: str) -> Any:
        req = urllib.request.Request(origin + path, headers={"Authorization": f"Bearer {token}",
                                                             "Accept": "application/json"})
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:
                body = resp.read(MAX_BODY_BYTES + 1)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code >= 500:
                raise _Unreachable from None
            return None  # 401, 403, 404: reachable, but this read is not available
        except (urllib.error.URLError, OSError):  # timeouts and refused connections are OSError subclasses
            raise _Unreachable from None
        if len(body) > MAX_BODY_BYTES:
            return None
        try:
            return json.loads(body)
        except ValueError:
            return None

    def tail(self, url: str | None) -> LogEvidence | None:
        """The failing step's log tail for a Woodpecker target URL; None when nothing can be read (not a pipeline URL,
        a foreign origin, no token, a workflow or step that is not there, a denied read); `unreachable` evidence when
        the server cannot be reached."""
        ref = parse_target_url(url)
        if ref is None or not self._origin_ok(ref.origin) or (token := self._token()) is None:
            return None
        log_url = f"{ref.origin}/repos/{ref.repo_id}/pipeline/{ref.number}" + (
            f"/{ref.workflow_pid}" if ref.workflow_pid is not None else "")
        if self.down:
            return LogEvidence("", (), unreachable=True, log_url=log_url)
        try:
            return self._read(ref, token, log_url)
        except _Unreachable:
            self.down = True
            return LogEvidence("", (), unreachable=True, log_url=log_url)

    def _read(self, ref: PipelineUrl, token: str, log_url: str) -> LogEvidence | None:
        detail = self._get(ref.origin, f"/api/repos/{ref.repo_id}/pipelines/{ref.number}", token)
        workflows = [w for w in (detail or {}).get("workflows") or [] if isinstance(w, dict)]
        workflow = next((w for w in workflows if w.get("pid") == ref.workflow_pid), None)
        if workflow is None:
            return None
        children = [c for c in workflow.get("children") or [] if isinstance(c, dict) and c.get("id")]
        step = next((c for c in children if c.get("state") in _FAILED), children[-1] if children else None)
        if step is None:
            return None
        rows = self._get(ref.origin, f"/api/repos/{ref.repo_id}/logs/{ref.number}/{int(step['id'])}", token)
        if not isinstance(rows, list):
            return None
        text = "\n".join(_decode(row) for row in rows)
        text = text.replace(token, "[redacted]")
        lines = [redact(line)[:240] for line in text.splitlines() if line.strip()]
        return LogEvidence(str(step.get("name") or workflow.get("name") or ""), tuple(lines[-LOG_TAIL_LINES:]),
                           "[log truncated" in text or not lines, False, log_url)


def _decode(row: Any) -> str:
    try:
        data = row.get("data") if isinstance(row, dict) else None
        return base64.b64decode(data or "", validate=True).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def _configured_origin() -> str:
    try:
        from ..host_config import host_value
        configured = str(host_value("ci.url") or "").rstrip("/")
    except Exception:  # noqa: BLE001 - no host config: the documented default
        configured = ""
    return configured or DEFAULT_ORIGIN
