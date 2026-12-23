"""Tests for the one-command fleet onboarding (herdr_engineering/fleet.py)."""
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from herdr_engineering import fleet
from herdr_engineering.fleet import LAUNCHD_LABEL

REVISION = "a" * 40
GATE_CHECKSUM = hashlib.md5(b"test gate").hexdigest()
STATUS = {"rc": 0, "hosts": [
    {"host": host, "revision": REVISION, "herdr_eng": "herdr-eng 0.1.0",
     "build_gate": GATE_CHECKSUM, "agent": "active"} for host in ["fry", "mac"]]}


def _success(cmd, **kwargs):
    if "--porcelain" in cmd:
        return 0, "", ""
    if "--show-current" in cmd:
        return 0, "main", ""
    if "rev-list" in cmd:
        return 0, "0", ""
    if "rev-parse" in cmd:
        return 0, REVISION, ""
    return 0, "ok", ""


def _fake_repo(tmp_path):
    inv = tmp_path / "ansible" / "inventory" / "hosts.yml"
    inv.parent.mkdir(parents=True)
    inv.write_text(
        "all:\n  children:\n    herdr_fleet:\n      children:\n"
        "        linux:\n          hosts:\n            fry: {}\n"
        "        macos:\n          hosts:\n            mac: {}\n"
    )
    (tmp_path / "ansible" / "playbooks").mkdir(parents=True)
    (tmp_path / "ansible" / "tasks").mkdir(parents=True)
    (tmp_path / "deploy/pi-build-gate").mkdir(parents=True)
    (tmp_path / "deploy/pi-build-gate/build-gate.ts").write_text("test gate")
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text("[project]\nname='herdr-engineering'\n")
    return tmp_path


@patch("herdr_engineering.fleet._run")
def test_fleet_join_attaches_provisions_verifies(mock_run, tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(repo))

    # _run returns (rc, stdout, stderr) for ansible-playbook invocations.
    mock_run.return_value = (0, "ok", "")

    class FakeAdapter:
        def __init__(self, herdr_bin="herdr"):
            pass
        def add_machine(self, **kw):
            self.called = kw

    with patch("herdr_engineering.fleet.NativeHerdrAdapter", FakeAdapter), \
            patch("herdr_engineering.fleet.devfabric_leases",
                  return_value=[{"machine_id": "newbox", "target": "newbox"}]):
        rep = fleet.fleet_join(ssh_target="newbox.tail.ts.net", label="newbox",
                               ansible_host="newbox.tail.ts.net", user="alice")

    assert rep["steps"]["herdr_attach"]["ok"] is True
    assert rep["steps"]["inventory"]["added"] is True
    assert rep["registered"] is True
    assert rep["ok"] is True
    # playbook invoked with the host limit
    join_cmd = mock_run.call_args[0][0]
    assert any("fleet-sync.yml" in str(a) for a in join_cmd)
    assert "-l" in join_cmd and join_cmd[join_cmd.index("-l") + 1] == "newbox"


@patch("herdr_engineering.fleet._run")
def test_fleet_join_attach_failure_aborts(mock_run, tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(repo))

    class FakeAdapter:
        def __init__(self, herdr_bin="herdr"):
            pass
        def add_machine(self, **kw):
            raise RuntimeError("boom")

    with patch("herdr_engineering.fleet.NativeHerdrAdapter", FakeAdapter):
        rep = fleet.fleet_join(ssh_target="x", label="x")
    assert rep["ok"] is False
    assert "herdr attach failed" in rep["errors"][0]
    # provisioning should not run if attach failed
    mock_run.assert_not_called()


@patch("herdr_engineering.fleet._run")
def test_fleet_join_idempotent_inventory(mock_run, tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(repo))
    mock_run.return_value = (0, "ok", "")

    class FakeAdapter:
        def __init__(self, herdr_bin="herdr"):
            pass
        def add_machine(self, **kw):
            pass

    with patch("herdr_engineering.fleet.NativeHerdrAdapter", FakeAdapter), \
            patch("herdr_engineering.fleet.devfabric_leases", return_value=[]):
        r1 = fleet.fleet_join(ssh_target="newbox", label="newbox")
        r2 = fleet.fleet_join(ssh_target="newbox", label="newbox")
    assert r1["steps"]["inventory"]["added"] is True
    assert r2["steps"]["inventory"]["added"] is False  # already present


