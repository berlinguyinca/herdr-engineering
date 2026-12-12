"""`herdr-eng doctor ssh`: real ssh against real failure modes, plus pure classification of real stderr.

A throwaway sshd on 127.0.0.1 (generated host and client keys under tmp_path, never the user's)
produces the host-key and publickey failures; an `.invalid` name and closed or silent ports
produce the network ones. The stderr strings in CAPTURED are the literal OpenSSH messages; the live tests confirm the same classes.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from herdr_engineering import doctor_ssh as ds

SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if Path("/usr/sbin/sshd").exists() else None)
needs_sshd = pytest.mark.skipif(SSHD is None or shutil.which("ssh-keygen") is None, reason="no sshd/ssh-keygen")

CAPTURED = {
    ds.HOST_KEY_UNKNOWN: "Host key verification failed.\n",
    ds.HOST_KEY_CHANGED: (
        "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
        "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
        "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
        "The fingerprint for the ED25519 key sent by the remote host is\nSHA256:abcdefg.\n"
        "Offending ED25519 key in /home/u/.ssh/known_hosts:3\nHost key verification failed.\n"),
    ds.AUTH_FAILED: "user@127.0.0.1: Permission denied (publickey,password,keyboard-interactive).\n",
    ds.UNRESOLVABLE: "ssh: Could not resolve hostname doctor-ssh-nonexistent.invalid: nodename nor servname provided, or not known\n",
    ds.TIMEOUT: "Connection timed out during banner exchange\n",
    ds.REFUSED: "ssh: connect to host 127.0.0.1 port 9 : Connection refused\n",
    ds.UNREACHABLE: "ssh: connect to host 10.0.0.9 port 22: No route to host\n",
}


def test_classify_real_stderr_strings():
    for status, stderr in CAPTURED.items():
        assert ds.classify(255, stderr) == status, status
    assert ds.classify(0, "") == ds.OK
    assert ds.classify(255, "something new") == ds.ERROR
    assert ds.classify(None, "", timed_out=True) == ds.TIMEOUT


def test_detail_never_carries_fingerprints():
    line = ds.detail_line("The fingerprint for the ED25519 key sent by the remote host is\nSHA256:abc+/=.\n"
                          "Host key verification failed.\n")
    assert "SHA256" not in line and "Host key verification failed" in line
    assert "SHA256:" not in ds.detail_line("key SHA256:Zm9vYmFy MD5:aa:bb here")


def test_unresolvable_host_real_ssh():
    r = ds.probe("doctor-ssh-nonexistent.invalid")
    assert r.status == ds.UNRESOLVABLE
    assert "Host doctor-ssh-nonexistent.invalid" in r.fix and "~/.ssh/config" in r.fix
    assert r.command == "ssh -o BatchMode=yes -o ConnectTimeout=8 -- doctor-ssh-nonexistent.invalid true"


def test_cli_table_and_json_for_unresolvable():
    host = "doctor-ssh-nonexistent.invalid"
    run = lambda *a: subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "doctor", "ssh", *a],  # noqa: E731
                                    capture_output=True, text=True, check=False)
    table = run(host)
    assert table.returncode == 1 and "unresolvable" in table.stdout and "Fixes:" in table.stdout
    data = json.loads(run("--json", host).stdout)
    assert data["ok"] is False and data["hosts"][0]["status"] == "unresolvable"
    assert set(data["hosts"][0]) == {"host", "status", "detail", "fix", "command"}


def test_refused_and_timeout_real_ports(tmp_path):
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    cfg = tmp_path / "config"
    cfg.write_text(f"Host closed\n  HostName 127.0.0.1\n  Port {closed}\n")
    assert ds.probe("closed", ssh_config=str(cfg), connect_timeout=3).status == ds.REFUSED
    with socket.socket() as silent:  # accepts the TCP connection, never sends an ssh banner
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        cfg.write_text(f"Host silent\n  HostName 127.0.0.1\n  Port {silent.getsockname()[1]}\n")
        assert ds.probe("silent", ssh_config=str(cfg), connect_timeout=2).status == ds.TIMEOUT


@pytest.fixture
def sshd(tmp_path):
    def keygen(name):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / name)], check=True)
        return (tmp_path / f"{name}.pub").read_text().split()[:2]

    host_type, host_key = keygen("hostkey")
    keygen("client")
    other_type, other_key = keygen("otherhost")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp_path}/hostkey\nPidFile {tmp_path}/pid\n"
        f"AuthorizedKeysFile {tmp_path}/authorized_keys\nPasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\n")
    proc = subprocess.Popen([SSHD, "-D", "-e", "-f", str(tmp_path / "sshd_config")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("local sshd did not start")

    def config(*, known: str, authorized: bool):
        kh = tmp_path / "known_hosts"
        kh.write_text({"none": "", "good": f"[127.0.0.1]:{port} {host_type} {host_key}\n",
                       "other": f"[127.0.0.1]:{port} {other_type} {other_key}\n"}[known])
        (tmp_path / "authorized_keys").write_text(
            (tmp_path / "client.pub").read_text() if authorized else "")
        cfg = tmp_path / "ssh_config"
        cfg.write_text(f"Host local\n  HostName 127.0.0.1\n  Port {port}\n  UserKnownHostsFile {kh}\n"
                       f"  GlobalKnownHostsFile /dev/null\n  IdentityFile {tmp_path}/client\n"
                       "  IdentitiesOnly yes\n  IdentityAgent none\n  PreferredAuthentications publickey\n")
        return str(cfg)

    yield config
    proc.terminate()
    proc.wait(timeout=10)


@needs_sshd
def test_real_sshd_every_host_key_and_auth_outcome(sshd):
    cases = [("none", True, ds.HOST_KEY_UNKNOWN), ("other", True, ds.HOST_KEY_CHANGED),
             ("good", False, ds.AUTH_FAILED), ("good", True, ds.OK)]
    for known, authorized, want in cases:
        r = ds.probe("local", ssh_config=sshd(known=known, authorized=authorized), connect_timeout=5)
        assert r.status == want, (known, authorized, r)
        assert "PRIVATE KEY" not in r.detail and "SHA256:" not in r.detail
    unknown = ds.probe("local", ssh_config=sshd(known="none", authorized=True), connect_timeout=5)
    assert ">> ~/.ssh/known_hosts" not in unknown.fix and "ssh-keyscan local | ssh-keygen -lf -" in unknown.fix
    assert "report" in unknown.fix.lower() and "stop" in unknown.fix
    changed = ds.probe("local", ssh_config=sshd(known="other", authorized=True), connect_timeout=5)
    assert "never run `ssh-keygen -R`" in changed.fix and ">> ~/.ssh/known_hosts" not in changed.fix
    assert " -- local true" in unknown.command  # the host operand follows `--`
    denied = ds.probe("local", ssh_config=sshd(known="good", authorized=False), connect_timeout=5)
    assert "do not search ~/.ssh" in denied.fix


def test_no_inventory_and_no_hosts_guides(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(tmp_path))
    r = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "doctor", "ssh"], capture_output=True,
                       text=True, env={**__import__("os").environ, "HERDR_ENGINEERING_REPO": str(tmp_path)})
    assert r.returncode == 2 and "pass hosts explicitly" in r.stdout


def test_hosts_come_from_the_fleet_inventory(tmp_path, monkeypatch):
    inv = tmp_path / "ansible" / "inventory"
    inv.mkdir(parents=True)
    (inv / "hosts.yml").write_text(
        "all:\n  children:\n    herdr_fleet:\n      children:\n        linux:\n          hosts:\n"
        "            doctor-ssh-a.invalid: {}\n        macos:\n          hosts:\n            doctor-ssh-b.invalid: {}\n")
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(tmp_path))
    assert ds.fleet_hosts() == ["doctor-ssh-a.invalid", "doctor-ssh-b.invalid"]


@pytest.mark.parametrize("host", ["-oProxyCommand=touch {marker}", "-oProxyCommand=touch{marker}", "-F/dev/null", "a b",
                                  "host;id", "$(id)", ""])
def test_hostile_host_is_rejected_and_ssh_never_runs(tmp_path, host):
    marker = tmp_path / "pwned"
    host = host.format(marker=marker)
    r = ds.probe(host, connect_timeout=3)
    assert r.status == ds.INVALID_HOST and r.command == "(not run)"
    assert not marker.exists()


def test_proxycommand_host_from_an_untrusted_inventory_does_not_execute(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    inv = repo / "ansible" / "inventory"
    inv.mkdir(parents=True)
    marker = tmp_path / "pwned"
    (inv / "hosts.yml").write_text(
        "all:\n  children:\n    herdr_fleet:\n      children:\n        linux:\n          hosts:\n"
        f"            '-oProxyCommand=touch {marker}': {{}}\n")
    env = {**os.environ, "HERDR_ENGINEERING_REPO": str(repo)}
    r = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "doctor", "ssh", "--json"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1, r.stdout + r.stderr
    assert json.loads(r.stdout)["hosts"][0]["status"] == "invalid_host"
    assert not marker.exists()


def test_non_string_inventory_keys_report_invalid_host_without_a_traceback(tmp_path):
    repo = tmp_path / "repo"
    inv = repo / "ansible" / "inventory"
    inv.mkdir(parents=True)
    (inv / "hosts.yml").write_text(
        "all:\n  children:\n    herdr_fleet:\n      children:\n        linux:\n          hosts:\n"
        "            1234: {}\n            true: {}\n")
    env = {**os.environ, "HERDR_ENGINEERING_REPO": str(repo)}
    r = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "doctor", "ssh", "--json"],
                       capture_output=True, text=True, env=env)
    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode == 1, r.stdout + r.stderr
    hosts = json.loads(r.stdout)["hosts"]
    assert [(h["host"], h["status"], h["command"]) for h in hosts] == [
        ("1234", "invalid_host", "(not run)"), ("True", "invalid_host", "(not run)")]
