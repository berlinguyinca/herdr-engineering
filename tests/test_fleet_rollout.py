"""Durable coordinator exercises real files and a deterministic wire fixture."""

import copy
import json

import pytest

SHA = "a" * 40


def test_rollout_commands_are_registered():
    from herdr_engineering.cli import _build_parser

    args = _build_parser().parse_args(["fleet", "rollout", "plan", "--pi-revision", SHA])
    assert args.rollout_command == "plan"


def _remote_argv(command):
    import shlex

    prefix = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" exec '
    assert command.startswith(prefix)
    return shlex.split(command[len(prefix) :])


class Wire:
    def __init__(self):
        self.offline = {"beast"}
        self.calls = []
        self.receipts = {}
        self.mutations = []
        self.progress = False
        self.corrupt = False
        self.rows = {h: self.row(h) for h in ("bender", "beast")}

    def row(self, host):
        return {
            "descriptor": {
                "instanceId": host + "-instance",
                "sessionId": host + "-conversation",
                "pid": 42,
            },
            "reachable": True,
            "reply": {
                "ok": True,
                "data": {
                    "runtime": {
                        "commit": "b" * 40,
                        "hostCommit": SHA,
                        "generation": 1,
                        "capabilities": [
                            "runtime.describe",
                            "runtime.prepare",
                            "runtime.reload",
                            "mission.resumeAfterMaintenance",
                        ],
                        "pending": False,
                    },
                    "missions": [
                        {
                            "id": "M1",
                            "status": "BLOCKED",
                            "revision": 2,
                            "resumptionGeneration": 0,
                            "operatorPaused": False,
                            "resumeEligible": True,
                            "lastMeaningfulProgressAt": None,
                        }
                    ],
                },
            },
        }

    def stage(self, revision, *, host, inventory):
        if host in self.offline:
            return {"ok": False, "error": "offline"}
        return {
            "ok": True,
            "revision": revision,
            "host": host,
            "sourceRoot": f"/home/alice/.local/share/herdr-engineering/pi/releases/{revision}",
        }

    def native(self, target):
        return [
            {
                "agent": "pi",
                "pane_id": "pane-1",
                "terminal_id": "terminal-1",
                "revision": 8,
                "state_change_seq": 3,
                "agent_session": {"value": target["host"] + "-conversation"},
                "session": "main",
            }
        ]

    def process_info(self, target, pane):
        # By default a pane runs a bare shell: a dead registration for it is a husk.
        return {"pane_id": pane, "foreground_processes": [{"pid": 77, "name": "zsh"}]}

    def sessions(self, target, root):
        if self.corrupt:
            return {"unexpected": "object"}
        row = copy.deepcopy(self.rows[target["host"]])
        if self.progress and row["reply"]["data"]["missions"]:
            row["reply"]["data"]["missions"][0]["lastMeaningfulProgressAt"] = "2026-10-17T22:00:00Z"
        return [row]

    def maintenance(self, target, root, instance, request):
        self.calls.append(copy.deepcopy(request))
        key = (target["host"], request["operationId"])
        if request["action"] == "status":
            return self.receipts[key]
        if key in self.receipts:
            return self.receipts[key]
        self.mutations.append(key)
        row = self.rows[target["host"]]
        assert instance == row["descriptor"]["instanceId"]
        if request["action"] == "reload":
            row["reply"]["data"]["runtime"]["commit"] = SHA
            row["reply"]["data"]["runtime"]["generation"] += 1
            row["descriptor"]["instanceId"] += "-new"
        receipt = {
            "operationId": request["operationId"],
            "action": request["action"],
            "status": "succeeded",
            "result": {"status": "ready" if request["action"] == "prepare" else "resumed"},
        }
        result = {"maintenance": receipt}
        self.receipts[key] = result
        return result