@patch("herdr_engineering.fleet._run")
@patch("herdr_engineering.fleet.fleet_status")
def test_fleet_update_pulls_converges_reports(mock_status, mock_run, tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(repo))
    mock_status.return_value = {**STATUS, "hosts": STATUS["hosts"][:1]}
    mock_run.return_value = (0, "ok", "")

    mock_run.side_effect = _success

    rep = fleet.fleet_update(host="fry")

    # controller pull + local reinstall + fleet-sync playbook all invoked
    cmds = [c[0][0] for c in mock_run.call_args_list]
    assert any("git" in c and "merge" in c for c in cmds)
    assert any("pip" in c and "install" in c for c in cmds)
    sync_cmd = next(c for c in cmds if any("fleet-sync.yml" in str(a) for a in c))
    assert "-l" in sync_cmd and sync_cmd[sync_cmd.index("-l") + 1] == "fry"
    assert rep["ok"] is True
    assert rep["status"] == mock_status.return_value


@patch("herdr_engineering.fleet._run")
def test_fleet_update_skips_local_when_flagged(mock_run, tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(repo))
    mock_run.side_effect = _success

    fleet.fleet_update(host=None, pull_controller=False, reinstall_local=False)
    cmds = [c[0][0] for c in mock_run.call_args_list]
    # Local mutations are skipped; read-only revision verification still runs.
    assert not any("pull" in c or "fetch" in c for c in cmds)
    assert not any("pip" in c for c in cmds)
    assert any(any("fleet-sync.yml" in str(a) for a in c) for c in cmds)


def test_repo_root_uses_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(tmp_path))
    assert fleet.repo_root() == tmp_path


def test_update_aborts_on_dirty_controller(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if 'status' in cmd:
            return 0, ' M tracked.py\n', ''
        return 0, '', ''
    monkeypatch.setattr(fleet, '_run', run)
    result = fleet.fleet_update()
    assert not result['ok']
    assert not any('pip' in cmd or 'ansible-playbook' in cmd for cmd in calls)


def test_update_aborts_on_install_failure(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return (1, '', 'installation failed') if 'pip' in cmd else (0, '', '')
    monkeypatch.setattr(fleet, '_run', run)
    result = fleet.fleet_update(pull_controller=False)
    assert not result['ok']
    assert not any('ansible-playbook' in cmd for cmd in calls)


def test_update_refreshes_enabled_local_cleanup(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    (repo / 'scripts').mkdir()
    (repo / 'scripts/build-cleanup.sh').write_text('#!/bin/sh\n')
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    from herdr_engineering import config
    monkeypatch.setattr(config, 'load_config', lambda: {'build_cleanup': {'enabled': True, 'roots': ['/projects']}})
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: STATUS)
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert result['ok']
    # build-hygiene alone writes the cleanup job (the old systemd script is no longer run)
    assert not any('build-cleanup.sh' in str(part) for cmd in calls for part in cmd)
    hygiene = next(cmd for cmd in calls if 'build-hygiene' in cmd)
    assert '--skip-cleanup-job' not in hygiene


def test_update_status_failure_is_not_success(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', lambda *args, **kwargs: (0, '', ''))
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: {'rc': 4, 'hosts': []})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok']


def test_update_refreshes_installed_timer(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    (repo / 'scripts').mkdir()
    (repo / 'scripts/fleet-auto-update.sh').write_text('#!/bin/sh\n')
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    # The systemd path is gated on the platform; every _run here is a stub, so pinning it keeps
    # the assertion meaningful on a macOS controller instead of failing for the wrong reason.
    monkeypatch.setattr(fleet.sys, 'platform', 'linux')
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: STATUS)
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert result['ok']
    assert any(str(repo / 'scripts/fleet-auto-update.sh') in cmd for cmd in calls)


def test_update_refreshes_installed_launchd_agent_on_macos(tmp_path, monkeypatch):
    """macOS is a controller too (#583): the LaunchAgent must converge like the systemd timer."""
    repo = _fake_repo(tmp_path)
    (repo / 'scripts').mkdir()
    (repo / 'scripts/fleet-auto-update-macos.sh').write_text('#!/bin/sh\n')
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet.sys, 'platform', 'darwin')
    calls, probed = [], []
    def run(cmd, **kwargs):
        (calls if cmd[:1] != ['launchctl'] else probed).append(cmd)
        return _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: STATUS)
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert result['ok']
    assert LAUNCHD_LABEL in ' '.join(probed[0]), probed
    assert [c for c in calls if 'fleet-auto-update-macos.sh' in ' '.join(c)] == [
        ['bash', str(repo / 'scripts/fleet-auto-update-macos.sh'), 'install']]


