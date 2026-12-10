"""The herdr-jobs container, part 2: fabric certificates, collab certificate + sync, pipelines sync.

Parse-level tests (compose, crontab, Dockerfile, the gated `install` paths of the scripts, deploy.sh) run everywhere. The docker
tests at the bottom build the real image and run the real tools and wrappers inside it as the host uid; they never contact AWS,
Let's Encrypt or GitHub (the wrappers are run on a home with nothing deployed, or on a local bare repository)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CP = ROOT / "deploy" / "control-plane"
JOBS = CP / "jobs"
OVERLAY = CP / "compose.jobs.yaml"
DOCKERFILE = JOBS / "Dockerfile"
CRONTAB = JOBS / "crontab"
HOME_VAR = "${HERDR_JOBS_HOME:?run deploy.sh}"

_spec = importlib.util.spec_from_file_location("_jobs2_deploy_harness", ROOT / "tests" / "test_deploy_scripts.py")
assert _spec and _spec.loader
_ds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ds)
env = _ds.env
candidate_ref = _ds.candidate_ref


def _service() -> dict:
    return yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["services"]["herdr-jobs"]


def _cron() -> dict[str, tuple[str, str]]:
    """job script name -> (schedule, command) for every crontab line."""
    out: dict[str, tuple[str, str]] = {}
    for raw in CRONTAB.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split(None, 5)
        sched, cmd = " ".join(fields[:5]), fields[5]
        script = next(t for t in cmd.split() if t.startswith("/opt/herdr-jobs/")).rsplit("/", 1)[1]
        out[script] = (sched, cmd)
    return out


# ---------------------------------------------------------------------------------------------------------- crontab


def test_the_four_new_jobs_mirror_the_schedules_of_the_timers_they_replace() -> None:
    cron = _cron()
    assert cron["fabric-certs.sh"][0].endswith("* * * *") and cron["fabric-certs.sh"][0].split()[1] == "*"  # hourly
    assert cron["collab-cert-renew.sh"][0] == "0 3,15 * * *"
    assert cron["collab-sync-job.sh"][0] == "* * * * *"
    assert cron["pipelines-sync.sh"][0] == "*/5 * * * *"


def test_every_new_job_is_bounded_with_term_before_kill_and_the_umask_is_kept() -> None:
    cron = _cron()
    for name in ("fabric-certs.sh", "collab-cert-renew.sh", "collab-sync-job.sh", "pipelines-sync.sh"):
        assert re.search(r"timeout -k \d+ \d+ /opt/herdr-jobs/", cron[name][1]), name
    assert cron["collab-cert-renew.sh"][1].startswith("umask 077 && timeout")  # the unit's UMask=0077
    assert "--timeout" not in cron["pipelines-sync.sh"][1]
    secs = int(re.search(r"timeout -k (\d+) (\d+)", cron["pipelines-sync.sh"][1]).group(2))  # type: ignore[union-attr]
    assert secs == 600  # the unit's TimeoutStartSec=10min


def test_the_pipelines_job_uses_the_container_paths_and_validator() -> None:
    cmd = _cron()["pipelines-sync.sh"][1]
    for flag in ("--dir", "--clone", "--work-dir", "--validator /opt/herdr-jobs/deployment_definitions.py"):
        assert flag in cmd
    assert '"$HOME/.local/share/herdr-engineering/pipelines"' in cmd


def test_the_stop_grace_still_exceeds_every_job() -> None:
    longest = 0
    for _name, (_s, cmd) in _cron().items():
        m = re.search(r"timeout -k (\d+) (\d+)", cmd)
        assert m
        longest = max(longest, int(m.group(1)) + int(m.group(2)))
    assert int(_service()["stop_grace_period"][:-1]) > longest


# ----------------------------------------------------------------------------------------------------- compose overlay


def _vols() -> list[str]:
    return _service()["volumes"]


def _dst(v: str) -> str:
    return v.replace(":?run deploy.sh}", "?}").split(":")[1].replace("?}", ":?run deploy.sh}")


def test_the_network_is_a_dedicated_bridge_not_the_host_and_not_shared() -> None:
    svc = _service()
    assert svc["networks"] == ["jobs"] and "network_mode" not in svc and not svc.get("ports")
    net = yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["networks"]
    assert set(net) == {"jobs"}
    assert net["jobs"]["driver"] == "bridge" and net["jobs"].get("external") is not True
    assert net["jobs"]["driver_opts"]["com.docker.network.bridge.enable_icc"] == "false"


def test_credentials_are_mounted_read_only_and_never_put_in_the_environment() -> None:
    svc = _service()
    assert svc["environment"] == {"HOME": HOME_VAR, "TZ": "America/Los_Angeles"}
    cred_targets = (".aws/credentials", ".aws/config", "aws-acme-credentials", ".ssh/id_ed25519", ".ssh/known_hosts", ".ssh/config")
    for target in cred_targets:
        mounts = [v for v in _vols() if _dst(v).endswith(target)]
        assert len(mounts) == 1 and mounts[0].endswith(":ro"), target
    # the tailscaled socket directory and the collab slice are read-only too
    assert any(v.endswith("/var/run/tailscale:ro") for v in _vols())
    assert any(_dst(v).endswith("/.config/herdr-engineering/collab") and v.endswith(":ro") for v in _vols())
    # no mount reaches the operator's whole home, ssh directory or aws directory
    for v in _vols():
        dst = _dst(v)
        assert dst not in (HOME_VAR, f"{HOME_VAR}/.ssh", f"{HOME_VAR}/.aws"), v


def test_writable_mounts_are_exactly_what_the_jobs_write() -> None:
    rw = sorted(
        _dst(v).replace(HOME_VAR, "~") for v in _vols() if not v.endswith(":ro") and "docker.sock" not in v
    )
    assert rw == sorted(
        [
            "~/.local/share/herdr-engineering/backups/control-plane",
            "~/.local/share/herdr-memory/backups",
            "~/.config/herdr-engineering/acme",
            "~/.config/herdr-engineering/ca",
            "~/.config/herdr-engineering/tailnet-cert",
            "~/.local/share/herdr-engineering/collab-acme",
            "~/.local/share/herdr-engineering/collab-provision",
            "${HERDR_JOBS_COLLAB_SYNC_DIR:?run deploy.sh}",
            "${HERDR_JOBS_COLLAB_SYNC_DIR:?run deploy.sh}.lock",
            "${HERDR_JOBS_COLLAB_DATA_DIR:?run deploy.sh}",
            "${HERDR_JOBS_COLLAB_CERT_DIR:?run deploy.sh}",
            "~/.local/share/herdr-engineering/pipelines",
            "~/.local/share/herdr-engineering/pipelines-work",
            "~/.local/share/herdr-engineering/inferweave-pipelines.git",
            "~/.local/state/herdr-jobs/ci-report-relay",
        ]
    )


def test_the_collab_slice_directory_holds_nothing_but_the_slice() -> None:
    """collab-public mounts the slice directory whole (deploy.sh only_file checks it): the job's flags live in collab-jobs."""
    script = (CP / "collab-sync.sh").read_text(encoding="utf-8")
    assert "collab-jobs" in script
    assert any(_dst(v).endswith("/.config/herdr-engineering/collab-jobs") for v in _vols())
    assert "collab-jobs/jobs.env" in (JOBS / "collab-sync-job.sh").read_text(encoding="utf-8")


def test_the_label_names_every_scheduled_job() -> None:
    from herdr_engineering import jobs_container as jc

    assert set(_service()["labels"][jc.LABEL].split(",")) == {
        jc.GATEWAY_MONITOR, jc.HINDSIGHT_BACKUP, jc.CONTROLPLANE_BACKUP,
        jc.FABRIC_CERTS, jc.COLLAB_CERT_RENEW, jc.COLLAB_SYNC, jc.PIPELINES_SYNC, jc.CI_REPORT_RELAY,
    }  # fmt: skip


