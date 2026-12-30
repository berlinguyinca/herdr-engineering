"""Only provider-confirmed history for the selected checkout and agent."""

import json

import pytest

from herdr_engineering.native_review_records import enrich
from herdr_engineering.terminal_gateway import GatewayConfigError, parse_config


def settings(tmp_path):
    path = tmp_path / "sessions.json"
    snapshot = {
        "branch": "feat/test",
        "session_key": "original",
        "revision": "r1",
        "changes": "diff --git a/One.txt b/One.txt\n+line",
    }
    folder = tmp_path / "repo"
    folder.mkdir()
    data = {
        "owner": "reader",
        "sessions": [
            {
                "project_id": "garden",
                "milestone_id": "m1",
                "session_id": "s1",
                "session_key": "original",
                "branch": "feat/test",
                "checkout": str(folder),
                "revision": "r1",
                "private": "forbidden",
                "checkpoints": [
                    {
                        "id": "prior",
                        "message": "Plant",
                        "diff": "same\n+herbs",
                        "private": "forbidden",
                    }
                ],
                "pull_request": {
                    "status": "draft",
                    "changes": "diff",
                    "comments": ["Check tests"],
                    "private": "forbidden",
                },
            }
        ],
    }
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return path, folder, snapshot, data


def test_checkpoints_and_review_are_scoped_and_projected(tmp_path):
    path, folder, snapshot, data = settings(tmp_path)
    row = enrich(snapshot, path, "reader", folder)
    assert (
        row["project_id"] == "garden" and row["milestone_id"] == "m1" and row["session_id"] == "s1"
    )
    assert row["checkpoints"][0]["diff"] == "same\n+herbs"
    assert row["pull_request"]["comments"] == ["Check tests"]
    assert row["commit_message"] and row["title"] and row["description"]
    assert "forbidden" not in json.dumps(row) and str(folder) not in json.dumps(row)
    assert "checkpoints" not in snapshot
    for other in [
        dict(snapshot, branch="other"),
        dict(snapshot, session_key="other"),
        dict(snapshot, revision="r2"),
    ]:
        assert "checkpoints" not in enrich(other, path, "reader", folder)
    assert "checkpoints" not in enrich(snapshot, path, "reader", folder.parent)
    assert "checkpoints" not in enrich(snapshot, path, "different", folder)
    path.chmod(0o644)
    assert "pull_request" not in enrich(snapshot, path, "reader", folder)


def test_malformed_duplicate_or_untrusted_data_stays_unavailable(tmp_path):
    path, folder, snapshot, data = settings(tmp_path)
    item = data["sessions"][0]
    for rows in [
        [item, item],
        [dict(item, checkpoints=item["checkpoints"] * 2)],
        [dict(item, session_id="")],
        [dict(item, pull_request={"comments": ["incomplete"]})],
    ]:
        path.write_text(json.dumps(dict(data, sessions=rows)))
        result = enrich(snapshot, path, "reader", folder)
        assert "checkpoints" not in result and "pull_request" not in result
    path.write_text(json.dumps(data))
    alias = tmp_path / "link"
    alias.symlink_to(path)
    assert "pull_request" not in enrich(snapshot, alias, "reader", folder)
    assert enrich(snapshot, None, "reader", folder)["changes"] == snapshot["changes"]


def test_config_requires_checkout_roots_and_private_metadata_location(tmp_path):
    path, folder, _, _ = settings(tmp_path)
    cfg = dict(
        bind="100.64.0.8", users=["reader"], review_roots=[str(folder)], review_records=str(path)
    )
    assert parse_config(cfg, state_dir=tmp_path).review_records == path
    for bad in (
        dict(cfg, review_roots=[]),
        dict(cfg, review_records="relative"),
        dict(cfg, review_records=str(folder / "in-repo.json")),
    ):
        with pytest.raises(GatewayConfigError):
            parse_config(bad, state_dir=tmp_path)