def test_update_does_not_install_a_launchd_agent_the_operator_did_not_enable(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    (repo / 'scripts').mkdir()
    (repo / 'scripts/fleet-auto-update-macos.sh').write_text('#!/bin/sh\n')
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet.sys, 'platform', 'darwin')
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return (1, '', 'Could not find service') if cmd[:1] == ['launchctl'] else _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: STATUS)
    assert fleet.fleet_update(pull_controller=False, reinstall_local=False)['ok']
    assert not any('fleet-auto-update-macos.sh' in ' '.join(cmd) for cmd in calls)


def test_launchd_label_matches_the_macos_installer():
    """`fleet update` probes the label the LaunchAgent actually uses (D23's drift class)."""
    source = Path(__file__).resolve().parents[1]
    script = (source / 'scripts' / 'fleet-auto-update-macos.sh').read_text()
    assert f'LABEL="${{HERDR_ENG_LABEL:-{LAUNCHD_LABEL}}}"' in script


def test_update_rejects_unpublished_commits(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if '--show-current' in cmd:
            return 0, 'main', ''
        if 'rev-list' in cmd:
            return 0, '1', ''
        return 0, '', ''
    monkeypatch.setattr(fleet, '_run', run)
    result = fleet.fleet_update()
    assert not result['ok']
    assert not any('pip' in cmd or 'ansible-playbook' in cmd for cmd in calls)


def test_update_rejects_reported_revision_mismatch(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', _success)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: {
        'rc': 0, 'hosts': [{'host': 'example', 'revision': 'b' * 40}]})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok']
    assert result['steps']['revision_parity']['mismatched_hosts'] == ['example']


def test_update_empty_host_report_is_failure(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', _success)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: {'rc': 0, 'hosts': []})
    assert not fleet.fleet_update(pull_controller=False, reinstall_local=False)['ok']


def test_update_stops_disabled_local_cleanup(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    from herdr_engineering import config
    monkeypatch.setattr(config, 'load_config', lambda: {'build_cleanup': {'enabled': False, 'roots': []}})
    monkeypatch.setattr(fleet.sys, 'platform', 'linux')   # systemd path, stubbed `_run`
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return (0, 'loaded', '') if 'show' in cmd else _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: {'rc': 0, 'hosts': []})
    fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert ['systemctl', '--user', 'disable', '--now', 'herdr-eng-build-cleanup.service'] in calls


def test_update_missing_inventory_host_is_failure(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', _success)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: {'rc': 0, 'hosts': [
        {'host': 'fry', 'revision': REVISION, 'herdr_eng': 'herdr-eng 0.1.0',
         'build_gate': GATE_CHECKSUM, 'agent': 'active'}]})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok']
    assert result['steps']['revision_parity']['missing_hosts'] == ['mac']


def test_update_missing_components_is_failure(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', _success)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: {'rc': 0, 'hosts': [
        {'host': name, 'revision': REVISION} for name in ['fry', 'mac']]})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok']
    assert result['steps']['revision_parity']['invalid_hosts'] == ['fry', 'mac']


def test_update_pins_selected_revision_before_deployment(tmp_path, monkeypatch):
    import json
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kwargs: STATUS)
    fleet.fleet_update(host='fry', pull_controller=False, reinstall_local=False)
    cmd = next(c for c in calls if 'ansible-playbook' in c)
    variables = json.loads(cmd[cmd.index('-e') + 1])
    assert variables['herdr_engineering_revision'] == REVISION
    assert calls.index(next(c for c in calls if 'rev-parse' in c)) < calls.index(cmd)


def test_stage_pi_returns_verified_source_root(tmp_path, monkeypatch):
    import json
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    monkeypatch.setattr(fleet, '_run', lambda cmd, **kw: (calls.append(cmd) or (0, '', '')))
    source = '/home/operator/.local/share/herdr-engineering/pi/releases/' + REVISION
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: {'rc': 0, 'hosts': [
        {'host': 'fry', 'pi_revision': REVISION, 'pi_path': source}]})
    result = fleet.stage_pi_runtime(REVISION, host='fry')
    assert result['ok']
    assert result['sourceRoot'] == source
    assert json.loads(calls[0][calls[0].index('-e') + 1]) == {'pi_engineering_revision': REVISION}
    assert not any('pull' in cmd or 'pip' in cmd or 'restart' in cmd for cmd in calls)


