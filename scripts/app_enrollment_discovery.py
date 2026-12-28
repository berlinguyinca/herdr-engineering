"""Read terminal-gateway status on known fleet computers. Publish addresses only."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

# The remote command is constant. Never send credentials or accept arbitrary remote URLs.
# Only output successful status addresses. The rest of the report includes device information.
REPORT = r"""
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
tool="$HOME/.local/bin/herdr-eng"
if [ -x "$HOME/herdr-gateway-trial/venv/bin/herdr-eng" ]; then
    tool="$HOME/herdr-gateway-trial/venv/bin/herdr-eng"
fi
for file in "$HOME"/.config/herdr-engineering/terminal-gateway*.yaml; do
    [ -f "$file" ] || continue
    case "${file##*/}" in
        terminal-gateway.yaml) name=default; set -- ;;
        terminal-gateway-*.yaml) name=${file##*/terminal-gateway-}; name=${name%.yaml}
            case "$name" in ''|-*|*[!a-zA-Z0-9_-]*) continue ;; esac
            set -- --name "$name" ;;
        *) continue ;;
    esac
    report=$("$tool" terminal-gateway status "$@" 2>/dev/null) || continue
    printf '%s\n' "$report" | awk -v name="$name" '$1=="address:" && NF==2 {print name, $2}'
done
"""


def inventory_hosts(status: dict, fleet: set[str]) -> dict[str, str]:
    own = status["Self"]["DNSName"].lower().rstrip(".")
    _, _, suffix = own.partition(".")
    if not suffix.endswith(".ts.net"):
        return {}
    names = [own] + [
        peer["DNSName"].lower().rstrip(".")
        for peer in (status.get("Peer") or {}).values()
        if peer.get("Online") and peer.get("DNSName")
    ]
    return {
        host: f"{host}.{suffix}"
        for host in sorted(fleet)
        if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host) and f"{host}.{suffix}" in names
    }


def read_reports(dns: str, output: str) -> dict[str, str]:
    host = dns.split(".")[0]
    found = {}
    for line in output.splitlines():
        match = re.fullmatch(
            r"([a-zA-Z0-9][a-zA-Z0-9_-]{0,62}) " + re.escape(dns) + r"(?::([0-9]{1,5}))?", line
        )
        if match:
            name, raw = match.groups()
            port = int(raw or "29990")
            if 0 < port <= 65535:
                found[host if name == "default" else f"{host} / {name}"] = f"http://{dns}:{port}"
    return found


def collect(host: str, dns: str, local: str) -> dict[str, str]:
    command = ["sh", "-s"]
    if dns != local:
        command = [
            "ssh",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "-oConnectTimeout=5",
            "-oForwardAgent=no",
            "-oClearAllForwardings=yes",
            "-oUpdateHostKeys=no",
            "--",
            host,
            *command,
        ]
    try:
        run = subprocess.run(
            command,
            input=REPORT,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=25,
            check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return {}
    return read_reports(dns, run.stdout)


def publish(directory: Path, gateways: dict[str, str]) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        directory.is_symlink()
        or directory.stat().st_uid != os.getuid()
        or directory.stat().st_mode & 0o077
    ):
        raise ValueError("expected a private enrollment directory")
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as file:
        try:
            json.dump({"updated": time.time(), "gateways": gateways}, file)
            file.close()
            os.replace(file.name, directory / "gateways.json")
        finally:
            Path(file.name).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fleet",
        type=Path,
        default=Path.home() / ".config/herdr-engineering/fleet/fleet-config.yaml",
    )
    parser.add_argument(
        "--output", type=Path, default=Path.home() / ".local/state/herdr-engineering/app-enrollment"
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        hosts = set(yaml.safe_load(args.fleet.read_text())["hosts"])
        status = json.loads(subprocess.check_output(["tailscale", "status", "--json"], timeout=10))
        peers = inventory_hosts(status, hosts)
        local = status["Self"]["DNSName"].lower().rstrip(".")
    except (KeyError, TypeError, ValueError, yaml.YAMLError, OSError, subprocess.SubprocessError):
        raise SystemExit("Cannot read the fleet or Tailscale inventory") from None
    gateways = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(collect, host, dns, local) for host, dns in peers.items()]
        # Leave headroom for the ten-second inventory lookup and up to 25 s
        # for in-flight SSH commands to exit before systemd's 90 s deadline.
        done, pending = concurrent.futures.wait(jobs, timeout=45)
        for job in pending:
            job.cancel()
        for job in jobs:
            if job in done:
                gateways.update(job.result())
    if not args.dry_run:
        publish(args.output, gateways)
    print(f"{len(peers)} online fleet computers, {len(gateways)} running gateways")


if __name__ == "__main__":
    main()
