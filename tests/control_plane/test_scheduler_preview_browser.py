"""Run a placement preview through the mounted dashboard and local server."""

import os
import subprocess
from pathlib import Path

import pytest

from tests.control_plane.test_decision_routes import database, decisions  # noqa: F401


def test_real_scheduler_preview(decisions):  # noqa: F811
    if not Path("node_modules/.bin/playwright").exists():
        pytest.skip("requires installed Playwright")
    server, _, _, _ = decisions
    server.repo.upsert_host(
        "preview",
        "preview",
        "127.0.0.1",
        host_uid="preview-host",
        aliases=["preview"],
        platform="linux",
        scheduler_owned=True,
        scheduler_trusted=True,
        scheduler_policy={"mode": "automatic", "revision": 1},
        scheduler_capacity={"total_cpu": 16, "total_memory_gib": 64, "total_disk_gib": 100},
    )
    server.repo.record_telemetry("preview", {"freshness_seconds": 1, "sequence": 1})
    key = next(k for k, v in server._keys.items() if v == "operator")
    subprocess.run(
        ["npx", "--no-install", "playwright", "test", "--config", "playwright.preview.config.ts"],
        env={
            **os.environ,
            "PREVIEW_TEST_URL": f"http://127.0.0.1:{server.port}",
            "PREVIEW_TEST_KEY": key,
        },
        check=True,
        timeout=60,
    )
    assert server.scheduler.overview()["history"] == []
    assert server.scheduler.overview()["queue"] == []