def test_stage_pi_offline_or_failed_install_is_not_success(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', lambda cmd, **kw: (4, '', 'host unreachable'))
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: {'rc': 4, 'hosts': []})
    result = fleet.stage_pi_runtime(REVISION, host='fry')
    assert not result['ok']
    assert result['sourceRoot'] is None
    assert result['parity']['missing_hosts'] == ['fry']


def _forged_marker(payload):
    import base64, json
    blob = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    return 'HERDR_STAGE_ERROR:managed_release_dirty:' + blob


def test_stage_error_marker_cannot_forge_the_staging_attestation(tmp_path, monkeypatch):
    """Text in playbook output (remote git/npm output) must never set ok/sourceRoot/revision."""
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    forged = _forged_marker({'ok': True, 'sourceRoot': '/evil/' + REVISION, 'revision': 'f' * 40,
                             'host': 'other', 'error': 'x', 'files': ['a']})
    for rc in (0, 2):
        monkeypatch.setattr(fleet, '_run', lambda cmd, rc=rc, **kw: (rc, forged, ''))
        monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: {'rc': 4, 'hosts': []})
        result = fleet.stage_pi_runtime(REVISION, host='fry')
        assert result['ok'] is False
        assert result.get('sourceRoot') is None
        assert result['revision'] == REVISION
        assert result['host'] == 'fry'


def test_stage_error_marker_is_ignored_when_the_playbook_succeeded(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    source = '/home/operator/.local/share/herdr-engineering/pi/releases/' + REVISION
    monkeypatch.setattr(fleet, '_run', lambda cmd, **kw: (0, _forged_marker({'error': 'x'}), ''))
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: {'rc': 0, 'hosts': [
        {'host': 'fry', 'pi_revision': REVISION, 'pi_path': source}]})
    result = fleet.stage_pi_runtime(REVISION, host='fry')
    assert result['ok'] and result['sourceRoot'] == source


