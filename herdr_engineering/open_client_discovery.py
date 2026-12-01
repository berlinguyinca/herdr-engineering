"""Discover the operator desktop from live, authenticated HerdR bridge connections.

A server's inherited SSH environment may belong to a long-disconnected client.
Only current bridge processes with a corroborating Tailscale SSH parent contribute
remote candidates. These are host-level attachment evidence, not pane ownership.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

MAX_CLIENTS = 8
IDLE_ACTIVE_SECONDS = 300      # a user idle for less than this is plausibly at the keyboard
IDLE_MARGIN_SECONDS = 60       # ... and must be this much more recent than the next-most-recent desktop
# The herdr binary under its own name or the names a wrapper script `exec`s (herdr.native, herdr.native-untracked, ...).
HERDR_BINARY = re.compile(r'herdr(?:\.native(?:-[A-Za-z0-9_-]+)?)?')
# Remote-side snippet: user idle seconds from IOHIDSystem's HIDIdleTime (nanoseconds); None when unavailable.
IDLE_SNIPPET = r'''
import re, subprocess
def hid_idle_seconds(text):
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', text or "")
    return int(match.group(1)) / 1e9 if match else None
def read_idle_seconds():
    try:
        done = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=3)
        return hid_idle_seconds(done.stdout)
    except Exception:
        return None
'''
DESKTOP_PROBE = IDLE_SNIPPET + r'''
import json, os, platform
from pathlib import Path
system = platform.system()
usable = False
idle = None
if system == "Darwin":
    usable = Path("/dev/console").stat().st_uid == os.getuid()
    idle = read_idle_seconds()
elif system == "Linux":
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    usable = bool((os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
                  and runtime and Path(runtime).is_dir()
                  and Path(runtime).stat().st_uid == os.getuid())
print(json.dumps({"usable": usable, "os": system, "idle_seconds": idle}))
'''


def _arguments(path: Path) -> list[str]:
    return [part.decode(errors='replace') for part in path.read_bytes().split(b'\0') if part]


def _address(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _start_time(process: Path) -> int | None:
    """Process start (clock ticks since boot) from /proc/<pid>/stat field 22, or None."""
    try:
        fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def ssh_known_host(name: str) -> bool:
    """True when the user's known_hosts holds a key for `name` (hashed entries included).

    HERDR_OPEN_KNOWN_HOSTS names another known_hosts file (tests); ssh itself reads its usual files.
    """
    alternate = os.environ.get('HERDR_OPEN_KNOWN_HOSTS')
    try:
        done = subprocess.run(['ssh-keygen', '-F', name, *(['-f', alternate] if alternate else [])], capture_output=True, text=True,
                              timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


def host_key_aliases(target: str, extra: list[str] | None = None) -> list[str]:
    """Names a peer's host key may be filed under, most specific first, without duplicates."""
    host = target.split('@')[-1]
    names = [host, host.split('.')[0], *(extra or [])]
    return list(dict.fromkeys(name for name in names if name))


