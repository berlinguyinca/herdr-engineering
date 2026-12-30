"""Private fallback at the adapter and schema boundaries."""

import json
import subprocess

from tests.control_plane.test_agent_ops_adapters import ADAPTERS


def test_retired_visibility_cannot_be_requested_by_env_or_direct_adapter():
    script = """
    import {buildEnvelope,configFromEnv} from './core.js';
    const cfg=configFromEnv({HERDR_AGENT_OPS:"1", HERDR_AGENT_OPS_URL:"http://localhost",
                             HERDR_AGENT_OPS_SCOPE:"mission"});
    const event=buildEnvelope({source:"pi", type:"model.selected",key:"one",scope:"mission"});
    console.log(JSON.stringify([cfg.scope,event.visibility_scope]));
    """
    result = subprocess.check_output(["node", "--input-type=module", "-e", script], cwd=ADAPTERS)
    assert json.loads(result) == ["private", "private"]
    schema = json.loads((ADAPTERS.parents[1] / "schemas/agent-ops-event.schema.json").read_text())
    assert "mission" not in schema["properties"]["visibility_scope"]["enum"]
