"""Host client for Emergency STOP: the one check every automatic launcher makes before it starts something.

Off by default. The host setting is ``~/.config/herdr-engineering/stop-gate.json``::

    {"stop_gate": "required", "key_file": "~/.config/herdr-engineering/stop-read.key"}

``off`` (or no file) makes no request. ``required`` reads ``GET /api/v1/watchers/stop`` right before each launch
and never caches "allowed": only 200 with ``stopped: false`` and a whole-number ``generation`` allows. Everything
else refuses, including a settings file that cannot be understood.

Stdlib only, and self-contained: ``deploy/control-plane/collab-spawn.py`` loads this file with the system Python.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import urllib.request
from pathlib import Path

SETTINGS_REL = Path(".config/herdr-engineering/stop-gate.json")
HOST_JSON_REL = Path(".config/herdr-engineering/host.json")
ROUTE = "/api/v1/watchers/stop"
TIMEOUT_S = 2.0
_REPLY_LIMIT = 64 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the key goes only to the configured URL."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class _Refuse(Exception):
    pass


def _json_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _settings(home: Path) -> dict | None:
    """The settings when the gate is required, None when it is off."""
    path = home / SETTINGS_REL
    try:
        # Only a missing entry means off. A dangling symlink or a file that
        # disappears between lookup and read is an unreadable configuration.
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        data = _json_object(path)
    except (OSError, ValueError):
        raise _Refuse(f"{path} cannot be read as a JSON object") from None
    mode = data.get("stop_gate")
    if mode == "off":
        return None
    if mode != "required":
        raise _Refuse(f'{path}: stop_gate must be "off" or "required"')
    return data


def _key(settings: dict, home: Path) -> str:
    name = settings.get("key_file")
    if not isinstance(name, str) or not name:
        raise _Refuse("no key_file is configured for the required STOP gate")
    path = home / name[2:] if name.startswith("~/") else Path(name)
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise _Refuse(f"key file {path} must be a regular file with mode 0600")
        key = path.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        raise _Refuse(f"key file {path} cannot be read") from None
    if not key:
        raise _Refuse(f"key file {path} is empty")
    return key


def _read_state(launcher: str, home: Path) -> int | None:
    """The generation STOP is released at; None when the gate is off; ``_Refuse`` otherwise."""
    settings = _settings(home)
    if settings is None:
        return None
    try:
        host = _json_object(home / HOST_JSON_REL)
    except (OSError, ValueError):
        host = {}
    base = settings.get("control_plane_url") or host.get("control_plane_url")
    if not isinstance(base, str) or not base.startswith(("http://", "https://")):
        raise _Refuse("no control plane URL (host.json control_plane_url)")
    key = _key(settings, home)
    host_id = host.get("host_id") or socket.gethostname().split(".")[0]
    try:
        request = urllib.request.Request(
            base.rstrip("/") + ROUTE,
            headers={"X-API-Key": key, "X-Herdr-Launcher": launcher, "X-Herdr-Host": str(host_id)},
        )
        with _OPENER.open(request, timeout=TIMEOUT_S) as response:
            if response.status != 200:
                raise _Refuse(f"{base} answered {response.status}")
            reply = json.loads(response.read(_REPLY_LIMIT))
        stopped, generation = reply["stopped"], reply["generation"]
    except _Refuse:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the state is unknown
        code = getattr(exc, "code", None)
        why = f"answered {code}" if isinstance(code, int) else f"failed ({type(exc).__name__})"
        raise _Refuse(f"the STOP state cannot be read: {base} {why}") from None
    if type(generation) is not int or generation < 0 or type(stopped) is not bool:
        raise _Refuse(f"the STOP state cannot be read: {base} sent an unexpected reply")
    if stopped:
        raise _Refuse(f"Emergency STOP is engaged (generation {generation})")
    return generation


class StopGate:
    """One unit of work (a batch, a cycle, a rollout). Ask ``refusal()`` right before every launch in it.

    The first allowed reply fixes the generation: after STOP is engaged and released again, this unit stays
    refused. Once refused it stays refused; new work takes a new gate."""

    def __init__(self, launcher: str, home: Path | str | None = None) -> None:
        self.launcher = launcher
        self._home = Path(home) if home is not None else None
        self._generation: int | None = None
        self._refusal: str | None = None

    def refusal(self) -> str | None:
        """None allows the next launch; else why nothing may be started."""
        if self._refusal is not None:
            return self._refusal
        try:
            generation = _read_state(self.launcher, self._home or Path.home())
            if generation is None and self._generation is not None:
                raise _Refuse("STOP gate was disabled during this work")
            if generation is not None and self._generation not in (None, generation):
                raise _Refuse(f"Emergency STOP was used since this work began (generation "
                              f"{self._generation}, now {generation})")
        except _Refuse as exc:
            self._refusal = f"STOP gate: {exc}; nothing was started"
            return self._refusal
        if generation is not None:
            self._generation = generation
        return None
