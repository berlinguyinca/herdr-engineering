"""Production gateway command and both token consumers must stay aligned."""

from pathlib import Path

import yaml


def test_production_gateway_requires_a_token():
    path = Path(__file__).resolve().parents[1] / "deploy/control-plane/compose.yaml"
    services = yaml.safe_load(path.read_text())["services"]
    assert "--allow-open" not in services["fabric-gateway"]["command"]
    for name in ("fabric-gateway", "herdr-web"):
        service = services[name]
        assert service["environment"]["HERDR_ENGINEERING_FABRIC_TOKEN_FILE"] == "/run/fabric/token"
        assert (
            "${HOME}/.config/herdr-engineering/fabric-gateway:/run/fabric:ro" in service["volumes"]
        )


def test_preflight_requires_private_nonempty_token(tmp_path):
    import os
    import subprocess

    root = Path(__file__).resolve().parents[1]
    folder = tmp_path / ".config/herdr-engineering/fabric-gateway"
    folder.mkdir(mode=0o700, parents=True)
    for path in ("deploy/control-plane/deploy.sh", "scripts/fabric-stack.sh"):
        text = (root / path).read_text()
        body = (
            text[text.index("check_fabric_token_dir() {") :].split("\n}", 1)[0]
            + "\n}\ncheck_fabric_token_dir"
        )
        if "deploy_stat() {" in text:
            body = text[text.index("deploy_stat() {") :].split("\n}", 1)[0] + "\n}\n" + body
        for value, mode, want in [
            (b"\xff", 0o600, 1),
            (b"private\nline", 0o600, 1),
            (b"private\rline", 0o600, 1),
            (b"private\n", 0o600, 0),
            (b"", 0o600, 1),
            (b"   ", 0o600, 1),
            (b"x" * 65536, 0o600, 1),
            (b"x" * 4096, 0o600, 0),
            (b"private", 0o644, 1),
            (b"private", 0o600, 0),
        ]:
            token = folder / "token"
            token.write_bytes(value)
            token.chmod(mode)
            result = subprocess.run(
                ["bash", "-c", body], env={**os.environ, "HOME": str(tmp_path)}, capture_output=True
            )
            assert result.returncode == want
            assert b"private" not in result.stdout + result.stderr
