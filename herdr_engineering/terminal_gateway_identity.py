"""Where the gateway learns who is calling, and which devices a tailnet has: tailscaled's socket, or, on a Mac that has none,
the command line of the Tailscale app. Needs no aiohttp, so that ``setup`` can say what is missing."""

from __future__ import annotations

import ipaddress
import json
import os
import stat
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .fabric_access import DEFAULT_SOCKETS, Identity, TailscaleWhois

# Linux, then open-source tailscaled on macOS. The Tailscale app for macOS has no such socket.
TAILSCALED_SOCKETS = (*DEFAULT_SOCKETS, "/var/run/tailscaled.socket")
APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"  # never looked up on a PATH
APP_SECONDS = 5.0
PLATFORM = sys.platform


class TailscaleApp:
    """The same questions as ``TailscaleWhois``, asked of the app's own command line. Whatever is not exactly the expected
    answer raises, and the gateway denies a caller it could not look up."""

    def lookup(self, ip: str) -> Identity | None:
        done = self._run("whois", "--json", str(ipaddress.ip_address(ip)))
        if done.returncode != 0 and done.stderr.strip() == "peer not found":
            return None
        data = self._answer(done)
        node, profile = data.get("Node"), data.get("UserProfile")
        if not isinstance(node, dict) or not isinstance(profile, dict):
            raise OSError("the Tailscale app answered whois in a form this version does not know")
        name, login, tags = node.get("Name"), profile.get("LoginName"), node.get("Tags") or []
        if not (
            isinstance(name, str)
            and name
            and isinstance(login, str)
            and login
            and isinstance(tags, list)
            and all(isinstance(t, str) for t in tags)
        ):
            raise OSError("the Tailscale app answered whois in a form this version does not know")
        return Identity(
            user=None if login == "tagged-devices" or tags else login.lower(),
            tags=tuple(sorted(tags)),
            node=name.rstrip(".") or None,
        )

    def status(self) -> dict[str, Any]:
        return self._answer(self._run("status", "--json"))

    def self_ips(self) -> tuple[str, ...]:
        return tuple((self.status().get("Self") or {}).get("TailscaleIPs") or ())

    def _answer(self, done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        if done.returncode != 0:
            raise OSError(f"the Tailscale app's command line failed with status {done.returncode}")
        data = json.loads(done.stdout)
        if not isinstance(data, dict):
            raise OSError("the Tailscale app answered in a form this version does not know")
        return data

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        _check_program(Path(APP_CLI))
        # Without TAILSCALE_BE_CLI the program may open its window when a service starts it. It finds the app with lsof.
        env = {
            "TAILSCALE_BE_CLI": "1",
            "HOME": os.path.expanduser("~"),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        }
        try:
            return subprocess.run(
                [APP_CLI, *args],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=APP_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise OSError("the Tailscale app did not answer in time") from None


def _check_program(path: Path) -> None:
    """The program and its app bundle are root's or ours, not writable by others, and no links."""
    for part in (path, *path.parents[:3]):
        info = os.lstat(part)
        if (
            stat.S_ISLNK(info.st_mode)
            or info.st_uid not in (0, os.getuid())
            or info.st_mode & 0o022
        ):
            raise OSError(f"{part} could be changed by others, so it is not asked who is calling")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise OSError(f"{path} is not a program")


def tailscale_source(socket_path: str | None) -> TailscaleWhois | TailscaleApp:
    """A configured socket, else tailscaled's usual sockets; the app only on a Mac where none of those exists."""
    if socket_path:
        return TailscaleWhois((socket_path,))
    if (
        PLATFORM == "darwin"
        and not any(map(os.path.exists, TAILSCALED_SOCKETS))
        and os.path.exists(APP_CLI)
    ):
        return TailscaleApp()
    return TailscaleWhois(TAILSCALED_SOCKETS)


@dataclass(frozen=True)
class Device:
    name: str  # full tailnet name
    login: str | None  # None: tagged, or nobody is known
    os: str
    online: bool


def devices(status: Mapping[str, Any]) -> list[Device]:
    """The other devices of a ``status`` answer."""
    users = status.get("User") or {}
    out = []
    for peer in (status.get("Peer") or {}).values():
        if not (name := str(peer.get("DNSName") or "").rstrip(".").lower()):
            continue
        login = (
            None
            if peer.get("Tags")
            else (users.get(str(peer.get("UserID"))) or {}).get("LoginName")
        )
        out.append(
            Device(
                name,
                login.lower() if login else None,
                str(peer.get("OS") or ""),
                bool(peer.get("Online")),
            )
        )
    return sorted(out, key=lambda d: d.name)
