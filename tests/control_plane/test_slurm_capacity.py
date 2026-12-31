"""Read-only cluster capacity: a recorded sinfo answer, live API and private PostgreSQL."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from herdr_engineering.control_plane import slurm_capacity as sc
from herdr_engineering.control_plane import slurm_placement as sp
from tests.control_plane.test_cluster_reservations import POLICY
from tests.control_plane.test_cluster_reservations import api as limits
from tests.control_plane.test_decision_routes import database, decisions  # noqa: F401

FIXTURE = Path(__file__).parent.parent / "fixtures/slurm/whiteale-sinfo-nodes.txt"
CLUSTERS = sp.slurm_config(
    [
        {
            "id": "compute",
            "label": "Compute",
            "login_host": "login.example",
            "assistant_use": True,
            "partitions": {"low": {}},
        }
    ]
)


@pytest.fixture
def capture(tmp_path):
    """The recorded cluster answer on disk. Deleting it is the unreachable cluster."""
    path = tmp_path / "sinfo"
    path.write_text(FIXTURE.read_text())
    return path


def test_a_node_shared_by_partitions_counts_once():
    seen = sc.observe(FIXTURE.read_text())
    assert seen["nodes"] == {"usable": 2, "planned": 0, "total": 8}
    assert seen["free"] == {"cpus": 32, "memory_mib": 295898, "gpus": 0}
    parts = {part["name"]: part for part in seen["partitions"]}
    assert parts["low"]["free"]["cpus"] == 32 and parts["bigmem"]["free"]["cpus"] == 12
    assert seen["skipped_rows"] == 0 and seen["gpus_unconfirmed"] == 0


def test_full_cluster_is_zero_but_unreadable_output_is_an_error():
    full = sc.observe("p|up|n1|allocated|4/0/0/4|10|1000|(null)")
    assert full["free"] == {"cpus": 0, "memory_mib": 0, "gpus": 0}
    for text in ("", "slurm_load_partitions: Unable to contact slurm controller", "a|b|c"):
        with pytest.raises(ValueError):
            sc.observe(text)


def test_doubtful_rows_never_add_capacity():
    seen = sc.observe(
        "\n".join(
            (
                "p|up|n1|idle|0/4/0/4|900|1000|gpu:a100:2",
                "p|up|n2|mixed|2/2/0/4|900|1000|gpu:a100:3",
                "p|up|n3|idle*|0/4/0/4|900|1000|(null)",
                "p|up|n4|idle|0/400/0/4|900|1000|(null)",
                "p|up|n5|idle|0/4/0/4|N/A|1000|(null)",
                "off|down|n6|idle|0/4/0/4|900|1000|(null)",
            )
        )
    )
    assert seen["free"] == {"cpus": 6, "memory_mib": 1800, "gpus": 2}
    assert seen["gpus_unconfirmed"] == 3
    assert seen["skipped_rows"] == 2
    assert seen["nodes"] == {"usable": 2, "planned": 0, "total": 4}


def test_capacity_nobody_could_confirm_is_not_a_zero():
    doubtful = "p|up|n1|idle|0/4/0/4|N/A|1000|(null)"
    for text in (doubtful, doubtful + "\nq|up|n2|down*|0/0/4/4|N/A|1000|(null)"):
        with pytest.raises(ValueError):
            sc.observe(text)
    # A login banner is not a node, so a full cluster behind one is still a real zero.
    full = sc.observe("Welcome\np|up|n1|allocated|4/0/0/4|10|1000|(null)")
    assert full["free"]["cpus"] == 0 and full["skipped_rows"] == 1
    parts = sc.observe(doubtful + "\nq|up|n2|idle|0/4/0/4|9|1000|(null)")["partitions"]
    assert parts[0]["free"] is None and parts[0]["skipped_rows"] == 1
    assert parts[1]["free"]["cpus"] == 4 and parts[1]["skipped_rows"] == 0


def test_planned_nodes_and_every_gpu_type_count():
    seen = sc.observe(
        "p|up|n1|mixed-|10/14/0/24|37206|57000|(null)\n"
        "p|up|n2|idle|0/4/0/4|900|1000|gpu:a100:2(S:0-1),gpu:v100:1"
    )
    assert seen["free"] == {"cpus": 18, "memory_mib": 38106, "gpus": 3}
    assert seen["nodes"] == {"usable": 2, "planned": 1, "total": 2}


@pytest.mark.parametrize("state", ["idle-", "planned"])
def test_an_idle_node_planned_for_a_job_is_free_capacity(state):
    # Slurm has both spellings: the suffix and the PLANNED state of its own.
    seen = sc.observe(f"p|up|n1|{state}|0/4/0/4|900|1000|(null)")
    assert seen["free"] == {"cpus": 4, "memory_mib": 900, "gpus": 0}
    assert seen["nodes"] == {"usable": 1, "planned": 1, "total": 1}


def test_a_planned_node_that_does_not_respond_is_not_free():
    seen = sc.observe("p|up|n1|planned*|0/4/0/4|900|1000|(null)")
    assert seen["free"]["cpus"] == 0 and seen["nodes"]["usable"] == 0


def test_failed_refresh_is_stale_then_unavailable(capture):
    now = [datetime(2026, 12, 30, tzinfo=UTC)]
    reader = sc.CapacityReader(CLUSTERS, runner=lambda _: capture.read_text(), clock=lambda: now[0])
    [first] = reader.read()
    assert first["status"] == "fresh" and first["observation"]["free"]["cpus"] == 32
    assert "login.example" not in json.dumps(first)
    capture.unlink()
    assert reader.read() == [first]  # within the cache time the cluster is not asked again
    now[0] += timedelta(minutes=2)
    [second] = reader.read()
    assert second["status"] == "stale" and second["observation"] == first["observation"]
    assert second["observed_at"] == first["observed_at"]
    now[0] += timedelta(minutes=20)
    [third] = reader.read()
    assert third["status"] == "unavailable" and third["observation"] is None
    assert third["observed_at"] == first["observed_at"]


def test_holds_of_a_cluster_removed_from_the_policy_stay_visible():
    held = {"jobs": 2, "cpus": 3, "gpus": 0, "memory_mib": 2048}
    saved = {
        "policy": {"global_jobs": 5, "clusters": {}},
        "usage": {"compute": held, "removed": held},
    }
    read = {"alias": "compute", "label": "Compute", "status": "fresh"}
    read |= {"observed_at": None, "observation": None}
    report = sc.combine([read], saved, datetime(2026, 12, 30, tzinfo=UTC))
    assert report["global_jobs"] == {"limit": 5, "held": 4}
    assert [row["alias"] for row in report["clusters"]] == ["compute", "removed"]
    assert report["clusters"][1]["status"] == "not_configured"
    for row in report["clusters"]:
        assert row["reservation"] is None and row["unreserved_holds"] == held


def get(server, role="viewer", suffix=""):
    key = next((k for k, v in server._keys.items() if v == role), None)
    request = Request(
        f"http://127.0.0.1:{server.port}/api/v1/scheduler/capacity/report{suffix}",
        headers={"X-API-Key": key} if key else {},
    )
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, None


def test_report_joins_observed_capacity_with_the_reservation(decisions, capture):  # noqa: F811
    from herdr_engineering.control_plane import cluster_reservations as cr

    server, _, conn, run = decisions
    server.capacity_reader = sc.CapacityReader(CLUSTERS, runner=lambda _: capture.read_text())
    policy = {
        "global_jobs": 2,
        "clusters": {**POLICY["clusters"], "other": POLICY["clusters"]["compute"]},
    }
    limits(server, body={"expected_revision": 0, "policy": policy, "confirmed": True})
    run(cr.reserve(conn, "compute", "one", cpus=1, gpus=0, memory_mib=1024))
    status, found = get(server)
    assert status == 200 and found["global_jobs"] == {"limit": 2, "held": 1}
    compute, other = found["clusters"]
    assert compute["observation"]["free"]["cpus"] == 32 and compute["status"] == "fresh"
    assert compute["unreserved_holds"] is None  # these holds are inside the reservation
    assert compute["reservation"] == {
        "window": "always",
        "open": True,
        "limits": {"cpus": 4, "gpus": 1, "memory_mib": 8192},
        "held": {"jobs": 1, "cpus": 1, "gpus": 0, "memory_mib": 1024},
        "remaining": {"cpus": 3, "gpus": 1, "memory_mib": 7168},
    }
    assert other["status"] == "not_configured" and other["observation"] is None
    assert run(conn.fetchval("SELECT count(*) FROM console_cluster_hold")) == 1
    assert get(server, "anonymous")[0] in (401, 403)
    assert get(server, suffix="?host=x")[0] == 400
    run(conn.execute("ALTER TABLE console_capacity_policy RENAME TO unavailable"))
    status, found = get(server)
    assert status == 200 and found["reservations"] == "unavailable"
    assert found["global_jobs"] is None and found["clusters"][0]["reservation"] is None
    assert found["clusters"][0]["status"] == "fresh"