# --------------------------------------------------------------------------------------------------------- Dockerfile


def test_the_dockerfile_pins_and_verifies_every_new_tool() -> None:
    d = DOCKERFILE.read_text(encoding="utf-8")
    for arg in ("TAILSCALE_VERSION", "AWS_CLI_VERSION"):
        assert re.search(rf"^ARG {arg}=\d+\.\d+\.\d+$", d, re.M), arg
    for arg in ("TAILSCALE_SHA256", "AWS_CLI_SHA256"):
        for arch in ("AMD64", "ARM64"):
            assert re.search(rf"^ARG {arg}_{arch}=[0-9a-f]{{64}}$", d, re.M), f"{arg}_{arch}"
    assert d.count("sha256sum -c") >= 4
    assert "-c /opt/herdr-jobs/constraints.txt" in d and "certbot-dns-route53" in d
    for pkg in ("git", "openssh-client", "openssl", "libnss-wrapper"):
        assert re.search(rf"\b{pkg}\b", d), pkg
    assert "unzip" in d and re.search(r"apt-get purge[^\n]*unzip|purge -y[^\n]*unzip", d), "unzip must not stay in the image"
    assert not re.search(r"^(RUN|ADD).*(latest|curl [^\n]*\| *(ba)?sh)", d, re.M)


def test_every_download_in_the_dockerfile_retries_transient_failures_and_is_still_checksummed() -> None:
    d = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r'^\s*retry="--retry 5 --retry-delay 3 --retry-connrefused --connect-timeout 20 --max-time 600"; \\$', d, re.M)
    assert "--retry-all-errors" not in d, "with -f it would also retry 403/404"
    curls = re.findall(r"^\s*curl\b[^\n]*", d, re.M)
    assert len(curls) == 4, curls
    assert all(c.lstrip().startswith("curl $retry ") for c in curls), curls
    assert d.count("sha256sum -c -") == 4


def test_pipelines_sync_forces_ssh_never_to_multiplex_on_every_hop_and_leaves_host_key_checking_alone() -> None:
    text = (CP / "pipelines-sync.sh").read_text()
    line = next(ln for ln in text.splitlines() if ln.startswith("export GIT_SSH_COMMAND="))
    for opt in ("ControlMaster=no", "ControlPath=none", "ControlPersist=no"):
        assert f"-o {opt}" in line, line
    assert "-F '$SSH_CFG'" in line, "-F reaches the ProxyJump hop, a command-line -o does not"
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "StrictHostKeyChecking" not in code and "UserKnownHostsFile" not in code


def _proxyjump_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    cfg = home / ".ssh/config"
    cfg.write_text(
        "Host *\n  ControlMaster auto\n  ControlPath ~/.ssh/controlmasters/%r@%h-%p\n  ControlPersist 30m\n  LogLevel DEBUG1\n"
        "Host target\n  HostName 127.0.0.1\n  Port 1\n  ProxyJump jump\nHost jump\n  HostName 127.0.0.1\n  Port 2\n  User jj\n"
    )
    cfg.chmod(0o600)
    return home


