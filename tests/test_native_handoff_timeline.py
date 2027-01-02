import json
from pathlib import Path

from herdr_engineering.native_handoff_timeline import history


def test_linked_success_and_unfinished_preserve_no_private_identifiers(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    common = dict(
        chain_id="private-chain",
        session_id="private-source",
        pane_id="p",
        harness="claude",
        reason="private details",
        successor_session_id=None,
    )
    events = [
        dict(common, event="handoff.triggered", at="2026-12-01T00:00:00Z"),
        dict(
            common,
            event="handoff.succeeded",
            at="2026-12-01T00:00:14Z",
            successor_session_id="second",
        ),
        dict(common, event="handoff.released", at="2026-12-01T00:00:20Z"),
        dict(
            common,
            chain_id="another",
            session_id="second",
            event="handoff.triggered",
            at="2026-12-01T00:00:21Z",
        ),
    ]
    path.write_text("\n".join(json.dumps(a) for a in events) + "\n")
    rows = history(path)
    assert len(rows) == 2
    assert rows[0]["duration"] == 14
    assert rows[0]["destination"] == rows[1]["source"]
    assert rows[1]["duration"] is None
    assert "private" not in json.dumps(rows)
    assert "second" not in json.dumps(rows)


def test_absent_and_malformed_records(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    assert history(path) == []
    path.write_text("null\nthis is incomplete")
    assert history(path) == []


def test_control_history_is_opt_in_and_not_forwarded(tmp_path: Path):
    import pytest

    from herdr_engineering.terminal_gateway import GatewayConfigError, parse_config

    config = {"bind": "100.64.0.1", "users": ["demo@example.org"]}
    assert not parse_config(config, state_dir=tmp_path).native_handoff_history
    assert parse_config(
        dict(config, native_handoff_history=True), state_dir=tmp_path
    ).native_handoff_history
    with pytest.raises(GatewayConfigError):
        parse_config(
            dict(config, native_handoff_history=True, ssh_host="remote"), state_dir=tmp_path
        )


def test_late_successor_identification_preserves_first_duration(tmp_path: Path):
    common = dict(chain_id="source", session_id="one", pane_id="pane", harness="codex")
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                dict(
                    common,
                    event=event,
                    at=f"2026-09-12T00:00:{second:02d}Z",
                    successor_session_id=target,
                )
            )
            for second, event, target in [
                (1, "handoff.triggered", None),
                (4, "handoff.succeeded", None),
                (8, "handoff.succeeded", "two"),
            ]
        )
        + "\n"
    )
    [row] = history(path)
    assert row["duration"] == 3
    assert row["destination"]
