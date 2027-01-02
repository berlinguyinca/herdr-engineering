"""Woodpecker must run a complete, branch-aware report for the native gateway."""

import configparser
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_native_gateway_coverage_is_required():
    config = configparser.ConfigParser()
    assert config.read(ROOT / ".coveragerc-terminal-gateway")
    names = set(config["run"]["include"].split())
    assert len(names) >= 27 and config["run"].getboolean("branch")
    assert config["run"]["patch"] == "subprocess"
    assert all((ROOT / name.removeprefix("*/")).is_file() for name in names)
    shell = (ROOT / "scripts/ci/module-gates.sh").read_text()
    assert "check-terminal-gateway-coverage.py" in shell
    assert "--cov-config=" in shell and ".coveragerc-terminal-gateway" in shell
    subprocess.run(["bash", "-n", ROOT / "scripts/ci/module-gates.sh"], check=True)