def host_key_alias(target: str, extra: list[str] | None = None,
                   known: Callable[[str], bool] = ssh_known_host) -> str | None:
    """First alias with a known host key; `-oHostKeyAlias=` makes ssh verify against it."""
    return next((name for name in host_key_aliases(target, extra)
                 if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]*', name) and known(name)), None)


def ssh_options(alias: str | None) -> list[str]:
    return [f'-oHostKeyAlias={alias}'] if alias else []


def live_bridges(proc_root: Path = Path('/proc')) -> list[dict]:
    """Read own-UID bridges whose SSH peer is confirmed by a live tailscaled parent."""
    if not proc_root.is_dir() or not hasattr(os, 'getuid'):
        return []
    result = []
    for process in proc_root.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            args = _arguments(process / 'cmdline')
            if not args or not HERDR_BINARY.fullmatch(Path(args[0]).name) or 'remote-client-bridge' not in args:
                continue
            status = (process / 'status').read_text()
            parent_pid = next(line.split(':', 1)[1].strip() for line in status.splitlines()
                              if line.startswith('PPid:'))
            parent = _arguments(proc_root / parent_pid / 'cmdline')
            if not parent or Path(parent[0]).name != 'tailscaled' or 'ssh' not in parent:
                continue
            parent_ip = next((part.split('=', 1)[1] for part in parent
                              if part.startswith('--remote-ip=')), '')
            parent_ip = _address(parent_ip)
            if not parent_ip:
                continue
            try:
                environment = _arguments(process / 'environ')
                connection = next((entry.split('=', 1)[1] for entry in environment
                                   if entry.startswith('SSH_CONNECTION=')), '')
            except OSError:
                connection = ''
            if connection:
                fields = connection.split()
                if len(fields) != 4 or _address(fields[0]) != parent_ip:
                    continue
            entry = {'ip': parent_ip, 'pid': int(process.name)}
            started = _start_time(process)
            if started is not None:
                entry['start'] = started
            result.append(entry)
        except (OSError, StopIteration, ValueError):
            # Process exit during traversal is expected.
            continue
    return result


def tailnet_status() -> dict:
    completed = subprocess.run(['tailscale', 'status', '--json'], capture_output=True,
                               text=True, timeout=5, check=True)
    return json.loads(completed.stdout)


def bridge_candidates(bridges: list[dict], status: dict,
                      known: Callable[[str], bool] = ssh_known_host) -> list[dict]:
    """Resolve exact bridge peer IPs, requiring the same tailnet user as this host."""
    own = status.get('Self') or {}
    user = own.get('UserID')
    if not isinstance(user, int) or isinstance(user, bool) or user <= 0:
        return []
    own_ips = set(own.get('TailscaleIPs') or [])
    result = []
    peers = (status.get('Peer') or {}).values()
    for bridge in bridges:
        ip = bridge.get('ip')
        if ip in own_ips:
            continue
        matches = [peer for peer in peers if ip in (peer.get('TailscaleIPs') or [])]
        if len(matches) != 1:
            continue
        peer = matches[0]
        if peer.get('Online') is not True or peer.get('UserID') != user:
            continue
        target = str(peer.get('DNSName') or '').rstrip('.')
        if not target or len(target) > 253 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', target):
            continue
        extra = [str(peer.get('HostName') or ''), ip]
        entry = {'target': target, 'ip': ip, 'bridge_pid': bridge.get('pid'),
                 'host_key_alias': host_key_alias(target, extra, known)}
        if bridge.get('start') is not None:
            entry['bridge_start'] = bridge['start']
        result.append(entry)
    return result


def probe_desktop(target: str, alias: str | None = None) -> dict:
    """Check desktop ownership/capability over existing SSH; never launch an app."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', target):
        return {'usable': False, 'reason': 'invalid-target'}
    try:
        completed = subprocess.run(
            ['ssh', '-oBatchMode=yes', '-oConnectTimeout=3', *ssh_options(alias), target,
             'python3 -c ' + shlex.quote(DESKTOP_PROBE)],
            capture_output=True, text=True, timeout=6, check=True)
        result = json.loads(completed.stdout)
        if not isinstance(result, dict):
            raise ValueError('invalid probe result')
        return result
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'usable': False, 'reason': 'desktop-probe-unavailable'}


def _merge_bridges(candidates: list[dict]) -> dict[str, dict]:
    """One entry per target; its newest bridge decides recency."""
    unique: dict[str, dict] = {}
    for candidate in candidates:
        previous = unique.get(candidate['target'], {})
        merged = {**previous, **candidate}
        starts = [c['bridge_start'] for c in (previous, candidate) if c.get('bridge_start') is not None]
        if starts:
            merged['bridge_start'] = max(starts)
        unique[candidate['target']] = merged
    return unique


def _by_idle_time(usable: list[dict]) -> dict | None:
    idles = [(item['desktop'].get('idle_seconds'), item) for item in usable]
    if any(not isinstance(idle, (int, float)) or isinstance(idle, bool) for idle, _ in idles):
        return None
    idles.sort(key=lambda pair: pair[0])
    if idles[0][0] < IDLE_ACTIVE_SECONDS and idles[1][0] - idles[0][0] >= IDLE_MARGIN_SECONDS:
        return idles[0][1]
    return None


def _by_newest_bridge(usable: list[dict]) -> dict | None:
    starts = [item.get('bridge_start') for item in usable]
    if any(not isinstance(start, int) for start in starts):
        return None
    newest = max(starts)
    return usable[starts.index(newest)] if starts.count(newest) == 1 else None


def select_desktop(candidates: list[dict], probe: Callable[[str], dict]) -> dict:
    unique = _merge_bridges(candidates)
    if len(unique) > MAX_CLIENTS:
        return {'target': None, 'reason': 'too-many-attached-clients'}
    usable = []
    for target, evidence in unique.items():
        capability = probe(target)
        if capability.get('usable') is True:
            usable.append({**evidence, 'desktop': capability})
    if not usable:
        checked = [item for item in unique.values() if 'host_key_alias' in item]
        unknown = bool(checked) and all(item['host_key_alias'] is None for item in checked)
        return {'target': None, 'reason': 'host-key-unknown' if unknown else 'no-usable-desktop'}
    if len(usable) == 1:
        return {**usable[0], 'source': 'live-herdr-bridge', 'selected_by': 'only-usable'}
    for rule, pick in (('idle-time', _by_idle_time), ('newest-bridge', _by_newest_bridge)):
        chosen = pick(usable)
        if chosen:
            return {**chosen, 'source': 'live-herdr-bridge', 'selected_by': rule}
    return {'target': None, 'reason': 'ambiguous-desktops'}


def discover_target() -> dict:
    """Discover afresh; unresolved results are diagnostic data, never user questions."""
    bridges = live_bridges()
    if not bridges:
        return {'target': None, 'reason': 'no-live-client-evidence'}
    try:
        status = tailnet_status()
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'target': None, 'reason': 'fabric-discovery-unavailable'}
    candidates = bridge_candidates(bridges, status)
    aliases = {item['target']: item.get('host_key_alias') for item in candidates}
    return select_desktop(candidates, lambda target: probe_desktop(target, aliases.get(target)))