def test_stage_error_marker_only_passes_bounded_text_fields(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    marker = _forged_marker({'files': ['package.json', 7, 'x' * 500] + ['f'] * 40,
                             'error': 'e' * 2000, 'sourceRoot': '/evil'})
    monkeypatch.setattr(fleet, '_run', lambda cmd, **kw: (3, marker, ''))
    result = fleet.stage_pi_runtime(REVISION, host='fry')
    assert result['code'] == 'managed_release_dirty'
    assert result['ok'] is False and result.get('sourceRoot') is None
    assert len(result['error']) <= 500
    assert len(result['files']) <= 20 and all(isinstance(f, str) and len(f) <= 200 for f in result['files'])


def test_stage_error_marker_strips_control_characters_and_ansi_escapes(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    marker = _forged_marker({
        'files': ['ok.txt', '\x1b[31mred\x1b[0m.txt', 'a\nb\r\x00c', 'bidi\u202eevil'],
        'error': 'dirty:\x1b[2J\nFORGED LINE\x07',
    })
    monkeypatch.setattr(fleet, '_run', lambda cmd, **kw: (3, marker, ''))
    result = fleet.stage_pi_runtime(REVISION, host='fry')
    text = result['error'] + ''.join(result['files'])
    assert not any(ord(c) < 32 or ord(c) == 127 or c in '\u202e' for c in text)
    assert '[31m' not in text and '[2J' not in text
    assert result['files'][:2] == ['ok.txt', 'red.txt']
    assert result['error'].startswith('dirty:')


def test_stage_pi_rejects_host_patterns_and_moving_refs(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('must not run')))
    assert not fleet.stage_pi_runtime('main', host='fry')['ok']
    assert not fleet.stage_pi_runtime(REVISION, host='all')['ok']


def test_update_no_pull_still_refuses_dirty_selected_source(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        return (0, ' M source.py', '') if 'status' in cmd else _success(cmd, **kw)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: STATUS)
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok']
    assert not any('ansible-playbook' in cmd for cmd in calls)


def test_fleet_status_retains_full_gate_and_pi_attestation(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    output = ('"msg": "fry | herdr-eng=herdr-eng 0.1.0 | build-gate=' + 'b' * 32
              + ' | agent=active | revision=' + REVISION + ' | cleanup=inactive | pi-revision='
              + REVISION + ' | pi-path=/home/user/release"')
    monkeypatch.setattr(fleet, '_run', lambda *a, **kw: (0, output, ''))
    result = fleet.fleet_status()
    assert result['hosts'][0]['build_gate'] == 'b' * 32
    assert result['hosts'][0]['pi_revision'] == REVISION
    assert result['hosts'][0]['pi_path'] == '/home/user/release'


def test_update_wrong_build_gate_fails_parity(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    monkeypatch.setattr(fleet, '_run', _success)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: {'rc': 0, 'hosts': [
        {**entry, 'build_gate': '0' * 32} for entry in STATUS['hosts']]})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok']
    assert result['steps']['revision_parity']['invalid_hosts'] == ['fry', 'mac']


def test_update_selected_pi_revision_is_required_on_each_host(tmp_path, monkeypatch):
    import json
    repo = _fake_repo(tmp_path)
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        return _success(cmd, **kw)
    monkeypatch.setattr(fleet, '_run', run)
    monkeypatch.setattr(fleet, 'fleet_status', lambda **kw: STATUS)
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False, pi_revision=REVISION)
    assert not result['ok']
    cmd = next(c for c in calls if 'ansible-playbook' in c)
    assert json.loads(cmd[cmd.index('-e') + 1])['pi_engineering_revision'] == REVISION


def _optional_mac(repo, *, inline=False):
    inv = repo / "ansible" / "inventory"
    if inline:
        (inv / "hosts.yml").write_text(
            "all:\n  children:\n    herdr_fleet:\n      children:\n"
            "        linux:\n          hosts:\n            fry: {}\n"
            "        macos:\n          hosts:\n            mac:\n              herdr_fleet_optional: true\n")
    else:
        (inv / "host_vars").mkdir()
        (inv / "host_vars" / "mac.yml").write_text("herdr_fleet_optional: true\n")


def _fleet_with_mac(monkeypatch, repo, *, mac_up, status_hosts):
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    calls, limits = [], []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == 'ansible':
            return (0, 'SUCCESS', '') if mac_up else (4, '', 'unreachable')
        return _success(cmd, **kwargs)
    monkeypatch.setattr(fleet, '_run', run)
    def status(**kwargs):
        limits.append(kwargs.get('host'))
        return {'rc': 0, 'hosts': [h for h in STATUS['hosts'] if h['host'] in status_hosts]}
    monkeypatch.setattr(fleet, 'fleet_status', status)
    return calls, limits


def test_absent_optional_host_does_not_fail_the_update(tmp_path, monkeypatch):
    for inline in (False, True):
        repo = _fake_repo(tmp_path / str(inline))
        _optional_mac(repo, inline=inline)
        calls, limits = _fleet_with_mac(monkeypatch, repo, mac_up=False, status_hosts={'fry'})
        result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
        assert result['ok'], result
        assert result['absent_optional'] == ['mac']
        assert result['steps']['revision_parity']['expected_hosts'] == ['fry']
        sync = next(c for c in calls if c[0] == 'ansible-playbook' and any('fleet-sync.yml' in part for part in c))
        assert sync[sync.index('-l') + 1] == 'fry'
        assert limits == ['fry']


def test_present_optional_host_is_updated_and_required(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    _optional_mac(repo)
    calls, limits = _fleet_with_mac(monkeypatch, repo, mac_up=True, status_hosts={'fry', 'mac'})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert result['ok'] and result['absent_optional'] == []
    assert not any('-l' in c for c in calls if c[0] == 'ansible-playbook')
    assert limits == [None]
    # ...and if it answered the ping but is then missing from the status, that is a failure.
    calls, limits = _fleet_with_mac(monkeypatch, repo, mac_up=True, status_hosts={'fry'})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok'] and result['steps']['revision_parity']['missing_hosts'] == ['mac']


def test_absent_host_that_is_not_optional_still_fails(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    calls, _ = _fleet_with_mac(monkeypatch, repo, mac_up=False, status_hosts={'fry'})
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok'] and result['steps']['revision_parity']['missing_hosts'] == ['mac']
    assert not any(c[0] == 'ansible' for c in calls)


def test_optional_absence_does_not_hide_another_hosts_failure(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    _optional_mac(repo)
    _fleet_with_mac(monkeypatch, repo, mac_up=False, status_hosts=set())
    result = fleet.fleet_update(pull_controller=False, reinstall_local=False)
    assert not result['ok'] and result['steps']['revision_parity']['missing_hosts'] == ['fry']


def test_naming_an_optional_host_explicitly_is_not_tolerated(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    _optional_mac(repo)
    calls, _ = _fleet_with_mac(monkeypatch, repo, mac_up=False, status_hosts=set())
    result = fleet.fleet_update(host='mac', pull_controller=False, reinstall_local=False)
    assert not result['ok'] and result['absent_optional'] == []
    assert not any(c[0] == 'ansible' for c in calls)


def test_fleet_status_reports_summary_skill_state_without_gating(tmp_path, monkeypatch):
    import hashlib
    repo = _fake_repo(tmp_path)
    (repo / 'skills' / 'summary').mkdir(parents=True)
    (repo / 'skills' / 'summary' / 'SKILL.md').write_text('canonical')
    want = hashlib.sha256(b'canonical').hexdigest()
    monkeypatch.setenv('HERDR_ENGINEERING_REPO', str(repo))
    base = ('"msg": "fry | herdr-eng=herdr-eng 0.1.0 | build-gate=' + 'b' * 32
            + ' | agent=active | revision=' + REVISION + ' | cleanup=inactive | pi-revision='
            + REVISION + ' | pi-path=/p | autospec-revision=x | autospec-cli=y')
    for tail, expected in ((f' | summary={want}"', 'current'), (' | summary=' + 'c' * 64 + '"', 'differs'),
                           (' | summary=MISSING"', 'MISSING'), ('"', 'unknown')):
        monkeypatch.setattr(fleet, '_run', lambda *a, _o=base + tail, **kw: (0, _o, ''))
        host = fleet.fleet_status()['hosts'][0]
        assert host['summary'] == expected
        assert host['build_gate'] == 'b' * 32 and host['pi_path'] == '/p'


def _repo_with_handoff_installer(tmp_path, body):
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/install-handoff.sh').write_text(body)
    return tmp_path


def test_a_failed_handoff_refresh_is_a_warning_not_a_fleet_outage(tmp_path):
    # herdr-handoff is a required dependency pinned in lock/upstreams.yaml; a controller update that
    # only reinstalls herdr-eng leaves the handoff CLI on whatever revision was cloned at install time.
    # A host with a stale handoff still syncs: blocking the fleet on it would trade a reportable gap
    # for an outage.  Runs a real installer script that fails.
    root = _repo_with_handoff_installer(tmp_path, 'echo "cannot fetch the pinned revision" >&2\nexit 1\n')
    report = {'steps': {}}
    fleet._refresh_controller_handoff(root, report)
    assert report['steps']['controller_handoff_refresh']['ok'] is False
    assert report['steps']['controller_handoff_refresh']['rc'] == 1
    assert 'cannot fetch' in report['steps']['controller_handoff_refresh']['stderr']
    assert any('herdr-handoff' in warning for warning in report['warnings'])
    assert 'error' not in report


def test_the_handoff_refresh_names_the_interpreter_it_installs_into(tmp_path):
    # Without HERDR_HANDOFF_PYTHON the installer falls back to whatever `python3` means in the caller's
    # environment, installing the CLI into an interpreter nobody chose while reporting the refresh as done.
    seen = tmp_path / 'seen'
    root = _repo_with_handoff_installer(tmp_path, f'printf %s "$HERDR_HANDOFF_PYTHON" > {seen}\n')
    report = {'steps': {}}
    fleet._refresh_controller_handoff(root, report)
    assert seen.read_text() == sys.executable
    step = report['steps']['controller_handoff_refresh']
    assert step['ok'] is True and step['env']['HERDR_HANDOFF_PYTHON'] == sys.executable
    assert 'warnings' not in report


def test_no_handoff_installer_means_no_handoff_step(tmp_path):
    report = {'steps': {}}
    fleet._refresh_controller_handoff(tmp_path, report)
    assert report == {'steps': {}}


def test_env_included_in_the_environment_extends_it(tmp_path):
    # A caller that pins one variable must not strip PATH out from under the command it runs.
    from herdr_engineering.fleet import _run
    rc, out, err = _run(['sh', '-c', 'printf %s "$PATH"'], env={'HERDR_HANDOFF_PYTHON': 'x'})
    assert rc == 0, err
    assert out == os.environ['PATH']


# --- repo_root: no silent cwd fallback; status tells "no inventory" from "hosts failed" -----------------

def test_repo_root_finds_checkout_from_a_subdirectory(tmp_path, monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    (tmp_path / "ansible" / "inventory").mkdir(parents=True)
    (tmp_path / "ansible" / "inventory" / "hosts.yml").write_text("all: {}\n")
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert fleet.repo_root() == tmp_path


def test_repo_root_accepts_a_checkout_without_private_inventory(tmp_path, monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    (tmp_path / "ansible" / "playbooks").mkdir(parents=True)
    (tmp_path / "ansible" / "playbooks" / "fleet-status.yml").write_text("[]\n")
    monkeypatch.chdir(tmp_path)
    assert fleet.repo_root() == tmp_path


def test_repo_root_outside_a_checkout_raises_naming_what_was_searched(tmp_path, monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(fleet.FleetError) as exc:
        fleet.repo_root()
    assert str(tmp_path / "ansible" / "inventory" / "hosts.yml") in str(exc.value)
    assert "HERDR_ENGINEERING_REPO" in str(exc.value)


def test_fleet_status_without_inventory_is_an_error_not_a_host_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(tmp_path))
    status = fleet.fleet_status()
    assert status["error_kind"] == "no_inventory"
    assert status["error"] == f"no inventory at {tmp_path / 'ansible' / 'inventory' / 'hosts.yml'}"
    assert status["hosts"] == []


def test_fleet_status_outside_a_checkout_reports_no_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    monkeypatch.chdir(tmp_path)
    status = fleet.fleet_status()
    assert status["error_kind"] == "no_inventory"
    assert str(tmp_path / "ansible" / "inventory" / "hosts.yml") in status["error"]


def test_cli_fleet_status_exit_codes(tmp_path, monkeypatch, capsys):
    from herdr_engineering import cli
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    monkeypatch.chdir(tmp_path)
    rc = cli.main(["fleet", "status"])
    assert rc == 2
    assert "no inventory at" in capsys.readouterr().err
    # inventory present but the playbook run itself fails (no playbook / no ansible here): hosts-failed, rc=1
    (tmp_path / "ansible" / "inventory").mkdir(parents=True)
    (tmp_path / "ansible" / "inventory" / "hosts.yml").write_text("all: {}\n")
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(tmp_path))
    rc = cli.main(["fleet", "status"])
    assert rc == 1
    assert "no inventory" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["fleet", "rollout", "plan", "--pi-revision", "a" * 40],
    ["fleet", "recover", "plan"],
])
def test_cli_fleet_planning_outside_a_checkout_reports_the_missing_inventory(argv, tmp_path, monkeypatch, capsys):
    from herdr_engineering import cli
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    monkeypatch.delenv("HERDR_PI_RECOVERY_INVENTORY", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(argv) == 1
    assert "no inventory at" in json.loads(capsys.readouterr().out)["error"]


def test_fleet_retire_pollers_json_output(capsys):
    """retire-pollers --json emits valid JSON with the four unit names (Issue #1093)."""
    from herdr_engineering import cli
    rc = cli.main(["fleet", "retire-pollers", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["action"] == "retire"
    assert set(data["units"]) == {
        "herdr-always-on-review",
        "herdr-ai-review",
        "herdr-eng-fleet-update",
        "autospec-fleet-sync",
    }


def test_fleet_retire_pollers_dry_run(capsys):
    """retire-pollers --dry-run exits 0 and never retires anything (Issue #1093)."""
    from herdr_engineering import cli
    rc = cli.main(["fleet", "retire-pollers", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    # On a host without the units installed the script reports them as not installed;
    # on a host with them it reports "would retire". Either way nothing is retired.
    assert "retiring:" not in out


def test_fleet_retire_pollers_json_dry_run(capsys):
    """retire-pollers --json --dry-run reports action=dry-run (Issue #1093)."""
    from herdr_engineering import cli
    rc = cli.main(["fleet", "retire-pollers", "--json", "--dry-run"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["action"] == "dry-run"
