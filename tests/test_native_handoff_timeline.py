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


def test_pi_paths_match_current_overview_and_kept_successor(tmp_path: Path):
    from herdr_engineering.terminal_gateway_sessions import _session_key

    path = tmp_path / "events.jsonl"
    rows = [
        {
            "chain_id": "one",
            "event": "handoff.triggered",
            "at": "2026-10-01T04:00:00Z",
            "harness": "pi",
            "session_id": "/a.jsonl",
        },
        {
            "chain_id": "one",
            "event": "handoff.stuck",
            "at": "2026-10-01T04:00:01Z",
            "harness": "pi",
            "reason": "source_not_closed_successor_live",
            "successor_session_id": "/b.jsonl",
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows))
    [item] = history(path)
    assert item["source"] == _session_key(
        {"agent": "pi", "agent_session": {"kind": "path", "value": "/a.jsonl"}}
    )
    assert item["destination"] == _session_key(
        {"agent": "pi", "agent_session": {"kind": "path", "value": "/b.jsonl"}}
    )
    assert item["status"] == "stuck"


def test_controller_uuid_binds_only_one_live_pi_record(tmp_path: Path):
    from herdr_engineering.native_handoff_timeline import link_current
    from herdr_engineering.terminal_gateway_sessions import _session_key

    sid = "ab047acd-e320-4cbd-8f17-1420e0303fe5"
    pane = {"agent": "pi", "agent_session": {"kind": "path", "value": f"/records/run_{sid}.jsonl"}}
    path = tmp_path / "events.jsonl"
    path.write_text(
        json.dumps(
            {
                "chain_id": "chain",
                "event": "handoff.triggered",
                "session_id": sid,
                "at": "2026-10-01T04:00:00Z",
                "harness": "pi",
            }
        )
    )
    rows = history(path)
    assert link_current(rows, [pane])[0]["source"] == _session_key(pane)
    assert link_current(rows, [pane, pane]) == rows
    assert sid not in json.dumps(link_current(rows, [pane]))


def test_pi_closed_middle_session_links_path_to_later_trigger(tmp_path: Path):
    sid = "85483814-5d16-408e-a675-873bbdbec770"
    path = tmp_path / "events.jsonl"
    source = dict(harness="pi", session_id="earlier", chain_id="1", at="2026-11-01T00:00:00Z")
    lines = [
        dict(source, event="handoff.triggered"),
        dict(source, event="handoff.succeeded", successor_session_id=f"/home/pi/time_{sid}.jsonl"),
        dict(source, event="handoff.triggered", chain_id="2", session_id=sid),
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines))
    [first, second] = history(path)
    assert first["destination"] and first["destination"] == second["source"]
