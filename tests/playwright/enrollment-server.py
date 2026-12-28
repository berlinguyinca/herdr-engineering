"""A real, local, disposable control plane with one pinned and one discovered gateway."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from herdr_engineering.control_plane.api import ControlPlaneServer  # noqa: E402
from herdr_engineering.control_plane.repo import ControlPlaneRepo  # noqa: E402
from herdr_engineering.fleet_config import FleetConfigStore  # noqa: E402
from scripts.app_enrollment_discovery import publish  # noqa: E402

with tempfile.TemporaryDirectory() as folder:
    config = Path(folder) / "fleet.yaml"
    config.write_text("""version: 1
hosts: {}
sections:
  control_plane:
    roles: [control-plane]
    values:
      terminal_gateways:
        Laptop: https://laptop.example:443
""")
    config.chmod(0o600)
    inventory = Path(folder) / "enrollment"
    publish(inventory, {"Desktop": "http://desktop.example.ts.net:29990"})
    repo = ControlPlaneRepo()
    repo.upsert_session(
        "agent",
        host_id="desktop",
        workspace_id="w1",
        workspace_name="Release desk",
        agent_role="Codex",
        status="working",
        cwd="/work/project",
    )
    ControlPlaneServer(
        repo,
        host="127.0.0.1",
        port=18768,
        enrollment_dir=inventory,
        fleet_config=FleetConfigStore(config),
    ).serve()