def setup_rollout(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore, create_rollout

    store = RolloutStore(tmp_path / "state")
    plan = create_rollout(
        store,
        SHA,
        [{"host": h, "sshTarget": h, "port": 22, "local": False} for h in ("bender", "beast")],
        inventory=tmp_path / "inventory.yml",
    )
    return store, plan


def apply(store, plan, wire):
    import subprocess

    from herdr_engineering.fleet_rollout import PiTransport, apply_rollout

    def runner(argv, **kwargs):
        # Exercise production command construction and JSON decoding at the subprocess seam.
        host = argv[-2]
        remote = _remote_argv(argv[-1])
        if remote[0] == "herdr":
            if "process-info" in remote:
                reply = {"result": {"process_info": wire.process_info({"host": host}, remote[-1])}}
            else:
                assert remote[-2:] == ["api", "snapshot"]
                reply = {"result": {"snapshot": {"agents": wire.native({"host": host})}}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")
        if remote[0] == "env":
            # The Host-equivalence probe is real git against a real release directory.
            return subprocess.run(remote, capture_output=True, text=True, timeout=30)
        assert remote[0] == "node"
        root = remote[1].removesuffix("/scripts/pi-engineering.ts")
        if remote[3] == "list":
            reply = wire.sessions({"host": host}, root)
        else:
            assert remote[3] == "maintenance"
            reply = wire.maintenance({"host": host}, root, remote[4], json.loads(remote[6]))
        return subprocess.CompletedProcess(
            argv,
            getattr(wire, "returncode", 0) if remote[3] == "maintenance" else 0,
            json.dumps(reply),
            "",
        )

    from unittest.mock import patch

    with patch(
        "herdr_engineering.fleet_rollout.inventory_targets",
        side_effect=lambda inventory, host: [plan["hosts"][host]["target"]],
    ):
        return apply_rollout(
            store,
            plan["id"],
            transport=PiTransport(runner=runner),
            stage=wire.stage,
        )


def test_two_hosts_offline_restart_and_progress(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    first = apply(store, plan, wire)
    assert first["status"] == "pending"
    assert first["hosts"]["beast"]["status"] == "pending"
    assert (
        first["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "awaiting_progress"
    )
    mutations = len(wire.mutations)
    from herdr_engineering.fleet_rollout import RolloutStore

    store = RolloutStore(store.root)
    apply(store, plan, wire)
    assert len(wire.mutations) == mutations
    wire.offline.clear()
    apply(store, plan, wire)
    wire.progress = True
    final = apply(store, plan, wire)
    assert final["status"] == "complete"
    assert final["revision"] == SHA
    assert len(wire.mutations) == len(set(wire.mutations))
    assert (store.root / (plan["id"] + ".json")).stat().st_mode & 0o777 == 0o600


def test_operator_pause_and_legacy_runtime_are_explicit(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.rows["bender"]["reply"]["data"]["missions"][0]["operatorPaused"] = True
    wire.rows["beast"]["reply"]["data"]["runtime"]["capabilities"] = []
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "complete"
    assert (
        result["hosts"]["beast"]["sessions"]["beast-conversation"]["status"] == "bootstrap_required"
    )
    assert all(r["action"] != "resume" for r in wire.calls)
    assert result["status"] != "complete"


@pytest.mark.parametrize("bad", ["main", "../release", "-oProxyCommand=oops", "a" * 39])
def test_invalid_release_never_creates_state(tmp_path, bad):
    from herdr_engineering.fleet_rollout import RolloutStore, create_rollout

    with pytest.raises(ValueError):
        create_rollout(
            RolloutStore(tmp_path / "state"), bad, [{"host": "box"}], inventory=tmp_path / "inv"
        )


def test_missing_native_coverage_and_corrupt_reply_never_complete(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.corrupt = True
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert not wire.mutations
    wire.corrupt = False
    wire.native = lambda target: [{"agent": "pi", "terminal_id": "t", "agent_session": None}]
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert not wire.mutations


def test_pid_replacement_and_ambiguous_conversation_fail_closed(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    apply(store, plan, wire)
    wire.rows["bender"]["descriptor"]["pid"] += 1
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert "identity" in result["hosts"]["bender"]["error"]


def test_status_is_read_only_and_plan_is_immutable(tmp_path):
    store, plan = setup_rollout(tmp_path)
    path = store.root / (plan["id"] + ".json")
    before = path.stat().st_mtime_ns
    assert store.read(plan["id"])["revision"] == SHA
    assert path.stat().st_mtime_ns == before
    altered = copy.deepcopy(plan)
    altered["revision"] = "b" * 40
    with pytest.raises(ValueError, match="immutable"):
        store.write(altered)
    assert json.loads(path.read_text())["revision"] == SHA


def test_ssh_transport_quotes_json_and_rejects_bad_targets(tmp_path):
    import subprocess

    from herdr_engineering.fleet_rollout import PiTransport

    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        remote = _remote_argv(argv[-1])
        assert remote[:3] == [
            "node",
            "/home/a b/releases/cli/scripts/pi-engineering.ts",
            "sessions",
        ]
        assert json.loads(remote[-1])["operationId"] == "op1"
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"ok": True, "data": {"maintenance": {"operationId": "op1"}}}), ""
        )

    transport = PiTransport(runner=runner)
    target = {"host": "box", "sshTarget": "alice@box", "port": 22, "local": False}
    reply = transport.maintenance(
        target, "/home/a b/releases/cli", "instance-1", {"operationId": "op1", "action": "status"}
    )
    assert reply["maintenance"]["operationId"] == "op1"
    assert calls[0][-2] == "alice@box"
    target["sshTarget"] = "-oProxyCommand=malicious"
    with pytest.raises(ValueError):
        transport.maintenance(target, "/tmp", "i", {"operationId": "op1"})
    assert len(calls) == 1


def test_uncertain_delivery_replays_same_receipt_after_controller_restart(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    lost = False

    def lose_reply(target, root, instance, request):
        nonlocal lost
        reply = original(target, root, instance, request)
        if request["action"] == "resume" and not lost:
            lost = True
            raise ConnectionError("reply lost after mutation")
        return reply

    wire.maintenance = lose_reply
    first = apply(store, plan, wire)
    assert first["hosts"]["bender"]["status"] == "pending"
    apply(store, plan, wire)
    resumes = [r for r in wire.calls if r["action"] == "resume"]
    assert len(resumes) == 2
    assert resumes[0] == resumes[1]
    assert len(wire.mutations) == 3


def test_expired_named_wait_does_not_remain_verified(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    mission = wire.rows["bender"]["reply"]["data"]["missions"][0]
    mission["namedWait"] = {"action": "probe", "nextActionAt": "2099-01-01T00:00:00Z"}
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "complete"
    mission["namedWait"]["nextActionAt"] = "2000-01-01T00:00:00Z"
    result = apply(store, plan, wire)
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_busy_prepare_retries_with_new_id_without_reloading(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    busy = True

    def prepare_busy(target, root, instance, request):
        if request["action"] == "prepare" and busy:
            return {
                "maintenance": {
                    "operationId": request["operationId"],
                    "action": "prepare",
                    "status": "skipped",
                    "result": {"status": "busy"},
                }
            }
        return original(target, root, instance, request)

    wire.maintenance = prepare_busy
    result = apply(store, plan, wire)
    assert not wire.mutations
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "pending"
    busy = False
    result = apply(store, plan, wire)
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_wrong_receipt_cannot_advance_session(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.maintenance = lambda *args: {
        "maintenance": {"operationId": "wrong", "action": "prepare", "status": "succeeded"}
    }
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"].get("prepared") is None


def test_reload_success_without_actual_activation_cannot_resume(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance

    def ineffective_reload(target, root, instance, request):
        reply = original(target, root, instance, request)
        if request["action"] == "reload":
            wire.rows[target["host"]]["reply"]["data"]["runtime"]["commit"] = "b" * 40
        return reply

    wire.maintenance = ineffective_reload
    result = apply(store, plan, wire)
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "activation_unverified"
    )
    assert all(r["action"] != "resume" for r in wire.calls)


def test_duplicate_live_identity_blocks_mutation(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.sessions
    wire.sessions = lambda *args: original(*args) * 2
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert not wire.mutations


def test_changed_mission_revision_does_not_replace_uncertain_resume(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    lost = False

    def interrupted(target, root, instance, request):
        nonlocal lost
        reply = original(target, root, instance, request)
        if request["action"] == "resume" and not lost:
            lost = True
            wire.rows[target["host"]]["reply"]["data"]["missions"][0]["revision"] += 1
            raise ConnectionError("lost reply")
        return reply

    wire.maintenance = interrupted
    apply(store, plan, wire)
    apply(store, plan, wire)
    resumes = [r for r in wire.calls if r["action"] == "resume"]
    assert len(resumes) == 2 and resumes[0] == resumes[1]


def test_private_state_rejects_symlink_and_concurrent_apply(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore

    store, plan = setup_rollout(tmp_path)
    with store.lock(), pytest.raises(BlockingIOError), store.lock():
        pass
    link = tmp_path / "link"
    link.symlink_to(store.root, target_is_directory=True)
    with pytest.raises(ValueError, match="private"):
        with RolloutStore(link).lock():
            pass


def test_progress_timestamp_regression_is_not_progress(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    mission = wire.rows["bender"]["reply"]["data"]["missions"][0]
    mission["lastMeaningfulProgressAt"] = "2026-10-17T22:00:00Z"
    apply(store, plan, wire)
    mission["lastMeaningfulProgressAt"] = "2026-10-17T21:00:00Z"
    result = apply(store, plan, wire)
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_old_stable_host_is_bootstrap_required_even_when_runtime_updated(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.rows["bender"]["reply"]["data"]["runtime"]["hostCommit"] = "b" * 40
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["loaded"]["commit"] == SHA
    assert state["status"] == "bootstrap_required"
    assert all(r["action"] != "resume" for r in wire.calls)


def test_one_stale_session_does_not_starve_other_sessions_on_host(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    second = wire.row("bender")
    second["descriptor"]["sessionId"] = "second-conversation"
    second["descriptor"]["instanceId"] = "second-instance"
    second["descriptor"]["pid"] = 43
    second["reply"]["data"]["runtime"]["commit"] = SHA
    second["reply"]["data"]["missions"] = []
    old_native = wire.native
    wire.native = lambda t: (
        old_native(t)
        + [
            {
                "agent": "pi",
                "terminal_id": "terminal-2",
                "agent_session": {"value": "second-conversation"},
            }
        ]
    )
    old_sessions = wire.sessions
    wire.sessions = lambda *a: old_sessions(*a) + [copy.deepcopy(second)]
    old_maintenance = wire.maintenance

    def maintenance(t, root, instance, req):
        if instance == "second-instance":
            return {
                "maintenance": {
                    "operationId": req["operationId"],
                    "action": req["action"],
                    "status": "succeeded",
                    "result": {"status": "ready"},
                }
            }
        return old_maintenance(t, root, instance, req)

    wire.maintenance = maintenance
    apply(store, plan, wire)
    wire.rows["bender"]["descriptor"]["pid"] = 99
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["sessions"]["second-conversation"]["status"] == "complete"
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "blocked"


def test_exit_one_failed_receipt_is_persisted_and_does_not_retry(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.returncode = 1

    def failed_prepare(target, root, instance, request):
        wire.calls.append(copy.deepcopy(request))
        return {
            "maintenance": {
                "operationId": request["operationId"],
                "action": request["action"],
                "status": "failed",
                "error": "cannot checkpoint active task",
            }
        }

    wire.maintenance = failed_prepare
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["operations"]["prepare"]["receipt"]["status"] == "failed"
    assert state["status"] == "blocked"
    apply(store, plan, wire)
    assert len(wire.calls) == 1


def test_unidentified_agent_does_not_block_identified_sibling(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    native = wire.native
    wire.native = lambda target: (
        [{"agent": "pi", "terminal_id": "unknown", "agent_session": None}] + native(target)
    )
    result = apply(store, plan, wire)
    host = result["hosts"]["bender"]
    assert host["sessions"]["bender-conversation"]["status"] == "awaiting_progress"
    assert host["status"] == "blocked"
    assert host["coverageErrors"][0]["terminalId"] == "unknown"
    assert "conversation" in host["coverageErrors"][0]["error"]


def test_complete_mission_is_preserved_without_progress_or_resume(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    mission = wire.rows["bender"]["reply"]["data"]["missions"][0]
    mission["status"] = "COMPLETE"
    mission["resumeEligible"] = False
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "complete"
    assert state["missions"]["M1"]["status"] == "preserved"
    assert not any(r["action"] == "resume" for r in wire.calls)


def test_skipped_resume_is_explicitly_blocked_without_new_operation(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance

    def stale_resume(target, root, instance, request):
        if request["action"] == "resume":
            wire.calls.append(copy.deepcopy(request))
            return {
                "maintenance": {
                    "operationId": request["operationId"],
                    "action": "resume",
                    "status": "skipped",
                    "result": {"reason": "mission revision changed"},
                }
            }
        return original(target, root, instance, request)

    wire.maintenance = stale_resume
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "blocked"
    assert state["missions"]["M1"]["status"] == "blocked"
    assert "revision changed" in state["missions"]["M1"]["error"]
    wire.rows["bender"]["reply"]["data"]["missions"][0]["revision"] += 1
    apply(store, plan, wire)
    assert len([r for r in wire.calls if r["action"] == "resume"]) == 1
    wire.rows["bender"]["reply"]["data"]["missions"][0]["operatorPaused"] = True
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "complete"


def test_inventory_includes_direct_and_deep_hosts_and_named_session(tmp_path, monkeypatch):
    import subprocess

    from herdr_engineering.fleet_rollout import inventory_targets

    inventory = tmp_path / "hosts.yml"
    inventory.write_text(
        "all:\n  children:\n    herdr_fleet:\n      hosts:\n        direct: {}\n      children:\n        nested:\n          children:\n            leaf:\n              hosts:\n                deep: {}\n"
    )
    resolved = {
        "herdr_fleet": {"hosts": ["direct"], "children": ["nested"]},
        "nested": {"children": ["leaf"]},
        "leaf": {"hosts": ["deep"]},
        "_meta": {"hostvars": {"deep": {"ansible_host": "deep.example", "herdr_session": "work"}}},
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, json.dumps(resolved), ""),
    )
    targets = inventory_targets(inventory)
    assert {t["host"] for t in targets} == {"direct", "deep"}
    assert next(t for t in targets if t["host"] == "deep")["session"] == "work"


def test_changed_inventory_destination_blocks_before_stage(tmp_path, monkeypatch):
    import herdr_engineering.fleet_rollout as module

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    stages = []
    monkeypatch.setattr(
        module,
        "inventory_targets",
        lambda inventory, host: [{**plan["hosts"][host]["target"], "sshTarget": "different-host"}],
    )
    result = module.apply_rollout(
        store, plan["id"], transport=wire, stage=lambda *a, **kw: stages.append(kw)
    )
    assert not stages
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert "destination changed" in result["hosts"]["bender"]["error"]


@pytest.mark.parametrize("action", ["resume", "reload"])
def test_busy_maintenance_retries_once_next_pass_with_new_operation(tmp_path, action):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    busy = True
    attempts = []

    def sometimes_busy(target, root, instance, request):
        if request["action"] == action:
            attempts.append(request["operationId"])
            if busy:
                return {
                    "maintenance": {
                        "operationId": request["operationId"],
                        "action": action,
                        "status": "skipped",
                        "result": {"status": "busy", "reason": "active work"},
                    }
                }
        return original(target, root, instance, request)

    wire.maintenance = sometimes_busy
    first = apply(store, plan, wire)
    assert len(attempts) == 1
    assert first["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] in (
        "pending",
        "awaiting_progress",
    )
    busy = False
    second = apply(store, plan, wire)
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert (
        second["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_reload_blocked_by_runtime_update_lock_retries_next_pass(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    attempts = []

    def lock_busy_once(target, root, instance, request):
        if request["action"] == "reload":
            attempts.append(request["operationId"])
            if len(attempts) == 1:
                return {
                    "maintenance": {
                        "operationId": request["operationId"],
                        "action": "reload",
                        "status": "failed",
                        "error": "Pi Engineering runtime update already in progress.",
                    }
                }
        return original(target, root, instance, request)

    wire.maintenance = lock_busy_once
    first = apply(store, plan, wire)
    state = first["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "pending"
    second = apply(store, plan, wire)
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert (
        second["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_reload_safe_point_timeout_retries_next_pass(tmp_path):
    """A busy agent never reaches a safe point; that is time, not attention (#844)."""
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    attempts = []

    def safe_point_timeout_once(target, root, instance, request):
        if request["action"] == "reload":
            attempts.append(request["operationId"])
            if len(attempts) == 1:
                # Only the message text, no failedStage: exercises the text path.
                return {
                    "maintenance": {
                        "operationId": request["operationId"],
                        "action": "reload",
                        "status": "failed",
                        "error": "timed out waiting for a safe point",
                    }
                }
        return original(target, root, instance, request)

    wire.maintenance = safe_point_timeout_once
    first = apply(store, plan, wire)
    state = first["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "pending"
    second = apply(store, plan, wire)
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert (
        second["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_reload_safe_point_failed_stage_retries_next_pass(tmp_path):
    """The typed failedStage alone (no message text) is also retryable (#844)."""
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    attempts = []

    def safe_point_timeout_once(target, root, instance, request):
        if request["action"] == "reload":
            attempts.append(request["operationId"])
            if len(attempts) == 1:
                # Only failedStage, no message text: exercises the stage path.
                return {
                    "maintenance": {
                        "operationId": request["operationId"],
                        "action": "reload",
                        "status": "failed",
                        "result": {
                            "ok": False,
                            "failedStage": "waiting_safe_point",
                        },
                    }
                }
        return original(target, root, instance, request)

    wire.maintenance = safe_point_timeout_once
    first = apply(store, plan, wire)
    state = first["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "pending"
    second = apply(store, plan, wire)
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert (
        second["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_stale_fence_code_retries_with_fresh_revision_and_generation(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    requests = []

    def stale_once(target, root, instance, request):
        if request["action"] == "resume":
            requests.append(copy.deepcopy(request))
            if len(requests) == 1:
                return {
                    "maintenance": {
                        "operationId": request["operationId"],
                        "action": "resume",
                        "status": "skipped",
                        "result": {"status": "skipped", "code": "STALE_MISSION_FENCE"},
                    }
                }
        return original(target, root, instance, request)

    wire.maintenance = stale_once
    apply(store, plan, wire)
    mission = wire.rows["bender"]["reply"]["data"]["missions"][0]
    mission.update(revision=3, resumptionGeneration=1)
    result = apply(store, plan, wire)
    assert len(requests) == 2 and requests[0]["operationId"] != requests[1]["operationId"]
    assert requests[1]["expectedRevision"] == 3
    assert requests[1]["expectedResumptionGeneration"] == 1
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


@pytest.mark.parametrize(
    "code,output", [(1, "bad json"), (255, "{}"), (1, '{"maintenance":{"status":"succeeded"}}')]
)
def test_failed_process_without_valid_failed_receipt_remains_transport_error(code, output):
    import subprocess

    from herdr_engineering.fleet_rollout import PiTransport

    transport = PiTransport(
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, code, output, "failed")
    )
    target = {"host": "box", "sshTarget": "box", "port": 22, "local": False}
    with pytest.raises(ConnectionError):
        transport.maintenance(
            target, "/release", "instance", {"operationId": "op", "action": "prepare"}
        )


@pytest.mark.parametrize("deadline", ["2000-01-01T00:00:00Z", "2098-01-01T00:00:00Z", "invalid"])
def test_named_wait_requires_valid_future_deadline_covering_next_action(tmp_path, deadline):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.rows["bender"]["reply"]["data"]["missions"][0]["namedWait"] = {
        "action": "probe",
        "nextActionAt": "2099-01-01T00:00:00Z",
        "deadline": deadline,
    }
    result = apply(store, plan, wire)
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


@pytest.mark.parametrize("deadline", [None, "2099-01-02T00:00:00Z"])
def test_named_wait_allows_no_deadline_or_covering_future_deadline(tmp_path, deadline):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.rows["bender"]["reply"]["data"]["missions"][0]["namedWait"] = {
        "action": "probe",
        "nextActionAt": "2099-01-01T00:00:00Z",
        "deadline": deadline,
    }
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == "complete"


@pytest.mark.parametrize("mission_state", ["idle", "paused", "COMPLETE", "bootstrap"])
def test_already_current_runtime_is_never_drained(mission_state, tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    data = wire.rows["bender"]["reply"]["data"]
    data["runtime"]["commit"] = SHA
    if mission_state == "idle":
        data["missions"] = []
    elif mission_state == "paused":
        data["missions"][0]["operatorPaused"] = True
    elif mission_state == "bootstrap":
        data["runtime"]["hostCommit"] = "b" * 40
    else:
        data["missions"][0]["status"] = mission_state
    result = apply(store, plan, wire)
    assert not wire.calls
    assert result["hosts"]["bender"]["sessions"]["bender-conversation"]["status"] == (
        "bootstrap_required" if mission_state == "bootstrap" else "complete"
    )


def test_session_of_a_runtime_without_missions_is_upgraded(tmp_path):
    # Pi Engineering removed missions: no resume capability and no mission list.
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    data = wire.rows["bender"]["reply"]["data"]
    data["runtime"]["capabilities"].remove("mission.resumeAfterMaintenance")
    del data["missions"]
    result = apply(store, plan, wire)
    assert [c["action"] for c in wire.calls] == ["prepare", "reload"]
    session = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert session["status"] == "complete"
    assert session["missions"] == {}


def test_reported_mission_still_needs_the_resume_capability(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.rows["bender"]["reply"]["data"]["runtime"]["capabilities"].remove(
        "mission.resumeAfterMaintenance"
    )
    result = apply(store, plan, wire)
    assert not wire.calls
    session = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert session["status"] == "bootstrap_required"


@pytest.mark.parametrize("missions", [None, {}, ["M1"], [{"status": "BLOCKED"}]])
def test_malformed_mission_inventory_never_reaches_the_session(missions, tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.rows["bender"]["reply"]["data"]["missions"] = missions
    result = apply(store, plan, wire)
    assert not wire.calls
    session = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert session["status"] != "complete"


class UpgradedWire(Wire):
    """The reload swaps in a runtime whose reply ``upgrade`` rewrites."""

    def __init__(self, upgrade):
        super().__init__()
        self.upgrade = upgrade

    def maintenance(self, target, root, instance, request):
        result = super().maintenance(target, root, instance, request)
        if request["action"] == "reload":
            self.upgrade(self.rows[target["host"]]["reply"]["data"])
        return result


def _drop_missions(data):
    data["runtime"]["capabilities"].remove("mission.resumeAfterMaintenance")
    del data["missions"]


def test_missions_dropped_by_the_release_are_recorded_and_stay_recorded(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = UpgradedWire(_drop_missions)
    for _ in range(2):
        session = _bender(apply(store, plan, wire))
        assert session["status"] == "complete"
        assert session["retiredMissions"] == ["M1"]
        assert session["missions"] == {}
    assert _bender(store.read(plan["id"]))["retiredMissions"] == ["M1"]


def test_dropped_missions_are_recorded_when_activation_is_only_verified_later(tmp_path):
    def upgrade(data):
        _drop_missions(data)
        data["runtime"]["pending"] = True

    store, plan = setup_rollout(tmp_path)
    wire = UpgradedWire(upgrade)
    first = _bender(apply(store, plan, wire))
    assert first["status"] == "activation_unverified"
    assert "retiredMissions" not in first
    wire.rows["bender"]["reply"]["data"]["runtime"]["pending"] = False
    session = _bender(apply(store, plan, wire))
    assert session["status"] == "complete"
    assert session["retiredMissions"] == ["M1"]


def test_an_older_plans_tracked_mission_is_retired_by_a_runtime_without_missions(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    assert _bender(apply(store, plan, wire))["status"] == "awaiting_progress"
    state = store.read(plan["id"])
    _bender(state).pop("reportedMissions", None)  # written before the field existed
    store.write(state)
    _drop_missions(wire.rows["bender"]["reply"]["data"])
    session = _bender(apply(store, plan, wire))
    assert session["status"] == "complete"
    assert session["retiredMissions"] == ["M1"]
    assert session["missions"] == {}


def test_a_mission_the_new_runtime_loses_is_reported_missing(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = UpgradedWire(lambda data: data.update(missions=[]))
    for _ in range(2):
        session = _bender(apply(store, plan, wire))
        assert session["status"] == "owned_mission_missing"
        assert "retiredMissions" not in session


def test_a_mission_that_ends_on_the_old_runtime_is_not_missing_after_the_reload(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    data = wire.rows["bender"]["reply"]["data"]
    normal, busy = wire.maintenance, True

    def busy_at_first(target, root, instance, request):
        if request["action"] == "prepare" and busy:
            return {
                "maintenance": {
                    "operationId": request["operationId"],
                    "action": "prepare",
                    "status": "skipped",
                    "result": {"status": "busy"},
                }
            }
        return normal(target, root, instance, request)

    wire.maintenance = busy_at_first
    first = _bender(apply(store, plan, wire))
    assert first["status"] == "pending"
    assert first["reportedMissions"] == ["M1"]
    data["missions"] = []  # M1 finished while the old runtime was still loaded
    busy = False
    session = _bender(apply(store, plan, wire))
    assert session["status"] == "complete"
    assert "retiredMissions" not in session


def test_malformed_mission_inventory_after_activation_blocks_the_session(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = UpgradedWire(lambda data: data.update(missions={}))
    session = _bender(apply(store, plan, wire))
    assert session["status"] == "blocked"
    assert session["error"] == "invalid owned mission inventory after activation"


def test_missing_mission_list_with_the_resume_capability_fails_closed(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    del wire.rows["bender"]["reply"]["data"]["missions"]
    session = _bender(apply(store, plan, wire))
    assert not wire.calls
    assert session["status"] == "blocked"
    assert session["error"] == "missing owned mission inventory"


def test_missing_mission_list_after_activation_fails_closed(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = UpgradedWire(lambda data: data.pop("missions"))
    session = _bender(apply(store, plan, wire))
    assert session["status"] == "blocked"
    assert session["error"] == "missing owned mission inventory after activation"


def test_an_ended_and_revived_session_keeps_its_retired_missions(tmp_path, no_backoff):
    class DroppingWire(LoadedHostWire):
        def maintenance(self, target, root, instance, request):
            result = super().maintenance(target, root, instance, request)
            if request["action"] == "reload":
                _drop_missions(self.rows[target["host"]]["reply"]["data"])
            return result

    store, plan = setup_rollout(tmp_path)
    wire = DroppingWire()
    assert _bender(apply(store, plan, wire))["retiredMissions"] == ["M1"]
    wire.misses, wire.error = wire.lists + 100, "session_process_gone"
    assert _bender(apply(store, plan, wire))["status"] == "ended"
    wire.misses = 0
    revived = _bender(apply(store, plan, wire))
    assert revived["status"] == "complete"
    assert revived["previousIncarnations"]
    assert revived["retiredMissions"] == ["M1"]


class RunClock:
    def __init__(self):
        from datetime import UTC, datetime

        self.value = datetime(2026, 10, 18, tzinfo=UTC)
        self.delays = []

    def now(self):
        return self.value

    def sleep(self, seconds):
        from datetime import timedelta

        self.delays.append(seconds)
        self.value += timedelta(seconds=seconds)


def run_with_wire(store, plan, wire, clock, **kwargs):
    from herdr_engineering.fleet_rollout import run_rollout

    return run_rollout(
        store,
        plan["id"],
        reconcile=lambda store, rollout_id: apply(store, plan, wire),
        now=clock.now,
        sleep=clock.sleep,
        **kwargs,
    )


def test_run_cli_supports_bounded_unattended_mode():
    from herdr_engineering.cli import _build_parser

    args = _build_parser().parse_args(
        [
            "fleet",
            "rollout",
            "run",
            "--id",
            "a" * 32,
            "--interval-seconds",
            "30",
            "--max-passes",
            "5",
        ]
    )
    assert args.rollout_command == "run" and args.max_passes == 5


def test_run_reconnects_offline_host_on_second_pass(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    for row in wire.rows.values():
        row["reply"]["data"]["missions"] = []
    old_sleep = clock.sleep

    def reconnect(seconds):
        old_sleep(seconds)
        wire.offline.clear()

    clock.sleep = reconnect
    result = run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=3)
    assert result["status"] == "complete"
    assert result["runner"]["status"] == "complete" and result["runner"]["passes"] == 2
    assert clock.delays == [30]
    assert result["revision"] == SHA


def test_run_restart_preserves_operation_ids_and_backoff(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore

    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    first = run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=1)
    assert first["runner"]["status"] == "max_passes"
    operation = first["hosts"]["bender"]["sessions"]["bender-conversation"]["operations"][
        "resume:M1"
    ]["request"]
    mutation_count = len(wire.mutations)
    wire.progress = True
    wire.offline.clear()
    wire.rows["beast"]["reply"]["data"]["missions"] = []
    result = run_with_wire(
        RolloutStore(store.root), plan, wire, clock, interval_seconds=30, max_passes=1
    )
    assert result["status"] == "complete"
    assert result["runner"]["passes"] == 2
    assert (
        result["hosts"]["bender"]["sessions"]["bender-conversation"]["operations"]["resume:M1"][
            "request"
        ]
        == operation
    )
    assert len(wire.mutations) == mutation_count + 2
    assert clock.delays == [30]


def test_run_backoff_caps_without_treating_attempt_counts_as_progress(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.add("bender")
    result = run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=6)
    assert result["runner"]["status"] == "max_passes"
    assert clock.delays == [30, 60, 120, 240, 300]
    assert result["runner"]["nextAttemptAt"]


@pytest.mark.parametrize("blocker", ["bootstrap", "unknown"])
def test_run_stops_on_operator_attention_without_sleep(tmp_path, blocker):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    if blocker == "bootstrap":
        wire.rows["bender"]["reply"]["data"]["runtime"]["capabilities"] = []
    else:
        wire.stage = lambda *a, **k: {"ok": False, "error": "dependency install failed"}
    result = run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=10)
    assert result["runner"]["status"] == "blocked"
    assert result["runner"]["reason"]
    assert not clock.delays


def test_run_interruption_is_durable_and_releases_exclusive_runner(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.add("bender")

    def interrupted(seconds):
        raise KeyboardInterrupt

    clock.sleep = interrupted
    result = run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=3)
    assert result["runner"]["status"] == "interrupted"
    assert store.read(plan["id"])["runner"]["status"] == "interrupted"
    clock.sleep = RunClock.sleep.__get__(clock)
    result = run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=1)
    assert result["runner"]["status"] == "max_passes"


def test_second_runner_is_rejected_even_between_passes(tmp_path):
    from herdr_engineering.fleet_rollout import run_rollout

    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.add("bender")
    old_sleep = clock.sleep

    def competing(seconds):
        with pytest.raises(BlockingIOError):
            run_rollout(store, plan["id"], max_passes=1)
        old_sleep(seconds)

    clock.sleep = competing
    run_with_wire(store, plan, wire, clock, interval_seconds=30, max_passes=2)


@pytest.mark.parametrize(
    "interval,max_passes", [(0, 1), (3601, 1), (float("nan"), 1), (30, 0), (30, -1)]
)
def test_run_rejects_invalid_bounds_before_contact(tmp_path, interval, max_passes):
    from herdr_engineering.fleet_rollout import run_rollout

    store, plan = setup_rollout(tmp_path)
    with pytest.raises(ValueError):
        run_rollout(store, plan["id"], interval_seconds=interval, max_passes=max_passes)


@pytest.mark.parametrize("local", [False, True])
def test_native_inventory_uses_frozen_host_transport_without_central_registration(
    monkeypatch, local
):
    import subprocess

    import herdr_engineering.fleet_rollout as module

    class UnregisteredController:
        def list_agents(self, **kwargs):
            raise AssertionError("controller only knows beast; must query actual target")

    monkeypatch.setattr(
        module, "NativeHerdrAdapter", lambda: UnregisteredController(), raising=False
    )
    target = {
        "host": "bender",
        "sshTarget": "alice@bender.example",
        "port": 2222,
        "local": local,
        "session": "engineering",
    }
    raw = {
        "agent": "pi",
        "terminal_id": "terminal-7",
        "pane_id": "pane-2",
        "revision": 12,
        "agent_session": {"kind": "path", "source": "pi", "value": "/sessions/exact.jsonl"},
        "agent_status": "working",
        "future_identity_field": {"owner": "retained"},
    }
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        native = argv if local else _remote_argv(argv[-1])
        assert native == ["herdr", "--session", "engineering", "api", "snapshot"]
        if not local:
            assert argv[-2] == "alice@bender.example"
            assert argv[argv.index("-p") + 1] == "2222"
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"result": {"snapshot": {"agents": [raw]}}}), ""
        )

    agents = module.PiTransport(runner=runner).native(target)
    assert len(calls) == 1
    assert all(agents[0][key] == value for key, value in raw.items())
    assert agents[0]["machine"] == "bender" and agents[0]["session"] == "engineering"


@pytest.mark.parametrize(
    "reply", [{"ok": False, "error": "missing session"}, {"result": {"snapshot": {}}}]
)
def test_native_host_errors_cannot_be_reported_as_empty_inventory(monkeypatch, reply):
    import subprocess

    import herdr_engineering.fleet_rollout as module

    class UnregisteredController:
        def list_agents(self, **kwargs):
            raise AssertionError("central machine routing forbidden")

    monkeypatch.setattr(
        module, "NativeHerdrAdapter", lambda: UnregisteredController(), raising=False
    )
    transport = module.PiTransport(
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")
    )
    with pytest.raises(ValueError, match="native"):
        transport.native({"host": "bender", "sshTarget": "bender", "port": 22, "local": False})


@pytest.mark.parametrize("executable", ["herdr", "node"])
def test_remote_transport_resolves_user_bins_without_evaluating_argv(tmp_path, executable):
    import os
    import subprocess

    from herdr_engineering.fleet_rollout import PiTransport

    user_bin = tmp_path / ".local/bin"
    user_bin.mkdir(parents=True)
    executable_path = user_bin / executable
    executable_path.write_text(
        '#!/usr/bin/python3\nimport json, sys\nprint(json.dumps({"argv": sys.argv[1:]}))\n'
    )
    executable_path.chmod(0o700)
    marker = tmp_path / "shell-injection-ran"
    payload = [
        f"$( : > {marker})",
        f"`: > {marker}`",
        "literal $HOME",
        "apostrophe' and spaces",
        "; exit 9",
    ]
    commands = []

    def runner(argv, **kwargs):
        commands.append(argv)
        # Execute only the generated remote shell command in an isolated test HOME.
        # No ssh invocation, network access, or actual HerdR/Pi processes.
        env = {**os.environ, "HOME": str(tmp_path), "PATH": str(tmp_path / "empty-path")}
        return subprocess.run(["/bin/sh", "-c", argv[-1]], env=env, **kwargs)

    transport = PiTransport(runner=runner)
    target = {"host": "beast", "sshTarget": "alice@beast", "port": 22, "local": False}
    reply = transport._json(target, [executable, *payload])
    assert reply["argv"] == payload
    assert not marker.exists()
    assert commands[0][-1].startswith(
        'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" exec '
    )


def test_transport_stderr_diagnostics_are_bounded_and_do_not_expose_secrets():
    import subprocess

    from herdr_engineering.fleet_rollout import PiTransport

    secret = "sk-private-token-123456"
    stderr = f"/bin/sh: 1: herdr: not found\nAuthorization: Bearer {secret}\n" + "x" * 10000
    transport = PiTransport(
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 127, "", stderr)
    )
    with pytest.raises(ConnectionError) as error:
        transport.native({"host": "beast", "sshTarget": "beast", "port": 22, "local": False})
    assert "herdr" in str(error.value) and "not found" in str(error.value)
    assert secret not in str(error.value) and "Authorization" not in str(error.value)
    assert len(str(error.value)) < 300


def foreground_fixture(wire):
    native = {
        "agent": "pi",
        "pane_id": "pane-1",
        "terminal_id": "terminal-1",
        "revision": 8,
        "state_change_seq": 3,
        "agent_session": None,
    }
    wire.native = lambda target: [copy.deepcopy(native)]
    row = wire.rows["bender"]
    row["reply"]["data"].update(
        pid=row["descriptor"]["pid"],
        instanceId=row["descriptor"]["instanceId"],
        sessionId=row["descriptor"]["sessionId"],
    )
    wire.process_info = lambda target, pane: {
        "pane_id": pane,
        "foreground_process_group_id": 42,
        "foreground_processes": [{"pid": 42, "name": "pi"}],
        "shell_pid": 40,
    }
    return native


def test_missing_native_reference_uses_verified_foreground_pid_without_mutating_native(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = foreground_fixture(wire)
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "awaiting_progress"
    assert state["native"]["agent_session"] is None
    assert original["agent_session"] is None
    assert state["identityProof"]["source"] == "verified_foreground_pid"
    assert state["identityProof"]["pid"] == 42
    assert state["identityProof"]["paneId"] == "pane-1"


@pytest.mark.parametrize(
    "failure",
    [
        "foreign_worker",
        "multiple",
        "changed_terminal",
        "changed_revision",
        "unreachable",
        "stale_control",
        "missing_revision",
        "changed_state_seq",
    ],
)
def test_foreground_pid_fallback_rejects_unproved_identity(tmp_path, failure):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = foreground_fixture(wire)
    if failure == "foreign_worker":
        wire.process_info = lambda *a: {
            "pane_id": "pane-1",
            "foreground_processes": [{"pid": 999, "name": "worker"}],
        }
    elif failure == "multiple":
        wire.process_info = lambda *a: {
            "pane_id": "pane-1",
            "foreground_processes": [{"pid": 42}, {"pid": 43}],
        }
        sessions = wire.sessions
        second = copy.deepcopy(wire.rows["bender"])
        second["descriptor"].update(
            pid=43, instanceId="another-instance", sessionId="another-conversation"
        )
        wire.sessions = lambda *a: sessions(*a) + [second]
    elif failure == "missing_revision":
        original.pop("revision")
        original.pop("state_change_seq")
    elif failure in ("changed_terminal", "changed_revision", "changed_state_seq"):
        calls = 0

        def native(target):
            nonlocal calls
            calls += 1
            row = copy.deepcopy(original)
            if calls > 1:
                key = {
                    "changed_terminal": "terminal_id",
                    "changed_revision": "revision",
                    "changed_state_seq": "state_change_seq",
                }[failure]
                row[key] = "replacement" if failure == "changed_terminal" else 9
            return [row]

        wire.native = native
    elif failure == "unreachable":
        wire.rows["bender"]["reachable"] = False
    else:
        wire.rows["bender"]["reply"]["data"]["pid"] = 999
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert result["hosts"]["bender"]["coverageErrors"]
    assert not wire.mutations


def test_foreground_process_query_uses_frozen_host_and_named_session():
    import subprocess

    from herdr_engineering.fleet_rollout import PiTransport

    target = {
        "host": "bender",
        "sshTarget": "alice@bender",
        "port": 22,
        "local": False,
        "session": "engineering",
    }

    def runner(argv, **kwargs):
        assert argv[-2] == "alice@bender"
        assert _remote_argv(argv[-1]) == [
            "herdr",
            "--session",
            "engineering",
            "pane",
            "process-info",
            "--pane",
            "pane-1",
        ]
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "result": {
                        "process_info": {"pane_id": "pane-1", "foreground_processes": [{"pid": 42}]}
                    }
                }
            ),
            "",
        )

    assert PiTransport(runner=runner).process_info(target, "pane-1")["foreground_processes"] == [
        {"pid": 42}
    ]


@pytest.mark.parametrize(
    "value", ["/sessions/reporting-rollout-20261013.jsonl", "reporting-rollout-20261013.jsonl"]
)
def test_custom_transcript_reference_uses_stable_foreground_proof(tmp_path, value):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    native = foreground_fixture(wire)
    native["agent_session"] = {"kind": "path", "source": "pi", "value": value}
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "awaiting_progress"
    assert state["identityProof"]["source"] == "verified_foreground_pid"
    assert state["native"]["agent_session"] == native["agent_session"]


def test_changed_custom_reference_rejects_otherwise_valid_foreground_proof(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = foreground_fixture(wire)
    original["agent_session"] = {"kind": "path", "value": "/sessions/custom.jsonl"}
    calls = 0

    def native(target):
        nonlocal calls
        calls += 1
        row = copy.deepcopy(original)
        if calls > 1:
            row["agent_session"]["value"] = "/sessions/replacement.jsonl"
        return [row]

    wire.native = native
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "blocked"
    assert not wire.mutations


def test_online_busy_ceiling_survives_controller_restart(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore

    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.clear()
    wire.rows["beast"]["reply"]["data"]["missions"] = []
    original = wire.maintenance
    attempts = []

    def permanently_busy(target, root, instance, request):
        if target["host"] == "bender" and request["action"] == "prepare":
            attempts.append(request["operationId"])
            return {
                "maintenance": {
                    "operationId": request["operationId"],
                    "action": "prepare",
                    "status": "skipped",
                    "result": {"status": "busy"},
                }
            }
        return original(target, root, instance, request)

    wire.maintenance = permanently_busy
    first = run_with_wire(store, plan, wire, clock, max_passes=3)
    assert first["runner"]["status"] == "max_passes"
    result = run_with_wire(RolloutStore(store.root), plan, wire, clock, max_passes=20)
    assert result["runner"]["status"] == "stalled"
    assert "8 unchanged online passes" in result["runner"]["reason"]
    assert len(attempts) == 9 and result["runner"]["passes"] == 9
    assert wire.rows["bender"]["reply"]["data"]["missions"][0]["status"] == "BLOCKED"


def test_online_awaiting_progress_stops_even_when_other_host_is_offline(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    result = run_with_wire(store, plan, wire, clock, max_passes=20)
    assert result["runner"]["status"] == "stalled"
    assert result["runner"]["passes"] == 9
    assert len([r for r in wire.calls if r["action"] == "resume"]) == 1
    assert result["hosts"]["beast"]["status"] == "pending"


def test_offline_only_retry_remains_exempt_until_reconnect(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.add("bender")
    for row in wire.rows.values():
        row["reply"]["data"]["missions"] = []
    original = clock.sleep

    def reconnect_after_ceiling(seconds):
        original(seconds)
        if len(clock.delays) == 12:
            wire.offline.clear()

    clock.sleep = reconnect_after_ceiling
    result = run_with_wire(store, plan, wire, clock, max_passes=20)
    assert result["runner"]["status"] == "complete"
    assert result["runner"]["passes"] == 13


def test_named_future_wait_does_not_consume_online_stall_budget(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.rows["bender"]["reply"]["data"]["missions"][0]["namedWait"] = {
        "action": "provider probe",
        "nextActionAt": "2099-01-01T00:00:00Z",
        "deadline": None,
    }
    result = run_with_wire(store, plan, wire, clock, max_passes=12)
    assert result["runner"]["status"] == "max_passes"
    assert result["hosts"]["bender"]["status"] == "complete"


def test_online_stall_ceiling_is_configurable_and_validated(tmp_path):
    from herdr_engineering.cli import _build_parser
    from herdr_engineering.fleet_rollout import run_rollout

    args = _build_parser().parse_args(
        ["fleet", "rollout", "run", "--id", "a" * 32, "--max-unchanged-online-passes", "2"]
    )
    assert args.max_unchanged_online_passes == 2
    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    result = run_with_wire(store, plan, wire, clock, max_passes=10, max_unchanged_online_passes=2)
    assert result["runner"]["status"] == "stalled" and result["runner"]["passes"] == 3
    with pytest.raises(ValueError):
        run_rollout(store, plan["id"], max_unchanged_online_passes=0)


def test_identity_less_registration_is_retirable_by_the_operator(tmp_path):
    """#779: a registration with no instance identity may not block a rollout forever.

    Refusing to act on it is correct; having no supported way past it is not. The operator
    settles it, the evidence stays in the report, and the pass finishes for what it can prove.
    """
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.rows["beast"]["descriptor"]["instanceId"] = None

    result = apply(store, plan, wire)
    beast = result["hosts"]["beast"]
    session = beast["sessions"]["beast-conversation"]
    assert session["status"] == "blocked"
    assert "no instanceId to act on" in session["error"]
    assert beast["status"] == "blocked"
    assert result["status"] != "complete"

    settled = retire_identityless(store, plan["id"])
    assert [entry["sessionId"] for entry in settled["retired"]] == ["beast-conversation"]
    assert settled["stillBlocked"] == []

    settled_plan = store.read(plan["id"])
    retired = settled_plan["hosts"]["beast"]["sessions"]["beast-conversation"]
    assert retired["status"] == "retired"
    assert retired["settledBy"] == "operator"
    assert retired["retiredAt"]
    assert settled_plan["hosts"]["beast"]["retiredSessions"][0]["sessionId"] == "beast-conversation"
    # Retiring the husk unblocks its host; the plan still waits on bender's own progress.
    assert settled_plan["hosts"]["beast"]["status"] == "complete"
    assert settled_plan["status"] == "pending"

    # A later pass finishes for what it can prove, and keeps the retired entry visible.
    wire.progress = True
    again = apply(store, plan, wire)
    assert again["hosts"]["beast"]["status"] == "complete"
    assert again["status"] == "complete"
    kept = again["hosts"]["beast"]["retiredSessions"]
    assert [entry["retiredAt"] for entry in kept] == [retired["retiredAt"]]
    assert any(
        "retired identity-less registration" in e["error"]
        for e in again["hosts"]["beast"]["coverageErrors"]
    )


def test_ambiguous_identity_is_never_retired(tmp_path):
    """Two live registrations claiming one conversation is a disagreement, not a stale husk."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    discover = wire.sessions
    wire.sessions = lambda target, root: list(discover(target, root)) * 2

    result = apply(store, plan, wire)
    assert "identity missing or ambiguous" in result["hosts"]["beast"]["error"]

    settled = retire_identityless(store, plan["id"])
    assert settled["retired"] == []
    assert sorted(settled["stillBlocked"]) == [
        "beast/beast-conversation",
        "bender/bender-conversation",
    ]
    after = store.read(plan["id"])
    assert after["hosts"]["beast"]["status"] == "blocked"
    assert after["status"] != "complete"


def test_dead_registration_is_retirable_and_is_not_reported_as_a_disagreement(tmp_path):
    """A registration with no live instance behind it is a husk, not a disagreement.

    `no reachable row` and `two live rows` used to raise one untyped error, and the only
    settlement refuses the untyped text -- so a session whose process is gone blocked its host
    with no supported way past it, and every later plan reproduced the same block.
    """
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    # No row at all reports this conversation any more (an unreachable row would instead be
    # classified as gone or transient, which is handled separately).
    wire.rows["beast"]["descriptor"]["sessionId"] = "someone-else"

    result = apply(store, plan, wire)
    session = result["hosts"]["beast"]["sessions"]["beast-conversation"]
    assert session["status"] == "blocked"
    assert "no live instance to act on" in session["error"]
    assert session["blockReason"] == "identity_missing"
    # Nothing here may read as a disagreement between two live registrations.
    assert "ambiguous" not in session["error"]

    settled = retire_identityless(store, plan["id"])
    assert [entry["sessionId"] for entry in settled["retired"]] == ["beast-conversation"]
    assert settled["stillBlocked"] == []
    assert store.read(plan["id"])["hosts"]["beast"]["status"] == "complete"


def test_retired_registration_is_picked_back_up_when_its_identity_resolves(tmp_path):
    """Retiring was a guess about a dead pane; if it comes back, the rollout must use it."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.rows["beast"]["descriptor"]["instanceId"] = None
    apply(store, plan, wire)
    assert retire_identityless(store, plan["id"])["retired"]

    wire.rows["beast"]["descriptor"]["instanceId"] = "beast-instance"
    wire.progress = True
    result = apply(store, plan, wire)
    session = result["hosts"]["beast"]["sessions"]["beast-conversation"]
    assert session["unretiredAt"], "the wrong retirement is recorded, not silently forgotten"
    assert session["status"] == "awaiting_progress", (
        "it rejoined the rollout instead of staying retired"
    )
    assert session["instanceId"] == "beast-instance-new", "it was really driven through reload"
    assert result["hosts"]["beast"]["retiredSessions"] == []
    assert result["hosts"]["beast"]["status"] != "blocked"
    # It stays in the rollout and keeps being driven from here; the fixture's progress clock
    # predates this reload, so completion belongs to the completion tests, not to this one.


def test_a_retired_session_does_not_stop_later_runner_passes(tmp_path):
    """#798 review: retirement must be terminal for the runner, not only in the report.

    `run --max-passes 3` is the documented step right after settling a husk. If a retired
    session still reads as a blocker, the runner stops at the very thing the operator settled.
    """
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.clear()
    wire.rows["beast"]["descriptor"]["instanceId"] = None
    apply(store, plan, wire)
    retire_identityless(store, plan["id"])

    result = run_with_wire(store, plan, wire, clock, max_passes=3)
    assert result["runner"]["status"] == "max_passes"
    assert result["runner"]["passes"] == 3
    assert result["hosts"]["beast"]["sessions"]["beast-conversation"]["status"] == "retired"


def test_retired_sessions_do_not_consume_the_online_stall_budget(tmp_path):
    """Nothing online is left to wait for, so the run must not be called stalled."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire, clock = Wire(), RunClock()
    wire.offline.clear()
    wire.rows["beast"]["descriptor"]["instanceId"] = None
    apply(store, plan, wire)
    retire_identityless(store, plan["id"])

    wire.progress = True  # every live session has reached the target revision
    result = run_with_wire(store, plan, wire, clock, max_passes=10)
    assert result["runner"]["status"] != "stalled"
    assert result["status"] == "complete"


def test_retiring_does_not_erase_a_host_level_blocker(tmp_path):
    """A host blocked for a host-level reason is not this command's to unblock.

    Unverified native coverage, an ambiguous native conversation identity or a missing
    discovered session are reasons `apply_rollout` keeps the gate closed even when every
    session is complete. Retirement may not flip such a host to complete, and it must not
    touch hosts that had no identity-less registration at all.
    """
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.rows["beast"]["descriptor"]["instanceId"] = None
    apply(store, plan, wire)

    state = store.read(plan["id"])
    host_error = "no native Pi sessions; expected coverage unverified"
    state["hosts"]["bender"]["error"] = host_error
    state["hosts"]["bender"]["status"] = "blocked"
    for session in state["hosts"]["bender"]["sessions"].values():
        session["status"] = "complete"
    state["status"] = "pending"
    store.write(state)

    settled = retire_identityless(store, plan["id"])
    assert [entry["host"] for entry in settled["retired"]] == ["beast"]

    after = store.read(plan["id"])
    assert after["hosts"]["bender"]["error"] == host_error
    assert after["hosts"]["bender"]["status"] == "blocked"
    assert after["status"] != "complete"


class HuskWire(Wire):
    """beast runs its real session plus a stale identity-less husk that may later vanish."""

    def __init__(self):
        super().__init__()
        self.offline.clear()
        self.husk_present = True
        self.husk_instance = None
        self.husk_pid = 43
        self.unverifiable_pane = False
        self.husk_duplicate = False

    def native(self, target):
        rows = super().native(target)
        if target["host"] == "beast" and self.husk_present:
            rows.append(
                {
                    "agent": "pi",
                    "terminal_id": "terminal-husk",
                    "agent_session": {"value": "husk-conversation"},
                    "session": "main",
                }
            )
        if target["host"] == "beast" and self.unverifiable_pane:
            rows.append({"agent": "pi", "terminal_id": "terminal-2", "session": "main"})
        return rows

    def sessions(self, target, root):
        rows = super().sessions(target, root)
        if target["host"] == "beast" and self.husk_present:
            rows.append(
                {
                    "descriptor": {
                        "instanceId": self.husk_instance,
                        "sessionId": "husk-conversation",
                        "pid": self.husk_pid,
                    },
                    "reachable": True,
                    "reply": {"ok": True, "data": {"runtime": {}, "missions": []}},
                }
            )
            if self.husk_duplicate:
                rows.append(copy.deepcopy(rows[-1]))
        return rows


def test_a_retired_husk_leaving_the_native_inventory_does_not_block_the_host(tmp_path):
    """#798 finding 3: retirement is terminal, so the husk disappearing is the settled end state."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = HuskWire()
    first = apply(store, plan, wire)
    assert first["hosts"]["beast"]["sessions"]["husk-conversation"]["status"] == "blocked"
    settled = retire_identityless(store, plan["id"])
    assert [e["sessionId"] for e in settled["retired"]] == ["husk-conversation"]

    wire.husk_present = False
    after = apply(store, plan, wire)
    beast = after["hosts"]["beast"]
    assert beast["sessions"]["husk-conversation"]["status"] == "retired"
    assert beast["status"] != "blocked", beast.get("error")
    assert "error" not in beast
    assert not any("missing from native inventory" in e["error"] for e in beast["coverageErrors"])


def test_retired_session_keeps_its_error_in_the_report(tmp_path):
    """#798 review: the evidence (the refusal) survives later passes, still present or not."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = HuskWire()
    apply(store, plan, wire)
    retire_identityless(store, plan["id"])
    beast = apply(store, plan, wire)["hosts"]["beast"]
    assert "no instanceId to act on" in beast["sessions"]["husk-conversation"]["error"]
    assert "no instanceId to act on" in beast["retiredSessions"][0]["error"]


def test_identityless_session_plus_coverage_error_stays_blocked(tmp_path):
    """#798 review: a joined error string must not let one marker erase a real coverage error."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = HuskWire()
    wire.unverifiable_pane = True
    first = apply(store, plan, wire)
    assert first["hosts"]["beast"]["coverageErrors"]

    settled = retire_identityless(store, plan["id"])
    assert [e["sessionId"] for e in settled["retired"]] == ["husk-conversation"]
    after = store.read(plan["id"])
    beast = after["hosts"]["beast"]
    assert beast["status"] == "blocked"
    assert "unverified" in beast["error"]
    assert beast["coverageErrors"]
    assert after["status"] != "complete"


def test_a_retired_husk_that_becomes_ambiguous_is_never_re_retired(tmp_path):
    """#798 review: a stale blockReason must not let a real disagreement be settled as a husk."""
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = HuskWire()
    apply(store, plan, wire)
    assert retire_identityless(store, plan["id"])["retired"]

    wire.husk_duplicate = True
    apply(store, plan, wire)
    state = store.read(plan["id"])["hosts"]["beast"]["sessions"]["husk-conversation"]
    assert state["status"] == "blocked"
    assert "blockReason" not in state

    again = retire_identityless(store, plan["id"])
    assert again["retired"] == []
    assert "beast/husk-conversation" in again["stillBlocked"]
    after = store.read(plan["id"])
    assert after["hosts"]["beast"]["status"] == "blocked"
    assert after["status"] != "complete"


def test_unretire_refills_pid_and_instance_with_the_real_values(tmp_path):
    from herdr_engineering.fleet_rollout import retire_identityless

    store, plan = setup_rollout(tmp_path)
    wire = HuskWire()
    apply(store, plan, wire)
    retire_identityless(store, plan["id"])

    wire.husk_instance, wire.husk_pid = "real-instance", 77
    result = apply(store, plan, wire)
    state = result["hosts"]["beast"]["sessions"]["husk-conversation"]
    assert state["unretiredAt"]
    assert state["pid"] == 77
    assert state["instanceId"].startswith("real-instance")
    assert not state.get("error")


def test_retire_identityless_exits_non_zero_while_sessions_remain_blocked(tmp_path):
    from herdr_engineering.cli import _build_parser, _cmd_fleet_rollout

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    discover = wire.sessions
    wire.sessions = lambda target, root: list(discover(target, root)) * 2
    apply(store, plan, wire)  # ambiguous identity: blocked, never settle-able

    args = _build_parser().parse_args(
        ["fleet", "rollout", "retire-identityless", "--id", plan["id"], "--state", str(store.root)]
    )
    assert _cmd_fleet_rollout(args) == 2


def test_retire_identityless_is_a_supported_command():
    """#779 asked for a supported path; a documented flag nobody can type is not one."""
    from herdr_engineering.cli import _build_parser

    args = _build_parser().parse_args(
        ["fleet", "rollout", "retire-identityless", "--id", "2a94fdcfa602409989400171a2cd46df"]
    )
    assert args.rollout_command == "retire-identityless"
    assert args.id == "2a94fdcfa602409989400171a2cd46df"
    assert args.settled_by == "operator"


# --- Host code equivalence -------------------------------------------------


def _git(cwd, *args):
    import subprocess

    env = {
        "PATH": __import__("os").environ["PATH"],
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    out = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env
    )
    return out.stdout.strip()


def _commit(repo, files, message):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


PKG = {
    "name": "p",
    "scripts": {"test": "a"},
    "devDependencies": {"x": "1"},
    "dependencies": {"y": "1"},
    "pi": {"extensions": ["./src/runtime/host/entry.ts"]},
}


class HostWorld:
    """Real source repo plus the staged-release layout the Pi stager produces."""

    def __init__(self, tmp_path, changes):
        self.home = tmp_path / "home"
        self.releases = self.home / ".local/share/herdr-engineering/pi/releases"
        self.releases.mkdir(parents=True)
        self.source = tmp_path / "source"
        self.source.mkdir()
        _git(self.source, "init", "-q")
        base = {
            "package.json": json.dumps(PKG),
            "src/runtime/host/entry.ts": "export const a = 1;\n",
            "src/runtime/other.ts": "export const b = 1;\n",
        }
        self.old = _commit(self.source, base, "old")
        self.new = _commit(self.source, changes, "new")

    def stage_release(self, commit, *, shallow):
        """Mirror ansible/files/stage-release.py: a depth-1 clone of one commit."""
        release = self.releases / commit
        _git(release.parent, "init", "-q", str(release))
        _git(release, "remote", "add", "origin", self.source.as_uri())
        _git(release, "fetch", "-q", *(["--depth", "1"] if shallow else []), "origin", commit)
        _git(release, "checkout", "-q", "--detach", "FETCH_HEAD")
        return release


def _host_result(tmp_path, changes, host_commit, *, stage_old=False, shallow=True):
    from herdr_engineering.fleet_rollout import RolloutStore, create_rollout

    world = HostWorld(tmp_path, changes)
    release = world.stage_release(world.new, shallow=shallow)
    if stage_old:
        world.stage_release(world.old, shallow=shallow)
    wire = Wire()
    wire.offline = set()
    revision = world.new
    wire.stage = lambda rev, *, host, inventory: {
        "ok": True,
        "revision": rev,
        "host": host,
        "sourceRoot": str(release),
    }
    runtime = wire.rows["bender"]["reply"]["data"]["runtime"]
    runtime["commit"] = revision
    runtime["hostCommit"] = {"old": world.old, "new": world.new}.get(host_commit, host_commit)
    wire.rows["bender"]["reply"]["data"]["missions"] = []
    store = RolloutStore(tmp_path / "state")
    plan = create_rollout(
        store,
        revision,
        [{"host": "bender", "sshTarget": "bender", "port": 22, "local": False}],
        inventory=tmp_path / "inventory.yml",
    )
    result = apply(store, plan, wire)
    return world, result["hosts"]["bender"]["sessions"]["bender-conversation"]


def test_host_commit_equal_to_release_is_current(tmp_path):
    _, state = _host_result(tmp_path, {"src/runtime/other.ts": "x"}, "new")
    assert state["status"] != "bootstrap_required"
    assert "hostAcceptance" not in state


def test_unchanged_host_files_are_accepted_by_code_equivalence(tmp_path):
    world, state = _host_result(
        tmp_path, {"src/runtime/other.ts": "export const b = 2;\n"}, "old", stage_old=True
    )
    assert state["status"] != "bootstrap_required"
    assert state["hostAcceptance"]["mode"] == "code-equivalence"
    assert state["hostAcceptance"]["hostCommit"] == world.old
    assert state["hostAcceptance"]["revision"] == world.new


def test_unchanged_host_files_accepted_when_both_commits_are_present(tmp_path):
    world, state = _host_result(
        tmp_path, {"src/runtime/other.ts": "export const b = 2;\n"}, "old", shallow=False
    )
    assert state["hostAcceptance"]["hostCommit"] == world.old


@pytest.mark.parametrize("path", ["src/runtime/host/entry.ts", "package.json"])
def test_changed_host_file_still_needs_bootstrap(tmp_path, path):
    _, state = _host_result(tmp_path, {path: "{changed"}, "old", stage_old=True)
    assert state["status"] == "bootstrap_required"
    assert "hostAcceptance" not in state


def test_unknown_host_commit_still_needs_bootstrap(tmp_path):
    _, state = _host_result(tmp_path, {"src/runtime/other.ts": "x"}, "c" * 40)
    assert state["status"] == "bootstrap_required"


def test_unreachable_old_commit_in_shallow_release_still_needs_bootstrap(tmp_path):
    _, state = _host_result(tmp_path, {"src/runtime/other.ts": "x"}, "old")
    assert state["status"] == "bootstrap_required"


def test_release_without_git_still_needs_bootstrap(tmp_path):
    import shutil

    from herdr_engineering.fleet_rollout import PiTransport

    world = HostWorld(tmp_path, {"src/runtime/other.ts": "x"})
    release = world.stage_release(world.new, shallow=False)
    shutil.rmtree(release / ".git")
    target = {"host": "bender", "sshTarget": "bender", "port": 22, "local": True}
    assert PiTransport().host_code_unchanged(target, str(release), world.old, world.new) is None


def test_ambient_git_dir_cannot_redirect_the_probe(tmp_path, monkeypatch):
    from herdr_engineering.fleet_rollout import PiTransport

    world = HostWorld(tmp_path, {"src/runtime/host/entry.ts": "changed"})
    release = world.stage_release(world.new, shallow=False)
    monkeypatch.setenv("GIT_DIR", str(world.source / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    target = {"host": "bender", "sshTarget": "bender", "port": 22, "local": True}
    assert PiTransport().host_code_unchanged(target, str(release), world.old, world.new) is False


def _pkg(**changes):
    return {"package.json": json.dumps({**PKG, **changes})}


@pytest.mark.parametrize(
    "changes", [{"scripts": {"test": "b", "test:coverage": "c"}}, {"devDependencies": {"x": "2"}}]
)
def test_package_json_ignored_keys_are_accepted(tmp_path, changes):
    world, state = _host_result(tmp_path, _pkg(**changes), "old", stage_old=True)
    assert state["status"] != "bootstrap_required"
    assert state["hostAcceptance"]["hostCommit"] == world.old
    assert state["hostAcceptance"]["packageJsonIgnoredKeys"] == ["devDependencies", "scripts"]


@pytest.mark.parametrize(
    "changes", [{"pi": {"extensions": ["./other.ts"]}}, {"dependencies": {"y": "2"}}]
)
def test_package_json_other_keys_need_bootstrap(tmp_path, changes):
    _, state = _host_result(tmp_path, _pkg(**changes), "old", stage_old=True)
    assert state["status"] == "bootstrap_required"


def test_invalid_package_json_on_one_side_needs_bootstrap(tmp_path):
    _, state = _host_result(tmp_path, {"package.json": "{not json"}, "old", stage_old=True)
    assert state["status"] == "bootstrap_required"


class LoadedHostWire(Wire):
    """bender's list misses replies like a loaded host: the first `misses` lists are unreachable."""

    def __init__(self, *, misses=0, error="session_unresponsive"):
        super().__init__()
        self.offline.clear()
        self.misses = misses
        self.error = error
        self.lists = 0
        self.duplicate = False

    def sessions(self, target, root):
        rows = super().sessions(target, root)
        if target["host"] != "bender":
            return rows
        self.lists += 1
        if self.lists <= self.misses:
            return [
                {
                    "descriptor": copy.deepcopy(rows[0]["descriptor"]),
                    "reachable": False,
                    "error": self.error,
                }
            ]
        if self.duplicate:
            rows.append(copy.deepcopy(rows[0]))
        return rows


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr("herdr_engineering.fleet_rollout._UNREACHABLE_BACKOFF_SECONDS", (0, 0))


def _bender(report):
    return report["hosts"]["bender"]["sessions"]["bender-conversation"]


def test_transient_unresponsive_row_keeps_a_complete_session_complete(tmp_path, no_backoff):
    store, plan = setup_rollout(tmp_path)
    wire = LoadedHostWire()
    mission = wire.rows["bender"]["reply"]["data"]["missions"][0]
    mission.update(status="COMPLETE", resumeEligible=False)
    done = apply(store, plan, wire)
    assert _bender(done)["status"] == "complete"
    wire.misses = wire.lists + 100
    after = apply(store, plan, wire)
    session = _bender(after)
    assert session["status"] == "complete"
    assert session["lastUnreachableAt"]
    assert "session_unresponsive" in session["note"]
    assert "error" not in session
    assert after["hosts"]["bender"]["status"] == "complete"


def test_transiently_unreachable_pending_session_is_not_blocked(tmp_path, no_backoff):
    store, plan = setup_rollout(tmp_path)
    wire = LoadedHostWire(misses=100, error="timeout")
    report = apply(store, plan, wire)
    session = _bender(report)
    assert session["status"] == "pending"
    assert session["lastUnreachableAt"]
    assert report["hosts"]["bender"]["status"] == "pending"
    assert "error" not in report["hosts"]["bender"]
    wire.misses = 0
    recovered = apply(store, plan, wire)
    assert _bender(recovered)["status"] == "awaiting_progress"


def test_two_reachable_rows_for_one_session_stay_blocked(tmp_path, no_backoff):
    store, plan = setup_rollout(tmp_path)
    wire = LoadedHostWire()
    wire.duplicate = True
    report = apply(store, plan, wire)
    assert _bender(report)["status"] == "blocked"
    assert "ambiguous" in _bender(report)["error"]
    assert report["hosts"]["bender"]["status"] == "blocked"


def test_in_pass_retry_recovers_when_the_second_list_succeeds(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = LoadedHostWire(misses=1)
    report = apply(store, plan, wire)
    session = _bender(report)
    assert session["status"] == "awaiting_progress"
    assert "lastUnreachableAt" not in session
    assert wire.lists >= 2


def test_all_process_gone_rows_end_the_session_without_counting_a_success(tmp_path, no_backoff):
    store, plan = setup_rollout(tmp_path)
    wire = LoadedHostWire(misses=100, error="session_process_gone")
    report = apply(store, plan, wire)
    session = _bender(report)
    assert session["status"] == "ended"
    assert session["endedAt"]
    assert "error" not in session
    assert report["hosts"]["bender"]["endedSessions"] == ["bender-conversation"]
    assert report["hosts"]["bender"]["status"] != "blocked"
    assert not [m for m in wire.mutations if m[0] == "bender"]
    # The same conversation answering again is picked back up.
    wire.misses = 0
    back = apply(store, plan, wire)
    assert _bender(back)["status"] == "awaiting_progress"


class VanishingWire(Wire):
    """beast's second session leaves the native inventory; its rows may report an error."""

    def __init__(self, error=None):
        super().__init__()
        self.offline.clear()
        self.error = error
        self.present = True

    def native(self, target):
        rows = super().native(target)
        if target["host"] == "beast" and self.present:
            rows.append(
                {
                    "agent": "pi",
                    "pane_id": "pane-2",
                    "terminal_id": "terminal-2",
                    "revision": 5,
                    "state_change_seq": 1,
                    "agent_session": {"value": "second-conversation"},
                    "session": "main",
                }
            )
        return rows

    def sessions(self, target, root):
        rows = super().sessions(target, root)
        if target["host"] == "beast":
            second = copy.deepcopy(rows[0])
            second["descriptor"].update(sessionId="second-conversation", pid=43)
            if self.present:
                rows.append(second)
            elif self.error:
                second.update(reachable=False, error=self.error)
                second.pop("reply")
                rows.append(second)
        return rows


@pytest.mark.parametrize("error", ["session_process_gone", None])
def test_session_that_left_the_native_inventory_has_ended(tmp_path, no_backoff, error):
    store, plan = setup_rollout(tmp_path)
    wire = VanishingWire(error)
    first = apply(store, plan, wire)
    assert first["hosts"]["beast"]["sessions"]["second-conversation"]["status"] != "ended"
    wire.present = False
    after = apply(store, plan, wire)
    beast = after["hosts"]["beast"]
    assert beast["sessions"]["second-conversation"]["status"] == "ended"
    assert beast["endedSessions"] == ["second-conversation"]
    assert not any("missing from native" in e["error"] for e in beast["coverageErrors"])
    assert "hostLevelError" not in beast


class ExitedButListedWire(VanishingWire):
    """The process exits but its terminal stays in the native inventory."""

    def native(self, target):
        present, self.present = self.present, True
        try:
            return super().native(target)
        finally:
            self.present = present


@pytest.mark.parametrize("wire_type", [VanishingWire, ExitedButListedWire])
def test_later_passes_keep_an_ended_sessions_history(tmp_path, no_backoff, wire_type):
    store, plan = setup_rollout(tmp_path)
    wire = wire_type("session_process_gone")
    before = apply(store, plan, wire)["hosts"]["beast"]["sessions"]["second-conversation"]
    wire.present = False
    ended = apply(store, plan, wire)["hosts"]["beast"]["sessions"]["second-conversation"]
    again = apply(store, plan, wire)["hosts"]["beast"]["sessions"]["second-conversation"]
    assert again["status"] == "ended"
    assert again["lastStatus"] == before["status"] != "ended"
    assert again["endedAt"] == ended["endedAt"]


def test_unresponsive_session_missing_from_native_is_not_an_error(tmp_path, no_backoff):
    store, plan = setup_rollout(tmp_path)
    wire = VanishingWire("session_unresponsive")
    before = apply(store, plan, wire)["hosts"]["beast"]["sessions"]["second-conversation"]
    wire.present = False
    beast = apply(store, plan, wire)["hosts"]["beast"]
    session = beast["sessions"]["second-conversation"]
    assert session["status"] == before["status"]
    assert session["lastUnreachableAt"]
    assert "hostLevelError" not in beast


@pytest.mark.parametrize("new_pid", [43, 42])
def test_revived_session_restarts_maintenance_instead_of_reusing_old_receipts(
    tmp_path, no_backoff, new_pid
):
    store, plan = setup_rollout(tmp_path)
    wire = LoadedHostWire()
    first = apply(store, plan, wire)
    old = _bender(first)
    assert old["prepared"] is True and old["loaded"]["commit"] == SHA
    old_operations = copy.deepcopy(old["operations"])
    assert wire.rows["bender"]["descriptor"]["instanceId"] == "bender-instance-new"

    wire.misses, wire.error = wire.lists + 100, "session_process_gone"
    ended = _bender(apply(store, plan, wire))
    assert ended["status"] == "ended"

    # The same conversation resumes in a new process still on the old runtime commit.
    wire.misses = 0
    wire.rows["bender"] = wire.row("bender")
    wire.rows["bender"]["descriptor"].update(pid=new_pid, instanceId="bender-instance-b")
    calls_before = len(wire.calls)
    revived = _bender(apply(store, plan, wire))

    new_calls = wire.calls[calls_before:]
    assert [c["action"] for c in new_calls if c["action"] in ("prepare", "reload")] == [
        "prepare",
        "reload",
    ]
    old_ids = {op["request"]["operationId"] for op in old_operations.values()}
    assert not {c["operationId"] for c in new_calls} & old_ids
    assert {op["request"]["operationId"] for op in revived["operations"].values()}.isdisjoint(
        old_ids
    )
    assert revived["pid"] == new_pid
    assert revived["loaded"]["commit"] == SHA
    assert wire.rows["bender"]["reply"]["data"]["runtime"]["commit"] == SHA
    assert revived["previousIncarnations"] == [
        {
            "pid": 42,
            "instanceId": "bender-instance-new",
            "endedAt": ended["endedAt"],
            "lastStatus": old["status"],
        }
    ]


# --- #844: convergence -------------------------------------------------------


def test_interactive_busy_resume_skip_retries_next_pass(tmp_path):
    """A busy interactive session is a not-yet, not an operator blocker: the next pass
    re-issues the resume with a fresh operation instead of parking the rollout blocked."""
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    original = wire.maintenance
    attempts = []

    def interactive_busy_once(target, root, instance, request):
        if request["action"] == "resume":
            attempts.append(request["operationId"])
            if len(attempts) == 1:
                return {
                    "maintenance": {
                        "operationId": request["operationId"],
                        "action": "resume",
                        "status": "skipped",
                        "result": {
                            "status": "skipped",
                            "code": "INTERACTIVE_BUSY",
                            "reason": "interactive session is busy or idle state is unknown",
                            "missionId": "M1",
                        },
                    }
                }
        return original(target, root, instance, request)

    wire.maintenance = interactive_busy_once
    first = apply(store, plan, wire)
    state = first["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] in ("pending", "awaiting_progress")
    assert state["status"] != "blocked"
    second = apply(store, plan, wire)
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert (
        second["hosts"]["bender"]["sessions"]["bender-conversation"]["status"]
        == "awaiting_progress"
    )


def test_bootstrap_required_records_operator_next_step(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.rows["bender"]["reply"]["data"]["runtime"]["hostCommit"] = "b" * 40
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]["sessions"]["bender-conversation"]
    assert state["status"] == "bootstrap_required"
    next_step = state.get("nextStep", "")
    assert "bender" in next_step
    assert SHA in next_step
    # The next step survives in durable state, not just in the report.
    reread = store.read(plan["id"])
    assert (
        reread["hosts"]["bender"]["sessions"]["bender-conversation"]["nextStep"] == next_step
    )


def _make_plan(store, revision, *, status, created_at, hosts=("bender",)):
    from herdr_engineering.fleet_rollout import create_rollout

    plan = create_rollout(
        store,
        revision,
        [{"host": h, "sshTarget": h, "port": 22, "local": False} for h in hosts],
        inventory=store.root.parent / "inventory.yml",
    )
    if status != "planned" or created_at:
        plan = store.read(plan["id"])
        plan["status"] = status
        if created_at:
            plan["createdAt"] = created_at
        store.write(plan)
    return plan


def test_latest_unfinished_prefers_newest_and_skips_settled(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore, latest_unfinished, list_rollouts

    store = RolloutStore(tmp_path / "state")
    assert latest_unfinished(store) is None  # no state directory at all
    rev_a = "1" * 40
    rev_b = "2" * 40
    old_complete = _make_plan(store, rev_a, status="complete", created_at="2026-11-01T00:00:00+00:00")
    old_abandoned = _make_plan(store, rev_a, status="abandoned", created_at="2026-11-05T00:00:00+00:00")
    newer = _make_plan(store, rev_b, status="pending", created_at="2026-11-10T00:00:00+00:00")
    assert latest_unfinished(store)["id"] == newer["id"]
    other = _make_plan(store, store.read(newer["id"])["revision"], status="abandoned",
                       created_at="2026-11-11T00:00:00+00:00")
    assert latest_unfinished(store)["id"] == newer["id"]
    plan = store.read(newer["id"])
    plan["status"] = "complete"
    store.write(plan)
    assert latest_unfinished(store) is None
    assert {old_complete["id"], old_abandoned["id"], newer["id"], other["id"]} == {
        p["id"] for p in list_rollouts(store)
    }


def test_latest_unfinished_tie_breaks_deterministically_and_fails_closed(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore, latest_unfinished

    store = RolloutStore(tmp_path / "state")
    a = _make_plan(store, "3" * 40, status="planned", created_at="2026-11-10T00:00:00+00:00")
    b = _make_plan(store, "4" * 40, status="planned", created_at="2026-11-10T00:00:00+00:00")
    first = latest_unfinished(store)
    second = latest_unfinished(store)
    assert first["id"] == second["id"]
    assert first["id"] == max(a["id"], b["id"])
    (store.root / ("f" * 32 + ".json")).write_text("not json")
    try:
        with pytest.raises(ValueError):
            latest_unfinished(store)
    finally:
        (store.root / ("f" * 32 + ".json")).unlink()


def test_pin_roundtrip_env_override_and_rejects_bad_values(tmp_path, monkeypatch):
    from herdr_engineering.fleet_rollout import read_pin, write_pin

    monkeypatch.delenv("HERDR_PI_ROLLOUT_REVISION", raising=False)
    pin = tmp_path / "pin"
    assert read_pin(pin) is None
    write_pin(SHA, pin)
    assert read_pin(pin) == SHA
    assert (pin).stat().st_mode & 0o777 == 0o600
    for bad in ("abc", "B" * 40, SHA + "0"):
        with pytest.raises(ValueError):
            write_pin(bad, pin)
        assert read_pin(pin) == SHA  # a rejected write never clobbers the pin
        pin.write_text(bad + "\n")
        with pytest.raises(ValueError):
            read_pin(pin)  # an invalid on-disk pin fails closed too
        write_pin(SHA, pin)
    other = "5" * 40
    write_pin(other, pin)
    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", SHA)
    assert read_pin(pin) == SHA  # the env pin outranks the file
    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", "not-a-sha")
    try:
        with pytest.raises(ValueError):
            read_pin(pin)
    finally:
        monkeypatch.delenv("HERDR_PI_ROLLOUT_REVISION")
    assert read_pin(pin) == other


def test_resolve_plan_revision_prefers_explicit_then_pin(tmp_path, monkeypatch):
    from herdr_engineering.fleet_rollout import resolve_plan_revision

    monkeypatch.delenv("HERDR_PI_ROLLOUT_REVISION", raising=False)
    pin = tmp_path / "pin"
    with pytest.raises(ValueError, match="pi-rollout-revision"):
        resolve_plan_revision(None, pin)
    other = "6" * 40
    write = __import__("herdr_engineering.fleet_rollout", fromlist=["write_pin"]).write_pin
    write(other, pin)
    assert resolve_plan_revision(None, pin) == other
    assert resolve_plan_revision(SHA, pin) == SHA
    monkeypatch.setenv("HERDR_PI_ROLLOUT_REVISION", "7" * 40)
    assert resolve_plan_revision(None, pin) == "7" * 40
    with pytest.raises(ValueError, match="40-character commit SHA"):
        resolve_plan_revision("bad", pin)


def test_abandon_settles_and_complete_cannot_be_abandoned(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore, abandon_rollout, latest_unfinished

    store = RolloutStore(tmp_path / "state")
    plan = _make_plan(store, "8" * 40, status="pending", created_at="2026-11-01T00:00:00+00:00")
    abandoned = abandon_rollout(store, plan["id"], reason="superseded by pinned revision")
    assert abandoned["status"] == "abandoned"
    assert abandoned["abandonReason"] == "superseded by pinned revision"
    assert "abandonedAt" in abandoned
    assert latest_unfinished(store) is None
    with pytest.raises(ValueError):
        abandon_rollout(store, plan["id"])
    done = _make_plan(store, "9" * 40, status="complete", created_at="2026-11-02T00:00:00+00:00")
    with pytest.raises(ValueError):
        abandon_rollout(store, done["id"])


def test_apply_and_run_refuse_an_abandoned_plan(tmp_path):
    """An abandoned plan is settled; reconciling it would silently un-abandon it."""
    from herdr_engineering.fleet_rollout import (
        RolloutStore,
        abandon_rollout,
        apply_rollout,
        run_rollout,
    )

    store = RolloutStore(tmp_path / "state")
    plan = _make_plan(store, "8" * 40, status="pending", created_at="2026-11-01T00:00:00+00:00")
    abandon_rollout(store, plan["id"], reason="superseded")
    with pytest.raises(ValueError, match="abandoned"):
        apply_rollout(store, plan["id"])
    with pytest.raises(ValueError, match="abandoned"):
        run_rollout(store, plan["id"], max_passes=1)
    assert store.read(plan["id"])["status"] == "abandoned"  # still settled, never reopened


def test_prune_judges_abandoned_plans_by_abandoned_time(tmp_path):
    """A freshly abandoned but old plan keeps its audit window; abandonedAt wins (#844)."""
    from datetime import UTC, datetime

    from herdr_engineering.fleet_rollout import (
        RolloutStore,
        abandon_rollout,
        list_rollouts,
        prune_settled,
    )

    store = RolloutStore(tmp_path / "state")
    plan = _make_plan(store, "8" * 40, status="pending", created_at="2026-09-01T00:00:00+00:00")
    # Abandoned today, even though created two months ago.
    abandon_rollout(store, plan["id"], reason="superseded")
    settled = store.read(plan["id"])
    settled["abandonedAt"] = "2026-11-16T00:00:00+00:00"
    store.write(settled)
    pruned = prune_settled(store, older_than_days=30, now=datetime(2026, 11, 17, tzinfo=UTC))
    assert pruned == []  # abandonedAt is within the horizon, so the record stays
    assert {p["id"] for p in list_rollouts(store)} == {plan["id"]}
    # Past the horizon measured from abandonedAt, it is finally pruned.
    pruned = prune_settled(store, older_than_days=30, now=datetime(2026, 12, 20, tzinfo=UTC))
    assert [p["id"] for p in pruned] == [plan["id"]]
    assert list_rollouts(store) == []


def test_prune_settled_deletes_only_old_settled_records(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore, list_rollouts, prune_settled

    store = RolloutStore(tmp_path / "state")
    old_complete = _make_plan(store, "a" * 39 + "b", status="complete",
                              created_at="2026-10-01T00:00:00+00:00")
    recent_complete = _make_plan(store, "a" * 39 + "c", status="complete",
                                 created_at="2026-11-15T00:00:00+00:00")
    old_pending = _make_plan(store, "a" * 39 + "d", status="pending",
                             created_at="2026-10-01T00:00:00+00:00")
    # A recently passed runner keeps an old plan alive.
    old_runner = _make_plan(store, "a" * 39 + "e", status="complete",
                            created_at="2026-10-01T00:00:00+00:00")
    plan = store.read(old_runner["id"])
    plan["runner"] = {"status": "complete", "lastPassAt": "2026-11-16T00:00:00+00:00"}
    store.write(plan)
    from datetime import UTC, datetime

    pruned = prune_settled(store, older_than_days=30, now=datetime(2026, 11, 17, tzinfo=UTC))
    assert [p["id"] for p in pruned] == [old_complete["id"]]
    remaining = {p["id"] for p in list_rollouts(store)}
    assert remaining == {recent_complete["id"], old_pending["id"], old_runner["id"]}
    assert not (store.root / (old_complete["id"] + ".json")).exists()


def test_rollout_convergence_commands_are_registered():
    from herdr_engineering.cli import _build_parser

    parser = _build_parser()
    assert parser.parse_args(["fleet", "rollout", "latest"]).rollout_command == "latest"
    assert parser.parse_args(["fleet", "rollout", "abandon", "--id", "1" * 32]).rollout_command == "abandon"
    assert parser.parse_args(["fleet", "rollout", "prune", "--older-than-days", "7"]).older_than_days == 7
    # --pi-revision is optional: the pin is the fallback target.
    assert parser.parse_args(["fleet", "rollout", "plan"]).pi_revision is None


def test_rollout_convergence_handlers_are_wired(tmp_path, monkeypatch, capsys):
    """The new subcommands must reach their functions, not fall through to store.read (#844).

    Parsing alone proved nothing: the handler dispatched only plan/apply/run and sent
    latest/abandon/prune to `store.read(args.id)`, which crashed or no-op'd.
    """
    import json as _json

    from herdr_engineering.cli import _build_parser, _cmd_fleet_rollout
    from herdr_engineering.fleet_rollout import RolloutStore

    monkeypatch.delenv("HERDR_PI_ROLLOUT_REVISION", raising=False)
    # Point HOME at a pin-less temp dir: read_pin() otherwise falls back to the real
    # ~/.config/herdr-engineering/pi-rollout-revision, making the fail-closed plan
    # assertion host-dependent (a pinned controller would plan and exit 0).
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    state = str(tmp_path / "state")
    store = RolloutStore(tmp_path / "state")

    def run(*argv):
        code = _cmd_fleet_rollout(_build_parser().parse_args(["fleet", "rollout", *argv]))
        return code, _json.loads(capsys.readouterr().out)

    # latest: no unfinished rollout -> a clean "none" outcome, not an AttributeError.
    code, out = run("latest", "--state", state)
    assert code == 0 and out["status"] == "none"

    # plan without --pi-revision and no pin -> fails closed with the pin hint, no traceback.
    code, out = run("plan", "--state", state)
    assert code == 1 and "pi-rollout-revision" in out["error"]

    # A real unfinished plan is then found by latest, abandoned, and pruned.
    plan = _make_plan(store, "3" * 40, status="pending",
                      created_at="2026-10-01T00:00:00+00:00")
    code, out = run("latest", "--state", state)
    assert code == 0 and out["id"] == plan["id"]

    code, out = run("abandon", "--id", plan["id"], "--reason", "superseded", "--state", state)
    assert code == 0 and out["status"] == "abandoned" and out["abandonReason"] == "superseded"

    code, out = run("latest", "--state", state)
    assert code == 0 and out["status"] == "none"  # abandoned no longer counts as unfinished

    # The horizon protects a freshly-abandoned record...
    code, out = run("prune", "--older-than-days", "30", "--state", state)
    assert code == 0 and out["pruned"] == []
    # ...and the prune handler really deletes once past it (older-than-days 0).
    code, out = run("prune", "--older-than-days", "0", "--state", state)
    assert code == 0 and out["pruned"][0]["id"] == plan["id"]


def test_prune_horizon_is_bounded(tmp_path):
    """A negative horizon would delete every settled record; a huge one would overflow."""
    from herdr_engineering.fleet_rollout import RolloutStore, prune_settled

    store = RolloutStore(tmp_path / "state")
    for bad in (-1, 3651, 10**9):
        with pytest.raises(ValueError):
            prune_settled(store, older_than_days=bad)


def test_retire_identityless_refuses_abandoned_rollout(tmp_path):
    """An abandoned rollout is settled; retiring identities must not reopen it."""
    from herdr_engineering.fleet_rollout import RolloutStore, abandon_rollout, retire_identityless

    store = RolloutStore(tmp_path / "state")
    plan = _make_plan(store, "1" * 40, status="pending", created_at="2026-11-01T00:00:00+00:00")
    abandon_rollout(store, plan["id"], reason="superseded")
    with pytest.raises(ValueError, match="abandoned"):
        retire_identityless(store, plan["id"])


def test_apply_and_run_refuse_abandoned_rollouts(tmp_path):
    """Abandoned means settled: no action entry point may silently reopen the rollout."""
    from herdr_engineering.fleet_rollout import (
        RolloutStore,
        abandon_rollout,
        apply_rollout,
        run_rollout,
    )

    store = RolloutStore(tmp_path / "state")
    plan = _make_plan(store, "1" * 40, status="pending", created_at="2026-11-01T00:00:00+00:00")
    abandon_rollout(store, plan["id"], reason="superseded")
    for action in (apply_rollout, run_rollout):
        with pytest.raises(ValueError, match="abandoned"):
            action(store, plan["id"])
    assert store.read(plan["id"])["status"] == "abandoned"  # untouched


# ---- rollout correctness fixes ----------------------------------------------------------


ANSIBLE_RECAP = (
    "PLAY RECAP *****\nbender : ok=12 changed=1 unreachable=0 failed=1 skipped=0 rescued=0 ignored=0\n"
)


def test_ansible_recap_unreachable_zero_is_not_an_offline_failure(tmp_path):
    from herdr_engineering.fleet_rollout import _automatic_blocker, _offline_failure

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.stage = lambda revision, *, host, inventory: {
        "ok": False,
        "rc": 2,
        "stdout": ANSIBLE_RECAP,
        "stderr": "",
    }
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]
    assert state["status"] == "pending" and state["error"] == "staging unavailable"
    assert _offline_failure(state) is False
    assert _automatic_blocker(result) is not None


@pytest.mark.parametrize("rc", [4, 124, 255])
def test_transport_return_codes_still_mean_offline(rc):
    from herdr_engineering.fleet_rollout import _offline_failure

    assert _offline_failure({"staging": {"rc": rc, "stdout": ANSIBLE_RECAP}}) is True


def _stale_predecessor_wire():
    """The pane's native reference still names a dead conversation; a live Pi runs in the pane."""
    wire = Wire()
    wire.offline.clear()
    native = {
        "agent": "pi",
        "pane_id": "pane-1",
        "terminal_id": "terminal-1",
        "revision": 8,
        "state_change_seq": 3,
        "agent_session": {"value": "bender-dead"},
    }
    wire.native = lambda target: [copy.deepcopy(native)] if target["host"] == "bender" else []
    live = wire.rows["bender"]
    live["descriptor"]["sessionId"] = "bender-live"
    live["reply"]["data"].update(pid=42, instanceId="bender-instance", sessionId="bender-live")
    dead = copy.deepcopy(live)
    dead["descriptor"].update(sessionId="bender-dead", pid=41, instanceId="bender-old")
    dead.update(reachable=False, error="session_process_gone", reply={})
    original = wire.sessions
    wire.sessions = lambda target, root: original(target, root) + (
        [copy.deepcopy(dead)] if target["host"] == "bender" else []
    )
    wire.process_info = lambda target, pane: {
        "pane_id": pane,
        "foreground_process_group_id": 42,
        "foreground_processes": [{"pid": 42, "name": "pi"}],
        "shell_pid": 40,
    }
    return wire


def test_dead_predecessor_registration_falls_back_to_the_live_foreground_session(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = _stale_predecessor_wire()
    result = apply(store, plan, wire)
    bender = result["hosts"]["bender"]
    live = bender["sessions"]["bender-live"]
    assert live["identityProof"]["source"] == "verified_foreground_pid"
    assert live["status"] != "ended"
    assert wire.mutations, "the live Pi session must be prepared and reloaded"
    assert bender["status"] != "complete" or live["status"] == "complete"


def test_host_with_no_pi_sessions_is_settled_complete_with_a_reason(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.native = lambda target: []
    wire.sessions = lambda target, root: []
    result = apply(store, plan, wire)
    for host in ("bender", "beast"):
        state = result["hosts"][host]
        assert state["status"] == "complete", state.get("error")
        assert state["sessions"] == {}
        assert "no Pi sessions" in state["statusReason"]
        assert state["sourceRoot"].endswith(plan["revision"])
        assert "error" not in state
    assert result["status"] == "complete"


def test_live_pi_row_outside_the_native_inventory_blocks_the_empty_host_settle(tmp_path):
    """A Pi herdr never tagged (or running outside a pane) answers on its control socket."""
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.native = lambda target: []
    result = apply(store, plan, wire)
    for host in ("bender", "beast"):
        state = result["hosts"][host]
        assert state["status"] == "blocked"
        assert "no native Pi sessions; expected coverage unverified" in state["error"]
        assert "statusReason" not in state
    assert result["status"] != "complete"
    assert not wire.mutations


def _only_row(wire, **changes):
    base = wire.row("bender")
    base.update(changes)
    wire.sessions = lambda target, root: [copy.deepcopy(base)]


def test_unresponsive_but_live_pi_row_also_blocks_the_empty_host_settle(tmp_path):
    """A Pi that is alive but did not answer (not provably gone) is not 'nothing to reload'."""
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.native = lambda target: []
    _only_row(wire, reachable=False, error="control socket timed out")
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]
    assert state["status"] == "blocked"
    assert "expected coverage unverified" in state["error"]
    assert not wire.mutations


def test_provably_dead_pi_row_does_not_block_the_empty_host_settle(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.native = lambda target: []
    _only_row(wire, reachable=False, error="session_process_gone")
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] == "complete"
    assert "nothing to reload" in result["hosts"]["bender"]["statusReason"]


def test_no_pi_sessions_does_not_hide_a_still_tracked_session(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    apply(store, plan, wire)
    wire.native = lambda target: []
    result = apply(store, plan, wire)
    assert "statusReason" not in result["hosts"]["bender"]


def test_delta_plan_covers_hosts_added_after_a_plan_settled(tmp_path):
    from herdr_engineering.fleet_rollout import delta_targets

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.native = lambda target: []
    wire.sessions = lambda target, root: []
    apply(store, plan, wire)
    assert store.read(plan["id"])["status"] == "complete"
    current = [
        {"host": h, "sshTarget": h, "port": 22, "local": False} for h in ("bender", "beast", "new")
    ]
    assert [t["host"] for t in delta_targets(store, SHA, current)] == ["new"]
    assert delta_targets(store, "c" * 40, current) == current  # nothing settled for that pin
    assert delta_targets(store, SHA, current[:2]) == []


def test_delta_plan_ignores_abandoned_plans(tmp_path):
    from herdr_engineering.fleet_rollout import abandon_rollout, delta_targets

    store, plan = setup_rollout(tmp_path)
    abandon_rollout(store, plan["id"])
    current = [{"host": "bender", "sshTarget": "bender", "port": 22, "local": False}]
    assert delta_targets(store, SHA, current) == current


def _fake_ansible_inventory(tmp_path, monkeypatch, hosts):
    resolved = {"herdr_fleet": {"hosts": list(hosts)}, "_meta": {"hostvars": {}}}
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "ansible-inventory"
    script.write_text("#!/bin/sh\ncat <<'JSON'\n" + json.dumps(resolved) + "\nJSON\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


def test_plan_host_flag_is_repeatable_and_plans_every_host(tmp_path, monkeypatch):
    from herdr_engineering.cli import _build_parser
    from herdr_engineering.fleet_rollout import inventory_targets

    args = _build_parser().parse_args(
        ["fleet", "rollout", "plan", "--pi-revision", SHA, "--host", "a", "--host", "b"]
    )
    assert args.host == ["a", "b"]
    _fake_ansible_inventory(tmp_path, monkeypatch, ["a", "b", "c"])
    assert [t["host"] for t in inventory_targets(tmp_path / "hosts.yml", args.host)] == ["a", "b"]
    assert [t["host"] for t in inventory_targets(tmp_path / "hosts.yml", "c")] == ["c"]


def test_plan_host_flag_rejects_duplicates_and_unknown_hosts(tmp_path, monkeypatch):
    from herdr_engineering.fleet_rollout import inventory_targets

    _fake_ansible_inventory(tmp_path, monkeypatch, ["a", "b"])
    with pytest.raises(ValueError, match="duplicate"):
        inventory_targets(tmp_path / "hosts.yml", ["a", "a"])
    with pytest.raises(ValueError, match="not in expected inventory"):
        inventory_targets(tmp_path / "hosts.yml", ["a", "zzz"])


@pytest.mark.parametrize("mode", [0o775, 0o777, 0o757])
def test_writable_by_others_state_directory_is_refused_on_every_path(tmp_path, mode):
    """Another user able to write the directory could plant a plan whose inventory is executed."""
    root = tmp_path / "state"
    root.mkdir()
    root.chmod(mode)
    from herdr_engineering.fleet_rollout import RolloutStore, latest_unfinished, list_rollouts

    store = RolloutStore(root)
    for call in (lambda: list_rollouts(store), lambda: latest_unfinished(store), lambda: store.lock().__enter__()):
        with pytest.raises(ValueError, match="private, owned directory"):
            call()
    assert root.stat().st_mode & 0o777 == mode  # refused, not silently repaired


def test_plan_file_owned_by_someone_else_is_not_trusted(tmp_path, monkeypatch):
    store, plan = setup_rollout(tmp_path)
    import os

    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    with pytest.raises(ValueError):
        store.read(plan["id"])


def test_existing_group_readable_state_directory_is_tightened_not_refused(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore

    root = tmp_path / "state"
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    with RolloutStore(root).lock():
        pass
    assert root.stat().st_mode & 0o777 == 0o700


def test_read_only_paths_never_change_state_directory_permissions(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore, latest_unfinished, list_rollouts

    store = RolloutStore(tmp_path / "state")
    plan = _make_plan(store, "1" * 40, status="pending", created_at="2026-11-01T00:00:00+00:00")
    store.root.chmod(0o755)
    assert [p["id"] for p in list_rollouts(store)] == [plan["id"]]
    assert latest_unfinished(store)["id"] == plan["id"]
    assert store.read(plan["id"])["id"] == plan["id"]
    assert store.root.stat().st_mode & 0o777 == 0o755  # looked at, not touched
    # The ownership and symlink refusals still hold on the read path.
    link = tmp_path / "link"
    link.symlink_to(store.root)
    with pytest.raises(ValueError, match="private"):
        list_rollouts(RolloutStore(link))


def test_symlinked_state_directory_is_still_refused(tmp_path):
    from herdr_engineering.fleet_rollout import RolloutStore

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "state"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="private"):
        RolloutStore(link)._directory()


def test_dirty_managed_release_is_a_blocked_host_with_a_next_step(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.stage = lambda revision, *, host, inventory: {
        "ok": False,
        "rc": 3,
        "code": "managed_release_dirty",
        "files": ["package.json", "notes.txt"],
        "error": "managed release is dirty: package.json, notes.txt; local work preserved",
    }
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]
    assert state["status"] == "blocked"
    assert "managed release is dirty: package.json, notes.txt; local work preserved" in state["error"]
    assert "nextStep" in state and "releases/" + SHA in state["nextStep"]
    from herdr_engineering.fleet_rollout import _automatic_blocker

    assert "dirty" in _automatic_blocker(result)


def test_missing_result_in_a_receipt_does_not_crash_the_session(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    original = wire.maintenance

    def maintenance(target, root, instance, request):
        reply = original(target, root, instance, request)
        for receipt in wire.receipts.values():
            receipt["maintenance"]["result"] = None
        return reply

    wire.maintenance = maintenance
    result = apply(store, plan, wire)
    assert result["hosts"]["bender"]["status"] in ("blocked", "pending")


def _predecessor(wire_mutator=None, *, dead_error="session_process_gone", **native_changes):
    wire = _stale_predecessor_wire()
    original_native = wire.native
    if native_changes:
        wire.native = lambda target: [
            {**row, **native_changes} for row in original_native(target)
        ]
    sessions = wire.sessions

    def with_error(target, root):
        rows = sessions(target, root)
        for row in rows:
            if row["descriptor"]["sessionId"] == "bender-dead":
                row["error"] = dead_error
        return rows

    wire.sessions = with_error
    if wire_mutator:
        wire_mutator(wire)
    return wire


def _unproven(wire, tmp_path):
    store, plan = setup_rollout(tmp_path)
    result = apply(store, plan, wire)
    bender = result["hosts"]["bender"]
    dead = bender["sessions"]["bender-dead"]
    assert dead["status"] != "ended", dead
    assert "endedAt" not in dead
    assert bender["status"] not in ("complete", "blocked"), bender
    assert not bender.get("coverageErrors")
    assert "hostLevelError" not in bender
    assert not [m for m in wire.mutations if m[0] == "bender"]
    return result


def test_stale_registration_without_a_revision_token_is_unproven_not_ended(tmp_path):
    def drop_tokens(wire):
        native = wire.native
        wire.native = lambda target: [
            {k: v for k, v in row.items() if k not in ("revision", "state_change_seq")}
            for row in native(target)
        ]

    _unproven(_predecessor(drop_tokens), tmp_path)


def test_stale_registration_with_invalid_pane_id_is_unproven_not_ended(tmp_path):
    _unproven(_predecessor(pane_id="bad pane!"), tmp_path)


def test_stale_registration_with_a_failing_process_query_is_unproven_not_blocking(tmp_path):
    def broken(wire):
        def process_info(target, pane):
            raise ConnectionError("ssh dropped")

        wire.process_info = process_info

    _unproven(_predecessor(broken), tmp_path)


def test_stale_registration_whose_pane_runs_an_unreachable_live_pi_is_unproven(tmp_path):
    def live_but_silent(wire):
        sessions = wire.sessions

        def unreachable(target, root):
            rows = sessions(target, root)
            for row in rows:
                if row["descriptor"]["sessionId"] == "bender-live":
                    row.update(reachable=False, error="session_unresponsive")
                    row.pop("reply", None)
            return rows

        wire.sessions = unreachable

    _unproven(_predecessor(live_but_silent), tmp_path)


@pytest.mark.parametrize(
    "processes", [[], [{"pid": 77, "name": "zsh"}]], ids=["empty_pane", "shell_only"]
)
def test_stale_registration_with_no_pi_process_in_the_pane_is_a_husk_and_ends(
    tmp_path, processes
):
    def husk(wire):
        wire.process_info = lambda target, pane: {
            "pane_id": pane,
            "foreground_processes": processes,
        }
        sessions = wire.sessions
        wire.sessions = lambda target, root: [
            r for r in sessions(target, root) if r["descriptor"]["sessionId"] != "bender-live"
        ]

    store, plan = setup_rollout(tmp_path)
    result = apply(store, plan, _predecessor(husk))
    assert result["hosts"]["bender"]["sessions"]["bender-dead"]["status"] == "ended"


def test_transiently_unreachable_native_session_never_queries_the_pane(tmp_path):
    def forbidden(wire):
        def process_info(target, pane):
            raise AssertionError("foreground proof must not run for a transient miss")

        wire.process_info = process_info

    store, plan = setup_rollout(tmp_path)
    wire = _predecessor(forbidden, dead_error="session_unresponsive")
    first = apply(store, plan, wire)
    dead = first["hosts"]["bender"]["sessions"]["bender-dead"]
    assert dead["status"] == "pending"
    assert dead["lastUnreachableAt"]
    assert not first["hosts"]["bender"].get("coverageErrors")
    assert first["hosts"]["bender"]["status"] != "complete"


def test_dirty_release_error_is_sanitised_before_it_is_stored(tmp_path):
    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.stage = lambda revision, *, host, inventory: {
        "ok": False,
        "rc": 3,
        "code": "managed_release_dirty",
        "files": ["a"],
        "error": "managed release is dirty: \x1b[31mevil\x1b[0m\nINJECTED\x07; local work preserved",
    }
    state = apply(store, plan, wire)["hosts"]["bender"]
    assert state["status"] == "blocked"
    assert not any(ord(c) < 32 or ord(c) == 127 for c in state["error"])
    assert "\x1b" not in state["error"] and "[31m" not in state["error"]
    assert "evil" in state["error"]


@pytest.mark.parametrize(
    "text",
    [
        "ssh: connect to host bender port 22: Network is unreachable",
        "ssh: connect to host bender port 22: Host is unreachable",
        "ssh: connect to host bender port 22: No route to host",
        "ssh: connect to host bender port 22: Connection timed out",
    ],
)
@pytest.mark.parametrize("field", ["state", "staging"])
def test_ssh_transport_text_means_offline_without_a_return_code(text, field):
    from herdr_engineering.fleet_rollout import _offline_failure

    state = {"error": text} if field == "state" else {"staging": {"rc": 2, "error": text}}
    assert _offline_failure(state) is True


def test_ansible_recap_and_its_unreachable_counter_stay_online():
    from herdr_engineering.fleet_rollout import _offline_failure

    state = {"error": "staging unavailable", "staging": {"rc": 2, "stdout": ANSIBLE_RECAP}}
    assert _offline_failure(state) is False
    assert _offline_failure({"error": "unreachable=0 failed=1"}) is False


def test_dirty_release_filenames_never_read_as_an_offline_marker(tmp_path):
    from herdr_engineering.fleet_rollout import _automatic_blocker, _offline_failure

    store, plan = setup_rollout(tmp_path)
    wire = Wire()
    wire.offline.clear()
    wire.stage = lambda revision, *, host, inventory: {
        "ok": False,
        "rc": 3,
        "code": "managed_release_dirty",
        "files": ["offline", "timed out.txt", "No route to host"],
        "error": "managed release is dirty: offline, timed out.txt, No route to host; "
        "local work preserved",
    }
    result = apply(store, plan, wire)
    state = result["hosts"]["bender"]
    assert state["status"] == "blocked" and state["blockCode"] == "managed_release_dirty"
    assert _offline_failure(state) is False
    assert "dirty" in _automatic_blocker(result)
    # Clearing the block on a later successful pass drops the flag with the error.
    wire.stage = Wire().stage
    again = apply(store, plan, wire)
    assert "blockCode" not in again["hosts"]["bender"]


def test_prune_keeps_the_settled_plans_that_cover_the_pinned_revision(tmp_path):
    """Pruning the old full plan would make a small later delta plan look like the whole fleet."""
    from datetime import UTC, datetime

    from herdr_engineering.fleet_rollout import RolloutStore, delta_targets, prune_settled

    store = RolloutStore(tmp_path / "state")
    full = _make_plan(store, SHA, status="complete", created_at="2026-08-01T00:00:00+00:00",
                      hosts=("a", "b"))
    redundant = _make_plan(store, SHA, status="complete", created_at="2026-08-02T00:00:00+00:00",
                           hosts=("a",))
    _make_plan(store, SHA, status="complete", created_at="2026-11-20T00:00:00+00:00",
               hosts=("c",))
    other = _make_plan(store, "d" * 40, status="complete", created_at="2026-08-01T00:00:00+00:00")
    pruned = prune_settled(store, older_than_days=30, now=datetime(2026, 11, 24, tzinfo=UTC),
                           keep_revisions={SHA})
    assert {p["id"] for p in pruned} == {redundant["id"], other["id"]}
    assert (store.root / (full["id"] + ".json")).exists()
    current = [{"host": h, "sshTarget": h, "port": 22, "local": False} for h in "abc"]
    assert delta_targets(store, SHA, current) == []
    # Without the pin's protection the old behaviour is still available.
    again = prune_settled(store, older_than_days=30, now=datetime(2026, 11, 24, tzinfo=UTC))
    assert {p["id"] for p in again} == {full["id"]}
    assert [t["host"] for t in delta_targets(store, SHA, current)] == ["a", "b"]
