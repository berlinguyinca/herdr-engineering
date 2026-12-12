"""``herdr-eng doctor ssh [host...]``: probe fleet ssh reachability and say how to fix each failure.

Each host is probed with ``ssh -o BatchMode=yes -o ConnectTimeout=8 <host> true``. The real ssh
stderr is classified into a small set of causes, each with the fix an agent should apply or report
instead of searching ``~/.ssh``, vaults or key paths. This module never opens a private key, never
passes ``-i`` and never prints key material: stderr is reduced to one line with fingerprints removed.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass

OK = "ok"
HOST_KEY_UNKNOWN = "host_key_unknown"
HOST_KEY_CHANGED = "host_key_changed"
AUTH_FAILED = "auth_failed"
UNRESOLVABLE = "unresolvable"
TIMEOUT = "timeout"
REFUSED = "refused"
UNREACHABLE = "unreachable"
ERROR = "error"
INVALID_HOST = "invalid_host"

FIXES = {
    OK: "none",
    HOST_KEY_UNKNOWN: ("do not add the key yourself: whatever answers would be trusted blindly. Report the "
                       "fingerprint (`ssh-keyscan {host} | ssh-keygen -lf -`) and the host to the owner, then stop"),
    HOST_KEY_CHANGED: ("the host key differs from known_hosts: never run `ssh-keygen -R` or replace the key, "
                       "that destroys the evidence. Report the host and the new fingerprint "
                       "(`ssh-keyscan {host} | ssh-keygen -lf -`) to the owner as a possible attack or rebuild, then stop"),
    AUTH_FAILED: ("this machine's public key is not authorised for the host: report the host and exact "
                  "command to the owner; do not search ~/.ssh, vaults or key paths and do not guess key files"),
    UNRESOLVABLE: ("the name does not resolve: add a `Host {host}` alias with `HostName <address>` to "
                   "~/.ssh/config, or use the fully qualified name"),
    TIMEOUT: "no answer within the timeout: check the host is up and on the same network or tailnet, then retry once",
    REFUSED: "the host answered but nothing listens on the ssh port: check sshd is running and the Port in ~/.ssh/config",
    UNREACHABLE: "no route to the host: check network, VPN or tailnet membership",
    INVALID_HOST: "not a plain hostname (it starts with '-' or has unsafe characters): ssh was not run; correct the host name or inventory entry",
    ERROR: "unclassified ssh failure: report the one-line detail and the exact command",
}

_HOSTNAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@%-]{0,252}")  # never starts with '-'; no whitespace or shell/option syntax
_FINGERPRINT = re.compile(r"\b(?:SHA256|MD5):\S+")
_PATTERNS = (  # order matters: a changed key also prints "Host key verification failed."
    (HOST_KEY_CHANGED, re.compile(r"REMOTE HOST IDENTIFICATION HAS CHANGED|Offending \w+ key in", re.I)),
    (HOST_KEY_UNKNOWN, re.compile(r"Host key verification failed", re.I)),
    (AUTH_FAILED, re.compile(r"Permission denied \(", re.I)),
    (UNRESOLVABLE, re.compile(r"Could not resolve hostname|Name or service not known|nodename nor servname", re.I)),
    (TIMEOUT, re.compile(r"timed out", re.I)),
    (REFUSED, re.compile(r"Connection refused", re.I)),
    (UNREACHABLE, re.compile(r"No route to host|Network is unreachable", re.I)),
)


def classify(returncode: int | None, stderr: str, timed_out: bool = False) -> str:
    """Cause of one ssh probe from its exit status and real stderr."""
    if timed_out:
        return TIMEOUT
    if returncode == 0:
        return OK
    for status, pattern in _PATTERNS:
        if pattern.search(stderr or ""):
            return status
    return ERROR


def detail_line(stderr: str) -> str:
    """The most informative stderr line, with host-key fingerprints removed."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    informative = [ln for ln in lines if not set(ln) <= {"@", " "}]
    pick = next((ln for ln in informative if any(p.search(ln) for _, p in _PATTERNS)), informative[0] if informative else "")
    return _FINGERPRINT.sub("<fingerprint>", pick)[:200]


@dataclass
class HostResult:
    host: str
    status: str
    detail: str
    fix: str
    command: str


def probe(host: str | object, *, ssh_config: str | None = None, extra_options: tuple[str, ...] = (),
          connect_timeout: int = 8, ssh: str = "ssh") -> HostResult:
    if not isinstance(host, str) or host.startswith("-") or not _HOSTNAME.fullmatch(host):
        # a YAML key such as 1234 or true arrives as int/bool: never a host name, never passed to ssh
        host = host if isinstance(host, str) else str(host)
        return HostResult(host, INVALID_HOST, "host name rejected before running ssh", FIXES[INVALID_HOST],
                          "(not run)")
    argv = [ssh, "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}"]
    if ssh_config:
        argv += ["-F", ssh_config]
    for opt in extra_options:
        argv += ["-o", opt]
    argv += ["--", host, "true"]
    shown = " ".join(a for a in argv if a != "-F" and a != ssh_config) if ssh_config else " ".join(argv)
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=connect_timeout + 10,
                              stdin=subprocess.DEVNULL, check=False)
        status, stderr = classify(done.returncode, done.stderr), done.stderr
    except subprocess.TimeoutExpired:
        status, stderr = TIMEOUT, "probe exceeded its time limit"
    except OSError as exc:
        status, stderr = ERROR, f"cannot run {ssh}: {exc}"
    return HostResult(host, status, "" if status == OK else detail_line(stderr),
                      FIXES[status].format(host=host), shown)


def fleet_hosts() -> list[str]:
    """Hosts of the private fleet inventory (ansible/inventory/hosts.yml of the checkout)."""
    from .fleet import repo_root
    from .fleet_inventory import list_hosts
    inventory = repo_root() / "ansible" / "inventory" / "hosts.yml"
    if not inventory.is_file():
        raise FileNotFoundError(f"no fleet inventory at {inventory}; pass hosts explicitly: herdr-eng doctor ssh <host>...")
    return list_hosts(inventory)


def render_table(results: list[HostResult]) -> str:
    width = max([len("HOST")] + [len(r.host) for r in results])
    sw = max([len("STATUS")] + [len(r.status) for r in results])
    out = [f"{'HOST':<{width}}  {'STATUS':<{sw}}  DETAIL"]
    for r in results:
        out.append(f"{r.host:<{width}}  {r.status:<{sw}}  {r.detail}")
    fixes = [r for r in results if r.status != OK]
    if fixes:
        out.append("")
        out.append("Fixes:")
        out += [f"  {r.host} ({r.status}): {r.fix}" for r in fixes]
    return "\n".join(out)


def doctor_ssh_main(args) -> int:
    hosts = list(args.hosts)
    if not hosts:
        try:
            hosts = fleet_hosts()
        except Exception as exc:  # FleetError or missing inventory: guide, do not trace
            print(f"herdr-eng doctor ssh: {exc}")
            return 2
    results = [probe(h, ssh_config=args.ssh_config, extra_options=tuple(args.ssh_option or ()),
                     connect_timeout=args.connect_timeout) for h in hosts]
    if args.ssh_json:
        print(json.dumps({"ok": all(r.status == OK for r in results), "hosts": [asdict(r) for r in results]}, indent=1))
    else:
        print(render_table(results))
    return 0 if all(r.status == OK for r in results) else 1