def test_the_forced_ssh_config_reaches_the_proxyjump_hop_and_is_removed_afterwards(tmp_path: Path) -> None:
    """A real ssh (ProxyJump to a closed port): the jump hop is started with the forced -F config, never the user's `ControlMaster auto`."""
    home = _proxyjump_home(tmp_path)
    for d in ("pipelines", "work", "clone.git", "tmp"):
        (home / d).mkdir()
    e = {**os.environ, "HOME": str(home), "TMPDIR": str(home / "tmp")}
    run = subprocess.run(
        ["bash", str(CP / "pipelines-sync.sh"), "once", "--remote", "ssh://git@target/x.git", "--dir", f"{home}/pipelines",
         "--clone", f"{home}/clone.git", "--work-dir", f"{home}/work", "--validator", str(ROOT / "herdr_engineering/control_plane/deployment_definitions.py")],
        env=e, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    out = run.stdout + run.stderr
    assert run.returncode != 0
    hop = next((ln for ln in out.splitlines() if "Executing proxy command" in ln), "")
    assert re.search(r"exec ssh -F \S+/pipelines-sync-ssh\.\w+/config ", hop), out
    assert "unix_listener" not in out and "controlmasters" not in out
    assert list((home / "tmp").iterdir()) == [], "the generated ssh config is removed on exit"


def test_the_forced_config_makes_every_host_of_a_proxyjump_alias_unmultiplexed_and_keeps_the_aliases(tmp_path: Path) -> None:
    home = _proxyjump_home(tmp_path)
    forced = tmp_path / "forced"
    forced.write_text(f"Host *\n  ControlMaster no\n  ControlPath none\n  ControlPersist no\nInclude {home}/.ssh/config\n")
    forced.chmod(0o600)
    for host in ("target", "jump"):
        g = subprocess.run(["ssh", "-F", str(forced), "-G", host], capture_output=True, text=True, timeout=30).stdout
        assert "controlmaster false" in g and not any(ln.startswith("controlpath ") for ln in g.splitlines()), (host, g)
    jump = subprocess.run(["ssh", "-F", str(forced), "-G", "jump"], capture_output=True, text=True, timeout=30).stdout
    assert "user jj" in jump and "port 2" in jump, "the user's own config stays effective"


def test_the_dry_run_says_the_jobs_container_not_a_timer_runs_the_sync(env) -> None:
    r = _ds.deploy(env, "--dry-run")
    assert r.returncode == 0, r.stderr
    line = next(ln for ln in r.stdout.splitlines() if "herdr-pipelines-sync" in ln)
    assert "fallback service unit and NO timer" in line and "id_ed25519" in line and "sync timer" not in line, line


def test_the_dry_run_wording_uses_the_same_jobs_container_checks_as_the_real_install() -> None:
    text = (CP / "deploy.sh").read_text()
    assert re.search(r"""\[ "\$JOBS" = 1 \] && grep -q -- '--jobs-container' "\$WORK/deploy/control-plane/pipelines-sync\.sh" """, text)
    assert re.search(r"""\[ "\$JOBS" = 1 \] && grep -q -- '--jobs-container' "\$WORK/deploy/control-plane/collab-sync\.sh" """, text)
    assert 'DRY_COLLAB_UNITS="the collab-sync, collab-cert-renew and collab-spawn timers"' in text, "without the jobs container all three timers"
    assert "herdr-collab-spawn timer, which stays native" in text and "NOT their timers" in text
    assert "and the collab-sync $(" not in text and "herdr-pipelines-sync $(" not in text


def test_the_constraints_pin_the_certificate_tools_and_match_the_lock_file() -> None:
    text = (JOBS / "constraints.txt").read_text(encoding="utf-8")
    for name in ("certbot", "certbot-dns-route53", "acme", "boto3"):
        assert re.search(rf"^{name}==\d", text, re.M), name
    if importlib.util.find_spec("uv") is None and not os.environ.get("CI"):
        pytest.skip("uv lives in the ci-tools extra (installed by scripts/ci/unit-gates.sh); CI never skips this")
    fresh = subprocess.run(
        [sys.executable, "-m", "uv", "export", "--locked", "--no-dev", "--extra", "collab", "--extra", "review-gate",
         "--extra", "share", "--extra", "acme", "--no-emit-project", "--no-hashes", "--no-header", "--no-annotate"],
        cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip
    assert fresh.returncode == 0, fresh.stderr

    def pins(s: str) -> list[str]:
        return [ln for ln in s.splitlines() if ln.strip() and not ln.startswith("#")]

    assert pins(text) == pins(fresh.stdout)


def test_every_wrapper_is_copied_and_executable() -> None:
    d = DOCKERFILE.read_text(encoding="utf-8")
    for name in ("fabric-certs.sh", "collab-cert-renew.sh", "collab-sync-job.sh", "entrypoint.sh"):
        assert (JOBS / name).stat().st_mode & stat.S_IXUSR, name
        assert f"/opt/herdr-jobs/{name}" in d, name
    for name in ("collab-sync.sh", "pipelines-sync.sh", "certs-sync.sh", "collab-provision.py", "deployment_definitions.py"):
        assert f"/opt/herdr-jobs/{name}" in d, name


def test_wrappers_exit_zero_on_a_host_where_the_feature_is_not_deployed(tmp_path: Path) -> None:
    for name, needle in (("fabric-certs.sh", "not set up"), ("collab-cert-renew.sh", "skipping"), ("collab-sync-job.sh", "skipping")):
        run = subprocess.run(["bash", str(JOBS / name)], env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                             capture_output=True, text=True, timeout=30)  # fmt: skip
        assert run.returncode == 0, (name, run.stderr)
        assert needle in run.stdout, (name, run.stdout)


def _hold_lock(path: Path) -> subprocess.Popen:
    """Hold an flock on `path` (what a running collab-sync or deploy.sh does) until the returned process is killed."""
    p = subprocess.Popen(["flock", str(path), "sleep", "60"])
    for _ in range(100):  # wait until the lock is really held
        if subprocess.run(["flock", "-n", str(path), "true"]).returncode != 0:
            return p
        time.sleep(0.05)
    p.kill()
    raise AssertionError("could not take the lock")


def test_collab_sync_job_runs_the_real_collab_sync_with_flags_read_from_jobs_env_without_sourcing_it(tmp_path: Path) -> None:
    conf = tmp_path / ".config/herdr-engineering"
    (conf / "collab").mkdir(parents=True)
    (conf / "collab-jobs").mkdir()
    slice_ = {"sections": {"control_plane": {"values": {"collab": {"cognito_pool": "us-west-2_TESTPOOL", "cognito_group": "g"}}}}}
    (conf / "collab/collab-config.json").write_text(json.dumps(slice_))
    sync = tmp_path / "sync"
    (conf / "collab-jobs/jobs.env").write_text(
        f"SYNC_DIR={sync}\nDATA_DIR=/d\nCERT_DIR=/c\nCERT_SRC=/src\nSHARE_HOST=share.example\nMEMBER_HOST=\n$(touch {tmp_path}/PWNED)=x\n"
    )
    bin_ = tmp_path / "bin"   # both real scripts side by side, as in /opt/herdr-jobs
    bin_.mkdir()
    for src in (JOBS / "collab-sync-job.sh", CP / "collab-sync.sh"):
        shutil.copy(src, bin_ / src.name)
    holder = _hold_lock(Path(f"{sync}.lock"))   # a run in progress: the real script must see the lock at the --dir it was given
    try:
        run = subprocess.run(["bash", "-x", str(bin_ / "collab-sync-job.sh")], env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                             cwd=tmp_path, capture_output=True, text=True, timeout=60)  # fmt: skip
    finally:
        holder.kill()
        holder.wait()
    assert run.returncode == 0, run.stderr
    assert "another collab-sync is running" in run.stderr, "collab-sync.sh itself ran with --dir from jobs.env"
    exec_line = next(ln for ln in run.stderr.splitlines() if "collab-sync.sh once" in ln)
    for needle in (f"--dir {sync}", "--data-dir /d", "--cert-dir /c", "--cert-src /src", "--share-host share.example",
                   f"--config {conf}/collab/collab-config.json"):  # fmt: skip
        assert needle in exec_line, (needle, exec_line)
    assert "--member-host" not in exec_line and "rakazo" not in exec_line.lower()
    assert not (tmp_path / "PWNED").exists(), "jobs.env is parsed, never executed"


def test_collab_sync_job_skips_without_jobs_env_even_when_the_slice_is_still_there(tmp_path: Path) -> None:
    conf = tmp_path / ".config/herdr-engineering/collab"
    conf.mkdir(parents=True)
    (conf / "collab-config.json").write_text("{}")
    run = subprocess.run(["bash", str(JOBS / "collab-sync-job.sh")], env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                         capture_output=True, text=True, timeout=30)  # fmt: skip
    assert run.returncode == 0 and "skipping" in run.stdout


def test_collab_cert_renew_reads_the_cert_name_and_acme_dir_from_jobs_env(tmp_path: Path) -> None:
    acme = tmp_path / "other-acme"
    (acme / "config/renewal").mkdir(parents=True)
    (acme / "config/renewal/other.example.conf").write_text("x")
    jobs = tmp_path / ".config/herdr-engineering/collab-jobs"
    jobs.mkdir(parents=True)
    (jobs / "jobs.env").write_text(f"SYNC_DIR=/s\nCERT_NAME=other.example\nACME_DIR={acme}\n")
    # certbot would contact Let's Encrypt: a recording executable stands in for it (this test is about the arguments)
    e = _shim_dir(tmp_path, certbot='printf "%s\\n" "$@" > "$HOME/certbot-args"')
    run = subprocess.run(["bash", str(JOBS / "collab-cert-renew.sh")], env=e, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    args = (tmp_path / "certbot-args").read_text().split("\n")
    assert args[args.index("--cert-name") + 1] == "other.example"
    assert args[args.index("--config-dir") + 1] == f"{acme}/config"
    assert args[args.index("--work-dir") + 1] == f"{acme}/work" and args[args.index("--logs-dir") + 1] == f"{acme}/logs"


# ------------------------------------------------------------------------------------------------- the gated installs


def _shim_dir(tmp_path: Path, **scripts: str) -> dict[str, str]:
    d = tmp_path / "shims"
    d.mkdir(exist_ok=True)
    for name, body in scripts.items():
        (d / name).write_text("#!/usr/bin/env bash\n" + body + "\n")
        (d / name).chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}", "HOME": str(tmp_path)}


def test_pipelines_sync_install_with_jobs_container_writes_no_timer_and_enables_nothing(tmp_path: Path) -> None:
    e = _shim_dir(tmp_path, systemctl='echo "systemctl $*" >> "$HOME/calls"')
    run = subprocess.run(["bash", str(CP / "pipelines-sync.sh"), "install", "--jobs-container"], env=e,
                         capture_output=True, text=True, timeout=30)  # fmt: skip
    assert run.returncode == 0, run.stderr
    assert "scheduled by the herdr-jobs container" in run.stdout
    assert not (tmp_path / "calls").exists()   # no daemon-reload, no enable
    assert not list((tmp_path / ".config/systemd/user").glob("*.timer"))
    assert (tmp_path / ".config/systemd/user/herdr-pipelines-sync.service").is_file()   # manual fallback only


@pytest.mark.parametrize("flags", [("--jobs-container",), ()])
def test_the_pipelines_fallback_unit_uses_the_containers_work_dir_so_there_is_one_lock_and_one_marker(tmp_path: Path, flags) -> None:
    e = _shim_dir(tmp_path, systemctl="exit 0")
    run = subprocess.run(["bash", str(CP / "pipelines-sync.sh"), "install", *flags], env=e, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    unit = (tmp_path / ".config/systemd/user/herdr-pipelines-sync.service").read_text()
    work = f"{tmp_path}/.local/share/herdr-engineering/pipelines-work"
    assert f'--work-dir "{work}"' in unit or f"--work-dir {work}" in unit, unit
    assert f"--work-dir {work}" in CRONTAB.read_text() or '--work-dir "$HOME/.local/share/herdr-engineering/pipelines-work"' in CRONTAB.read_text()


def test_pipelines_install_notes_describe_what_install_writes_in_jobs_container_mode() -> None:
    text = (CP / "pipelines-sync.sh").read_text() + (CP / "deploy.sh").read_text()
    assert "so install does nothing" not in text
    assert "install writes no unit" not in text


def test_pipelines_sync_install_without_the_flag_still_installs_the_timer(tmp_path: Path) -> None:
    e = _shim_dir(tmp_path, systemctl='echo "systemctl $*" >> "$HOME/calls"')
    run = subprocess.run(["bash", str(CP / "pipelines-sync.sh"), "install"], env=e, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert "enable --now herdr-pipelines-sync.timer" in (tmp_path / "calls").read_text()


def _certs_install_timer(tmp_path: Path, label: str | None) -> subprocess.CompletedProcess:
    """Run certs-sync.sh's own install_timer (extracted verbatim) with a docker stand-in answering the label query."""
    e = _shim_dir(
        tmp_path,
        docker=f'if [ "$1" = inspect ]; then {"echo " + label if label is not None else "exit 1"}; fi',
        systemctl='echo "systemctl $*" >> "$HOME/calls"',
    )
    src = (ROOT / "deploy/fabric-stack/certs-sync.sh").read_text(encoding="utf-8")
    funcs = re.search(r"^jobs_container_schedules\(\) \{.*?^\}\n.*?^install_timer\(\) \{.*?^\}\n", src, re.M | re.S)
    assert funcs, "certs-sync.sh lost jobs_container_schedules/install_timer"
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail\nENG=herdr-eng\nBASE=\"$HOME/.config/herdr-engineering\"\nACME_AWS_CREDS=/x\n{funcs.group(0)}\ninstall_timer'],
        env=e, capture_output=True, text=True, timeout=30,
    )  # fmt: skip


def test_fabric_certs_install_skips_its_timer_when_the_jobs_container_schedules_it(tmp_path: Path) -> None:
    run = _certs_install_timer(tmp_path, "gateway-monitor,fabric-certs,collab-sync")
    assert run.returncode == 0, run.stderr
    assert "scheduled by the herdr-jobs container" in run.stdout
    assert not (tmp_path / "calls").exists() and not (tmp_path / ".config/systemd").exists()


@pytest.mark.parametrize("label", [None, "gateway-monitor,hindsight-backup", ""])
def test_fabric_certs_install_keeps_its_timer_without_the_job_in_the_jobs_container(tmp_path: Path, label) -> None:
    run = _certs_install_timer(tmp_path, label)
    assert run.returncode == 0, run.stderr
    assert (tmp_path / ".config/systemd/user/herdr-fabric-certs.timer").exists()
    assert "enable --now herdr-fabric-certs.timer" in (tmp_path / "calls").read_text()


def test_collab_sync_install_for_the_jobs_container_writes_jobs_env_and_no_sync_or_renew_timer(tmp_path: Path) -> None:
    home = tmp_path
    conf = home / ".config/herdr-engineering/collab"
    conf.mkdir(parents=True)
    (conf / "collab-config.json").write_text("{}")
    e = _shim_dir(
        tmp_path,
        systemctl='echo "systemctl $*" >> "$HOME/calls"',
        aws='echo "{}"',
        docker="exit 0",
        python3='exit 0',
    )
    # `install` runs `once` first (it talks to Cognito): drive the install function alone, extracted verbatim
    src = (CP / "collab-sync.sh").read_text(encoding="utf-8")
    fn = re.search(r"^install_for_jobs_container\(\) \{.*?^\}\n", src, re.M | re.S)
    spawn = "install_spawn_timer() { echo spawn-timer-installed; }"
    assert fn
    script = (
        "set -euo pipefail\n"
        f'CONFIG="{conf}/collab-config.json"; DIR=/s; DATA_DIR=/d; CERT_DIR=/c; CERT_SRC=/src; SHARE_HOST=h.example; MEMBER_HOST=; CERT_NAME=cn.example; ACME=/acme\n'
        f"{spawn}\n{fn.group(0)}\ninstall_for_jobs_container\n"
    )
    run = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    jobs_env = home / ".config/herdr-engineering/collab-jobs/jobs.env"
    assert jobs_env.read_text() == (
        "SYNC_DIR=/s\nDATA_DIR=/d\nCERT_DIR=/c\nCERT_SRC=/src\nSHARE_HOST=h.example\nMEMBER_HOST=\nCERT_NAME=cn.example\nACME_DIR=/acme\n"
    )
    assert stat.S_IMODE(jobs_env.stat().st_mode) == 0o600 and stat.S_IMODE(jobs_env.parent.stat().st_mode) == 0o700
    assert "scheduled by the herdr-jobs container" in run.stdout and "spawn-timer-installed" in run.stdout
    assert not (home / ".config/systemd/user/herdr-collab-sync.timer").exists()
    assert not (home / ".config/systemd/user/herdr-collab-cert-renew.timer").exists()


def test_collab_sync_install_timer_returns_before_the_renew_timer_in_jobs_mode() -> None:
    src = (CP / "collab-sync.sh").read_text(encoding="utf-8")
    body = src[src.index("install_timer() {") :]
    assert body.index("JOBS_CONTAINER") < body.index("install_renew_timer")
    assert "--jobs-container) JOBS_CONTAINER=1" in src


def test_collab_spawn_stays_a_native_timer() -> None:
    src = (CP / "collab-sync.sh").read_text(encoding="utf-8")
    fn = src[src.index("install_for_jobs_container() {") :]
    fn = fn[: fn.index("\n}\n")]
    assert "install_spawn_timer" in fn
    deploy = (CP / "deploy.sh").read_text(encoding="utf-8")
    assert "herdr-collab-spawn" not in deploy[deploy.index("retire_superseded_timers() {") : deploy.index("rollback_services() {")]


# -------------------------------------------------------------------------------------------------- pipelines work dir


def test_pipelines_sync_keeps_lock_staging_and_commit_in_a_separate_work_dir(tmp_path: Path) -> None:
    from tests.test_pipelines_sync import (  # reuse the local bare-origin harness helpers
        _definition,
        _git,
    )

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "w"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.test")
    _git(work, "config", "user.name", "t")
    _git(work, "checkout", "-q", "-b", "main")
    (work / "deploy/pipelines").mkdir(parents=True)
    (work / "deploy/pipelines/a-x.yaml").write_text(yaml.safe_dump(_definition("a-x")))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "x")
    _git(work, "push", "-q", "origin", "HEAD:main")
    home = tmp_path / "home"
    out, wd = home / "pipelines", home / "pipelines-work"
    home.mkdir()
    e = dict(os.environ, HOME=str(home), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    run = subprocess.run(
        ["bash", str(CP / "pipelines-sync.sh"), "once", "--remote", f"file://{origin}", "--dir", str(out), "--clone",
         str(home / "clone.git"), "--work-dir", str(wd), "--validator", str(ROOT / "herdr_engineering/control_plane/deployment_definitions.py")],
        env=e, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
    assert sorted(p.name for p in out.iterdir()) == ["a-x.yaml"], "nothing but the definitions in the mounted directory"
    assert (wd / "pipelines.commit").is_file() and (wd / "pipelines.lock").exists()
    assert not (home / "pipelines.lock").exists() and not (home / "pipelines.commit").exists()
    assert not list(wd.glob(".pipelines-staging.*")), "staging is removed"


# ---------------------------------------------------------------------------------------------------------- deploy.sh


def test_no_pipelines_or_collab_timer_is_installed_when_the_jobs_container_runs_them(env) -> None:
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    enables = [ln for ln in env["log"].read_text().splitlines() if ln.startswith("systemctl") and " enable" in ln]
    assert not any(u in ln for ln in enables for u in ("pipelines-sync", "collab-sync", "collab-cert-renew")), enables
    units = env["home"] / ".config/systemd/user"
    if units.exists():
        assert not list(units.glob("herdr-*-sync.timer")) and not list(units.glob("herdr-collab-cert-renew.timer"))


def test_a_deploy_rewrites_a_stale_fallback_unit_with_the_containers_work_dir(env) -> None:
    units = env["home"] / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    (units / "herdr-pipelines-sync.service").write_text('[Service]\nExecStart="/old/pipelines-sync.sh" once --dir "/old"\n')
    assert _ds.deploy(env).returncode == 0
    unit = (units / "herdr-pipelines-sync.service").read_text()
    work = f"{env['home']}/.local/share/herdr-engineering/pipelines-work"
    assert f'--work-dir "{work}"' in unit and "/old" not in unit, unit
    assert '--work-dir "$HOME/.local/share/herdr-engineering/pipelines-work"' in CRONTAB.read_text()


def test_the_placeholders_and_private_directories_exist_after_a_real_deploy(env) -> None:
    assert _ds.deploy(env).returncode == 0
    home = env["home"]
    ph = home / ".local/share/herdr-engineering/jobs-placeholder"
    for f in ("aws-credentials", "aws-config", "aws-acme-credentials", "ssh-key", "ssh-known-hosts", "ssh-config"):
        assert (ph / f).is_file() and (ph / f).stat().st_size == 0, f
    assert (ph / "tailscale").is_dir() or Path("/var/run/tailscale").is_dir()  # a real tailscaled dir is used when present
    for d in (".config/herdr-engineering/acme", ".config/herdr-engineering/ca", ".local/share/herdr-engineering/collab-acme"):
        assert stat.S_IMODE((home / d).stat().st_mode) == 0o700, d
    assert (home / ".local/share/herdr-engineering/pipelines-work").is_dir()
    ledger = home / ".local/share/herdr-engineering/collab-provision"   # the provisioner's ledger lives here (mounted rw)
    assert ledger.is_dir() and stat.S_IMODE(ledger.stat().st_mode) == 0o700


def test_real_credential_files_are_mounted_instead_of_placeholders(env) -> None:
    home = env["home"]
    (home / ".ssh").mkdir()
    (home / ".ssh/id_ed25519").write_text("k")
    (home / ".aws").mkdir()
    (home / ".aws/credentials").write_text("c")
    (home / ".aws/config").write_text("[default]\nregion=us-west-2\n")
    (home / ".ssh/config").write_text("Host x\n")
    assert _ds.deploy(env).returncode == 0
    ph = home / ".local/share/herdr-engineering/jobs-placeholder"
    assert not (ph / "ssh-key").exists() and not (ph / "aws-credentials").exists()
    assert not (ph / "aws-config").exists() and not (ph / "ssh-config").exists()
    assert (ph / "ssh-known-hosts").exists()


def test_a_deploy_with_collab_disabled_removes_a_stale_jobs_env(env) -> None:
    jobs = env["home"] / ".config/herdr-engineering/collab-jobs"
    jobs.mkdir(parents=True)
    (jobs / "jobs.env").write_text("SYNC_DIR=/gone\n")
    assert _ds.deploy(env).returncode == 0
    assert not (jobs / "jobs.env").exists(), "the collab-sync job would otherwise fail every minute once collab is off"


def test_an_empty_acme_credentials_placeholder_still_refuses_the_ambient_aws_fallback(tmp_path: Path) -> None:
    creds = tmp_path / "aws-acme-credentials"
    creds.write_text("")   # the placeholder deploy.sh mounts when the operator has none
    herdr = tmp_path / "herdr-eng"
    herdr.write_text('#!/usr/bin/env bash\necho RAN "$@" >> "$HOME/ran"\n')
    herdr.chmod(0o755)
    run = subprocess.run(["bash", str(ROOT / "deploy/fabric-stack/certs-sync.sh"), "renew"],
                         env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "HERDR_ENG": str(herdr),
                              "FABRIC_ACME_AWS_CREDENTIALS": str(creds), "FABRIC_TS_NAME": ""},
                         capture_output=True, text=True, timeout=30)  # fmt: skip
    assert run.returncode == 1 and "refusing to renew with ambient AWS credentials" in run.stderr
    assert not (tmp_path / "ran").exists()


def test_deploy_script_retires_exactly_the_eight_timers_and_never_the_spawn_timer() -> None:
    deploy = (CP / "deploy.sh").read_text(encoding="utf-8")
    array = re.search(r"^SUPERSEDED_JOBS=\(([^)]*)\)", deploy, re.M)
    assert array
    assert set(array.group(1).split()) == {
        "gateway-monitor", "hindsight-backup", "controlplane-backup", "fabric-certs", "collab-cert-renew", "collab-sync", "pipelines-sync",
        "ci-report-relay",
    }
    assert "herdr-collab-spawn" not in deploy[deploy.index("retire_superseded_timers() {") : deploy.index("rollback_services() {")]


# ---------------------------------------- the timers follow the jobs the TARGET release schedules (forward and rollback)


def _timer_fn(tmp_path: Path, label: str | None, *, enabled: tuple[str, ...], key: bool = True, rollback: bool = False,
              present: tuple[str, ...] | None = None) -> tuple[subprocess.CompletedProcess, list[str]]:  # fmt: skip
    """deploy.sh's own retire_superseded_timers (extracted verbatim) against a release checkout whose compose.jobs.yaml carries
    `label` (None: no overlay at all) and a systemctl recording executable that knows which timers are enabled."""
    deploy = (CP / "deploy.sh").read_text(encoding="utf-8")
    pieces = [re.search(r"^SUPERSEDED_JOBS=\(.*?\)\n", deploy, re.M | re.S).group(0),
              re.search(r"^CI_RELAY_CONTROL_PLANE=.*\n", deploy, re.M).group(0),
              re.search(r"^CI_RELAY_SOURCE_DIR=.*\n", deploy, re.M).group(0)]
    for name in ("jobs_label", "ci_relay_key_usable", "ci_relay_reaches_control_plane", "ci_relay_reaches_hive", "retired_by_deploy",
                 "ci_relay_keep_host", "retire_superseded_timers"):
        pieces.append(re.search(rf"^{name}\(\) \{{.*?^\}}\n", deploy, re.M | re.S).group(0))
    work = tmp_path / "release"
    (work / "deploy/control-plane").mkdir(parents=True)
    if label is not None:
        (work / "deploy/control-plane/compose.jobs.yaml").write_text(f'services:\n  herdr-jobs:\n    labels:\n      herdr.jobs: "{label}"\n')
    allunits = present if present is not None else tuple(f"herdr-{j}.timer" for j in re.findall(r"[a-z-]+", re.search(r"SUPERSEDED_JOBS=\((.*?)\)", pieces[0]).group(1)))
    state = tmp_path / "enabled"
    state.write_text("\n".join(enabled))
    e = _shim_dir(
        tmp_path,
        systemctl=f"""echo "systemctl $*" >> "$HOME/calls"
case "$*" in
  "--user cat "*) case " {' '.join(allunits)} " in *" $3 "*) exit 0 ;; *) exit 1 ;; esac ;;
  "--user is-enabled "*) grep -qx "$3" {state}; exit $? ;;
esac
exit 0""",
    )
    e["DOCKER_HOST"] = f"unix://{tmp_path}/no-docker.sock"   # never the host's daemon
    # the relay's in-container checks, in order: key reader accepts the file, dev.lan does not answer (000), so it stops there
    (tmp_path / "shims/docker").write_text('#!/usr/bin/env bash\ncase "$3" in python3) exit 0 ;; curl) echo 000; exit 0 ;; esac\nexit 255\n')
    (tmp_path / "shims/docker").chmod(0o755)
    ssh = tmp_path / "id_ed25519"
    ssh.write_text("k" if key else "")
    mode = "rollback" if rollback else "forward"
    script = "set -euo pipefail\n" + "".join(pieces) + f'HERDR_JOBS_SSH_KEY="{ssh}"\nretire_superseded_timers "{work}" {mode}\n'
    run = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=30)
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    return run, [c for c in calls if " disable " in c or " enable " in c]


ALL_JOBS = "gateway-monitor,hindsight-backup,controlplane-backup,fabric-certs,collab-cert-renew,collab-sync,pipelines-sync,ci-report-relay"
OLD_JOBS = "gateway-monitor,hindsight-backup,controlplane-backup"


def test_a_target_that_schedules_a_job_has_its_timer_retired(tmp_path: Path) -> None:
    run, calls = _timer_fn(tmp_path, ALL_JOBS, enabled=("herdr-fabric-certs.timer",))
    assert run.returncode == 0, run.stderr
    assert "systemctl --user disable --now herdr-fabric-certs.timer" in calls


def test_a_target_that_lacks_a_job_gets_its_disabled_timer_back(tmp_path: Path) -> None:
    # an older release with the jobs container but without the four newer jobs: nothing would renew fabric certificates
    run, calls = _timer_fn(tmp_path, OLD_JOBS, enabled=("herdr-gateway-monitor.timer",))
    assert run.returncode == 0, run.stderr
    for job in ("fabric-certs", "collab-cert-renew", "collab-sync", "pipelines-sync"):
        assert f"systemctl --user enable --now herdr-{job}.timer" in calls, (job, calls)
    assert not any("herdr-ci-report-relay.timer" in c for c in calls), "no deploy disabled it: see the rollback tests below"
    assert "systemctl --user disable --now herdr-gateway-monitor.timer" in calls
    assert not any("enable --now herdr-gateway-monitor" in c for c in calls)


def test_a_target_without_the_jobs_overlay_gets_every_timer_back(tmp_path: Path) -> None:
    _run, calls = _timer_fn(tmp_path, None, enabled=())
    # every timer but the relay's, which comes back only when a deploy disabled it
    assert sum(" enable --now " in c for c in calls) == 7 and not any(" disable " in c for c in calls)


def test_an_already_enabled_timer_of_a_job_the_target_lacks_is_left_alone(tmp_path: Path) -> None:
    _run, calls = _timer_fn(tmp_path, OLD_JOBS, enabled=tuple(f"herdr-{j}.timer" for j in ALL_JOBS.split(",")))
    assert not any(" enable " in c for c in calls)


def test_rolling_back_never_retires_but_does_restore(tmp_path: Path) -> None:
    run, calls = _timer_fn(tmp_path, OLD_JOBS, enabled=("herdr-gateway-monitor.timer",), rollback=True)
    assert run.returncode == 0, run.stderr
    assert not any(" disable " in c for c in calls)
    assert "systemctl --user enable --now herdr-collab-sync.timer" in calls


def test_the_pipelines_timer_is_kept_while_the_container_has_no_ssh_key(tmp_path: Path) -> None:
    run, calls = _timer_fn(tmp_path, ALL_JOBS, enabled=("herdr-pipelines-sync.timer",), key=False)
    assert run.returncode == 0, run.stderr
    assert not any("herdr-pipelines-sync.timer" in c for c in calls)
    assert "herdr-pipelines-sync.timer" in run.stderr and "id_ed25519" in run.stderr
    assert "systemctl --user disable --now herdr-collab-sync.timer" in calls, "the other jobs are still retired"


# ------------------------------------------------------------------------------------------------------- real docker

_STRICT = bool(os.environ.get("CI")) or os.environ.get("HERDR_REQUIRE_DOCKER") == "1"


def _docker(*args: str, check: bool = True, timeout: int = 1800) -> subprocess.CompletedProcess:
    run = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and run.returncode != 0:
        pytest.fail(f"docker {' '.join(args[:6])} failed ({run.returncode}): {(run.stdout + run.stderr)[-1500:]}")
    return run


@pytest.fixture(scope="module")
def jobs_image():
    if os.environ.get("HERDR_SKIP_DOCKER") == "1":
        pytest.skip("HERDR_SKIP_DOCKER=1")
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode != 0:
        if _STRICT:
            pytest.fail("no docker daemon (required under CI or HERDR_REQUIRE_DOCKER=1)")
        pytest.skip("no docker daemon is reachable")
    token = uuid.uuid4().hex[:10]
    base, image = f"herdr-jobs2-test-base:{token}", f"herdr-jobs2-test:{token}"
    _docker("build", "-q", "-f", str(ROOT / "deploy/fabric-stack/Dockerfile"), "--build-arg", "GIT_COMMIT=jobs2-test", "-t", base, str(ROOT))
    _docker("build", "-q", "-f", str(DOCKERFILE), "--build-arg", f"BASE_IMAGE={base}", "-t", image, str(ROOT))
    yield image
    _docker("rmi", "-f", image, base, check=False)


# the entrypoint's own passwd step (its text, up to the exec), evaluated by a shell inside the container
NSS_STEP = 'eval "$(sed -n \'/^uid=/,/^fi$/p\' /opt/herdr-jobs/entrypoint.sh)"'


def _run(image: str, *cmd: str, home: Path | None = None, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    """Run `cmd` in the image as the host uid with the production hardening (read-only root, no capabilities)."""
    args = ["run", "--rm", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp:mode=1777",
            "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", cmd[0]]  # fmt: skip
    if home is not None:
        args += ["-e", f"HOME={home}", "-v", f"{home}:{home}"]
    return _docker(*args, *extra, image, *cmd[1:], check=False)


def test_the_tools_run_and_report_the_pinned_versions(jobs_image: str) -> None:
    d = DOCKERFILE.read_text(encoding="utf-8")
    ts = re.search(r"ARG TAILSCALE_VERSION=([\d.]+)", d).group(1)  # type: ignore[union-attr]
    aws = re.search(r"ARG AWS_CLI_VERSION=([\d.]+)", d).group(1)  # type: ignore[union-attr]
    run = _run(jobs_image, "tailscale", "version")
    assert run.returncode == 0 and run.stdout.split()[0] == ts, run.stdout + run.stderr
    run = _run(jobs_image, "aws", "--version")
    assert run.returncode == 0 and f"aws-cli/{aws}" in run.stdout, run.stdout + run.stderr
    for cmd in (("git", "--version"), ("openssl", "version"), ("flock", "--version"), ("cmp", "--version")):
        run = _run(jobs_image, *cmd)
        assert run.returncode == 0, (cmd, run.stdout + run.stderr)
    # ssh refuses a uid without a passwd entry: the entrypoint's step (tested below) supplies it
    run = _run(jobs_image, "sh", "-c", NSS_STEP + "; ssh -V")
    assert run.returncode == 0 and "OpenSSH" in run.stdout + run.stderr, run.stdout + run.stderr


def test_certbot_and_its_route53_plugin_are_installed_at_the_pinned_versions(jobs_image: str) -> None:
    pins = (JOBS / "constraints.txt").read_text(encoding="utf-8")
    want = re.search(r"^certbot==([\d.]+)", pins, re.M).group(1)  # type: ignore[union-attr]
    run = _run(jobs_image, "certbot", "--version")
    assert run.returncode == 0 and want in run.stdout + run.stderr, run.stdout + run.stderr
    run = _run(jobs_image, "certbot", "plugins")
    assert "dns-route53" in run.stdout + run.stderr, run.stdout + run.stderr


def test_herdr_eng_with_the_acme_extra_imports(jobs_image: str) -> None:
    run = _run(jobs_image, "python3", "-c", "import herdr_engineering, acme, certbot, boto3; print('ok')")
    assert run.returncode == 0 and "ok" in run.stdout, run.stdout + run.stderr


def test_supercronic_accepts_the_whole_crontab_and_the_entrypoint_runs_it_as_pid_1(jobs_image: str) -> None:
    run = _run(jobs_image, "/usr/local/bin/supercronic", "-test", "/opt/herdr-jobs/crontab")
    assert run.returncode == 0 and "crontab is valid" in run.stdout + run.stderr, run.stdout + run.stderr
    assert "ENTRYPOINT" in DOCKERFILE.read_text(encoding="utf-8")


def test_an_arbitrary_host_uid_has_a_passwd_entry_so_ssh_works(jobs_image: str) -> None:
    """The entrypoint's passwd step (its own text, run up to the exec) makes `id -un` and ssh work for a uid the image lacks."""
    uid = 4242
    step = NSS_STEP + "; id -un; ssh -G example.invalid > /dev/null && echo ssh-ok"
    run = _docker(
        "run", "--rm", "--read-only", "--tmpfs", "/tmp:mode=1777", "--user", f"{uid}:{uid}", "-e", "HOME=/tmp",
        "--entrypoint", "sh", jobs_image, "-c", step,
        check=False,
    )  # fmt: skip
    assert run.returncode == 0 and "herdr" in run.stdout and "ssh-ok" in run.stdout, run.stdout + run.stderr
    assert "No user exists" not in run.stderr
    bare = _docker("run", "--rm", "--user", f"{uid}:{uid}", "--entrypoint", "ssh", jobs_image, "-G", "example.invalid", check=False)
    assert "No user exists" in bare.stderr, "without the wrapper ssh refuses the uid (this is why the entrypoint exists)"


def test_the_wrappers_skip_cleanly_inside_the_container_on_an_undeployed_home(jobs_image: str, tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    home.chmod(0o777)
    for name in ("fabric-certs.sh", "collab-cert-renew.sh", "collab-sync-job.sh"):
        run = _run(jobs_image, f"/opt/herdr-jobs/{name}", home=home)
        assert run.returncode == 0, (name, run.stdout + run.stderr)
        assert "skipping" in run.stdout, (name, run.stdout)


def test_the_scripts_parse_their_arguments_inside_the_container(jobs_image: str, tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    home.chmod(0o777)
    run = _run(jobs_image, "/opt/herdr-jobs/pipelines-sync.sh", "bogus", home=home)
    assert run.returncode == 2 and "usage:" in run.stderr
    run = _run(jobs_image, "/opt/herdr-jobs/collab-sync.sh", "bogus", home=home)
    # collab-sync reads its slice config before dispatching: an undeployed home fails with the deploy hint, not a crash
    assert run.returncode != 0 and "run deploy.sh" in run.stderr, run.stdout + run.stderr
    run = _run(jobs_image, "/opt/herdr-jobs/certs-sync.sh", "bogus", home=home)
    assert run.returncode != 0, run.stdout + run.stderr


def test_pipelines_sync_runs_against_a_local_bare_repository_inside_the_container(jobs_image: str, tmp_path: Path) -> None:
    from tests.test_pipelines_sync import _definition, _git

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "w"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.test")
    _git(work, "config", "user.name", "t")
    _git(work, "checkout", "-q", "-b", "main")
    (work / "deploy/pipelines").mkdir(parents=True)
    (work / "deploy/pipelines/a-x.yaml").write_text(yaml.safe_dump(_definition("a-x")))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "x")
    _git(work, "push", "-q", "origin", "HEAD:main")
    home = tmp_path / "home"
    for d in ("pipelines", "pipelines-work", "clone.git"):
        (home / d).mkdir(parents=True)
    for p in (home, *home.iterdir()):
        p.chmod(0o777)
    run = _run(
        jobs_image, "/opt/herdr-jobs/pipelines-sync.sh", "once", "--remote", "file:///origin.git", "--dir", f"{home}/pipelines",
        "--clone", f"{home}/clone.git", "--work-dir", f"{home}/pipelines-work", "--validator", "/opt/herdr-jobs/deployment_definitions.py",
        home=home, extra=("-v", f"{origin}:/origin.git:ro"),
    )  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
    assert sorted(p.name for p in (home / "pipelines").iterdir()) == ["a-x.yaml"]
    assert (home / "pipelines/a-x.yaml").stat().st_uid == os.getuid()


def test_no_rakazo_option_remains_in_the_collab_sync_job_path() -> None:
    for path in (CP / "collab-sync.sh", CP / "jobs/collab-sync-job.sh"):
        assert "rakazo" not in path.read_text(encoding="utf-8").lower(), path


_WRITE_LEDGER = (
    "import importlib.util as u, os, sys; s = u.spec_from_file_location('p', '/opt/herdr-jobs/collab-provision.py'); "
    "m = u.module_from_spec(s); s.loader.exec_module(m); "
    "m._write_row(os.path.expanduser('~/.local/share/herdr-engineering/collab-provision/ledger.jsonl'), {'invite_id': 'x', 'result': 'added'})"
)


def test_the_provisioner_can_write_its_ledger_only_through_the_mounted_directory(jobs_image: str, tmp_path: Path) -> None:
    home = "/home/jobs-test"
    ledger_dir = tmp_path / "collab-provision"
    ledger_dir.mkdir(mode=0o700)
    # the compose file mounts this very path (host path == container path) read-write
    mount = f"{home}/.local/share/herdr-engineering/collab-provision"
    assert any(_dst(v).replace(HOME_VAR, "~") == "~/.local/share/herdr-engineering/collab-provision" and not v.endswith(":ro") for v in _vols())
    bare = _run(jobs_image, "bash", "-c", f'{NSS_STEP}; python3 -c "{_WRITE_LEDGER}"', extra=("-e", f"HOME={home}"))
    assert bare.returncode != 0, "a read-only root cannot hold the ledger: that was the bug"
    ok = _run(jobs_image, "bash", "-c", f'{NSS_STEP}; python3 -c "{_WRITE_LEDGER}"', extra=("-e", f"HOME={home}", "-v", f"{ledger_dir}:{mount}"))
    assert ok.returncode == 0, ok.stderr
    assert '"invite_id": "x"' in (ledger_dir / "ledger.jsonl").read_text()


def test_ssh_in_the_container_never_binds_a_control_socket_whatever_the_host_config_says(jobs_image: str, tmp_path: Path) -> None:
    """The operator's `Host *` ControlMaster auto + ControlPath into a directory the container lacks must not bite, on any hop."""
    home = "/home/jobs-test"
    cfg = tmp_path / "config"
    cfg.write_text(
        "Host *\n  ControlMaster auto\n  ControlPath ~/.ssh/controlmasters/%r@%h-%p\n  ControlPersist 30m\n  LogLevel DEBUG1\n"
        "Host target\n  HostName 127.0.0.1\n  Port 1\n  ProxyJump jump\nHost jump\n  HostName 127.0.0.1\n  Port 2\n  User jj\n"
    )
    cfg.chmod(0o600)
    extra = ("-e", f"HOME={home}", "-v", f"{cfg}:{home}/.ssh/config:ro")
    # the script's own forced-config text (its heredoc), evaluated in the container
    make = "SSH_CFG=/tmp/forced; eval \"$(sed -n '/<<CFG$/,/^CFG$/p' /opt/herdr-jobs/pipelines-sync.sh)\""
    plain = _run(jobs_image, "bash", "-c", f"{NSS_STEP}; ssh -G jump", extra=extra)
    assert plain.returncode == 0, plain.stderr
    assert "controlmaster auto" in plain.stdout and f"controlpath {home}/.ssh/controlmasters/" in plain.stdout, "the config does bite plain ssh"
    for host in ("jump", "github.com"):
        forced = _run(jobs_image, "bash", "-c", f"{NSS_STEP}; {make}; ssh -F /tmp/forced -G {host}", extra=extra)
        assert forced.returncode == 0, forced.stderr
        assert "controlmaster false" in forced.stdout and "controlpersist no" in forced.stdout, forced.stdout
        assert not any(ln.startswith("controlpath ") for ln in forced.stdout.splitlines()), "ControlPath=none: no socket path"
        known = next(ln for ln in forced.stdout.splitlines() if ln.startswith("userknownhostsfile "))
        assert f"{home}/.ssh/known_hosts" in known, known
        strict = next(ln.split()[1] for ln in forced.stdout.splitlines() if ln.startswith("stricthostkeychecking "))
        assert strict not in ("false", "no", "accept-new", "off"), strict
    jump = _run(jobs_image, "bash", "-c", f"{NSS_STEP}; {make}; ssh -F /tmp/forced -G jump", extra=extra).stdout
    assert "user jj" in jump and "port 2" in jump, "the user's own config stays effective through the Include"
    # the real script, a real ssh and a ProxyJump to a closed port: the jump hop gets the forced -F config and binds nothing
    work = tmp_path / "w"
    for d in ("pipelines", "work", "clone.git"):
        (work / d).mkdir(parents=True)
    for p in (work, *work.iterdir()):
        p.chmod(0o777)
    run = _run(
        jobs_image, "bash", "-c",
        f"{NSS_STEP}; /opt/herdr-jobs/pipelines-sync.sh once --remote ssh://git@target/x.git --dir {work}/pipelines --clone {work}/clone.git "
        f"--work-dir {work}/work --validator /opt/herdr-jobs/deployment_definitions.py",
        extra=(*extra, "-v", f"{work}:{work}"),
    )  # fmt: skip
    out = run.stdout + run.stderr
    assert run.returncode != 0
    assert re.search(r"Executing proxy command: exec ssh -F /tmp/pipelines-sync-ssh\.\w+/config ", out), out
    assert "unix_listener" not in out and "cannot bind" not in out, out


def test_ssh_accepts_a_read_only_config_mounted_from_the_host(jobs_image: str, tmp_path: Path) -> None:
    home = "/home/jobs-test"
    cfg = tmp_path / "config"
    cfg.write_text("Host pipelines-test\n  HostName git.example.test\n  User git\n")
    cfg.chmod(0o600)
    run = _run(jobs_image, "bash", "-c", f"{NSS_STEP}; ssh -G pipelines-test",
               extra=("-e", f"HOME={home}", "-v", f"{cfg}:{home}/.ssh/config:ro"))  # fmt: skip
    assert run.returncode == 0, run.stderr
    assert "hostname git.example.test" in run.stdout, "ssh read the mounted config (its owner and mode checks passed)"


# ---------------------------------------- the relay's host timer stays while the container cannot relay


def test_an_unreachable_control_plane_keeps_the_relay_timer(tmp_path: Path) -> None:
    # key file and ssh key present, so only the reachability probe decides; the docker shim answers 000 to curl, so the probe fails
    key = tmp_path / ".config/herdr-engineering/ci-report-relay.env"
    key.parent.mkdir(parents=True)
    key.write_text("HERDR_ENGINEERING_API_KEY=placeholder-for-test\n")
    run, calls = _timer_fn(tmp_path, ALL_JOBS, enabled=("herdr-ci-report-relay.timer",))
    assert run.returncode == 0, run.stderr
    assert "cannot reach http://dev.lan" in run.stderr
    assert not any("herdr-ci-report-relay.timer" in c for c in calls)


def test_a_kept_relay_timer_that_is_disabled_is_left_disabled(tmp_path: Path) -> None:
    # no stamp: the operator left it off (e.g. no key on this host), so a failed check does not enable it
    run, calls = _timer_fn(tmp_path, ALL_JOBS, enabled=())
    assert run.returncode == 0, run.stderr
    assert not any("herdr-ci-report-relay.timer" in c for c in calls)
    assert "systemctl --user enable --now herdr-ci-report-relay.timer" in run.stderr, "the warning says how, if it is wanted"


def test_a_kept_relay_timer_that_is_enabled_is_left_alone(tmp_path: Path) -> None:
    run, calls = _timer_fn(tmp_path, ALL_JOBS, enabled=("herdr-ci-report-relay.timer",))
    assert run.returncode == 0, run.stderr
    assert not any("herdr-ci-report-relay" in c for c in calls)


STAMP = ".local/state/herdr-jobs/retired-timers/herdr-ci-report-relay.timer"


def _manual_hint(tmp_path: Path, *, stamped: bool) -> subprocess.CompletedProcess:
    """deploy.sh's own ci_relay_manual_hint (extracted verbatim) with HOME at tmp_path."""
    deploy = (CP / "deploy.sh").read_text(encoding="utf-8")
    pieces = [re.search(rf"^{name}\(\) \{{.*?^\}}\n", deploy, re.M | re.S).group(0) for name in ("retired_by_deploy", "ci_relay_manual_hint")]
    if stamped:
        (tmp_path / STAMP).parent.mkdir(parents=True)
        (tmp_path / STAMP).write_text("")
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + "".join(pieces) + "ci_relay_manual_hint\n"],
                          env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, text=True, timeout=30)


def test_the_manual_rollback_hint_names_the_relay_timer_recipe_when_a_deploy_disabled_it(tmp_path: Path) -> None:
    run = _manual_hint(tmp_path, stamped=True)
    assert run.returncode == 0, run.stderr
    assert "systemctl --user enable --now herdr-ci-report-relay.timer" in run.stderr
    assert "retired-timers/herdr-ci-report-relay.timer" in run.stderr


def test_the_manual_rollback_hint_is_silent_without_a_stamp(tmp_path: Path) -> None:
    run = _manual_hint(tmp_path, stamped=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout == "" and run.stderr == ""


def test_a_rollback_re_enables_the_relay_timer_only_if_a_deploy_disabled_it(tmp_path: Path) -> None:
    (tmp_path / STAMP).parent.mkdir(parents=True)
    (tmp_path / STAMP).write_text("")
    run, calls = _timer_fn(tmp_path, OLD_JOBS, enabled=(), rollback=True)
    assert run.returncode == 0, run.stderr
    assert "systemctl --user enable --now herdr-ci-report-relay.timer" in calls
    assert not (tmp_path / STAMP).exists(), "forgotten once the timer runs again"


def test_a_rollback_leaves_a_relay_timer_the_operator_left_off(tmp_path: Path) -> None:
    run, calls = _timer_fn(tmp_path, OLD_JOBS, enabled=(), rollback=True)
    assert run.returncode == 0, run.stderr
    assert not any("herdr-ci-report-relay.timer" in c for c in calls)
    assert "left herdr-ci-report-relay.timer off" in run.stdout
    for job in ("fabric-certs", "collab-sync"):   # the other jobs' timers still come back
        assert f"systemctl --user enable --now herdr-{job}.timer" in calls
