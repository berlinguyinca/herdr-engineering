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
        assert "${HOME}/.config/herdr-engineering/fabric-gateway:/run/fabric:ro" in service["volumes"]
