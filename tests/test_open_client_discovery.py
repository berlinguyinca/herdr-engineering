"""Client discovery uses active authenticated bridge evidence, never peer ordering."""

import shutil
import subprocess

import pytest

from herdr_engineering import open_client_discovery as discovery


def peer(ip, name, *, user=7, online=True, system='macOS'):
    return {'TailscaleIPs': [ip], 'DNSName': name + '.tail.example.',
            'UserID': user, 'Online': online, 'OS': system}


def fabric(peers):
    return {'Self': {'UserID': 7, 'TailscaleIPs': ['100.64.0.1']},
            'Peer': {str(i): value for i, value in enumerate(peers)}}


def test_exact_live_bridge_ip_wins_over_first_mac():
    status = fabric([peer('100.64.0.2', 'other'), peer('100.64.0.3', 'actual')])
    candidates = discovery.bridge_candidates([{'ip': '100.64.0.3', 'pid': 50}], status)
    assert [item['target'] for item in candidates] == ['actual.tail.example']


def test_no_bridge_never_selects_online_mac():
    assert discovery.bridge_candidates([], fabric([peer('100.64.0.2', 'mac')])) == []


def test_peer_must_be_online_and_same_principal():
    status = fabric([peer('100.64.0.2', 'foreign', user=8),
                     peer('100.64.0.3', 'offline', online=False)])
    assert discovery.bridge_candidates([{'ip': '100.64.0.2'}, {'ip': '100.64.0.3'}], status) == []
    status['Self'].pop('UserID')
    assert discovery.bridge_candidates([{'ip': '100.64.0.2'}], status) == []


def test_selects_only_usable_desktop_and_deduplicates_connections():
    candidates = [{'target': 'server', 'ip': '100.64.0.2'},
                  {'target': 'mac', 'ip': '100.64.0.3'},
                  {'target': 'mac', 'ip': '100.64.0.3'}]
    probed = []

    def probe(target):
        probed.append(target)
        return {'usable': target == 'mac', 'os': 'Darwin' if target == 'mac' else 'Linux'}

    result = discovery.select_desktop(candidates, probe)
    assert result['target'] == 'mac'
    assert probed == ['server', 'mac']
    assert result['source'] == 'live-herdr-bridge'


def test_multiple_usable_clients_are_unresolved_without_question():
    result = discovery.select_desktop([{'target': 'one'}, {'target': 'two'}],
                                     lambda _: {'usable': True})
    assert result['target'] is None
    assert result['reason'] == 'ambiguous-desktops'


def write_bridge(root, *, ip='100.64.0.3', parent_ip='100.64.0.3', bridge=True):
    process = root / '123'
    process.mkdir(parents=True)
    command = ['herdr', 'remote-client-bridge'] if bridge else ['bash']
    (process / 'cmdline').write_bytes(b'\0'.join(value.encode() for value in command))
    (process / 'environ').write_bytes(f'SSH_CONNECTION={ip} 40000 100.64.0.1 22\0'.encode())
    (process / 'status').write_text('Name:\therdr\nPPid:\t122\n')
    parent = root / '122'
    parent.mkdir()
    (parent / 'cmdline').write_bytes(f'/usr/sbin/tailscaled\0be-child\0ssh\0--remote-ip={parent_ip}\0'.encode())
    return process


def test_proc_bridge_requires_authenticated_parent_corroboration(tmp_path):
    write_bridge(tmp_path)
    assert discovery.live_bridges(tmp_path) == [{'ip': '100.64.0.3', 'pid': 123}]
    (tmp_path / '122' / 'cmdline').write_bytes(b'/usr/sbin/tailscaled\0be-child\0ssh\0--remote-ip=100.64.0.9\0')
    assert discovery.live_bridges(tmp_path) == []


def test_inherited_agent_ssh_environment_is_not_enough(tmp_path, monkeypatch):
    monkeypatch.setenv('SSH_CONNECTION', '100.64.0.3 40000 100.64.0.1 22')
    write_bridge(tmp_path, bridge=False)
    assert discovery.live_bridges(tmp_path) == []


def test_discovery_uses_live_bridge_and_capability_without_open(monkeypatch):
    monkeypatch.setattr(discovery, 'live_bridges', lambda: [{'ip': '100.64.0.3', 'pid': 123}])
    monkeypatch.setattr(discovery, 'tailnet_status', lambda: fabric([peer('100.64.0.3', 'actual')]))
    monkeypatch.setattr(discovery, 'probe_desktop', lambda target, alias=None: {'usable': True, 'os': 'Darwin'})
    assert discovery.discover_target()['target'] == 'actual.tail.example'


def test_inherited_gui_capability_never_proves_local_attachment(monkeypatch):
    monkeypatch.setattr(discovery, 'live_bridges', lambda: [])
    monkeypatch.setenv('SSH_CONNECTION', '100.64.0.3 40000 100.64.0.1 22')
    monkeypatch.setenv('DISPLAY', ':0')
    assert discovery.discover_target()['target'] is None
    monkeypatch.setattr(discovery, 'live_bridges', lambda: [{'ip': '100.64.0.3'}])
    monkeypatch.setattr(discovery, 'tailnet_status', lambda: fabric([]))
    assert discovery.discover_target()['target'] is None


def test_too_many_clients_does_not_probe_or_guess():
    def unexpected_probe(_):
        raise AssertionError('capacity overflow must not probe any client')

    result = discovery.select_desktop([{'target': str(i)} for i in range(9)], unexpected_probe)
    assert result['target'] is None
    assert result['reason'] == 'too-many-attached-clients'


def test_parent_connection_is_used_when_bridge_environment_unavailable(tmp_path):
    process = write_bridge(tmp_path)
    (process / 'environ').unlink()
    assert discovery.live_bridges(tmp_path) == [{'ip': '100.64.0.3', 'pid': 123}]


def test_fabric_failure_never_falls_back_to_execution_desktop(monkeypatch):
    monkeypatch.setattr(discovery, 'live_bridges', lambda: [{'ip': '100.64.0.3'}])

    def unavailable():
        raise OSError('not available')

    monkeypatch.setattr(discovery, 'tailnet_status', unavailable)
    assert discovery.discover_target() == {'target': None, 'reason': 'fabric-discovery-unavailable'}


def test_probe_rejects_unsafe_host_without_spawning(monkeypatch):
    monkeypatch.setattr(discovery.subprocess, 'run', lambda *args, **kwargs:
                        (_ for _ in ()).throw(AssertionError('must not spawn')))
    assert discovery.probe_desktop('-oProxyCommand=evil')['usable'] is False


def test_headless_local_session_is_unresolved(monkeypatch):
    monkeypatch.setattr(discovery, 'live_bridges', lambda: [])
    monkeypatch.delenv('DISPLAY', raising=False)
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    assert discovery.discover_target() == {'target': None, 'reason': 'no-live-client-evidence'}


# --- wrapper-produced binary names ---------------------------------------------------------

def test_bridge_behind_a_wrapper_is_recognised_by_its_native_binary_name(tmp_path):
    for index, name in enumerate(['herdr', 'herdr.native', 'herdr.native-untracked']):
        root = tmp_path / str(index)
        root.mkdir()
        process = write_bridge(root)
        (process / 'cmdline').write_bytes(f'/home/u/.local/bin/{name}\0remote-client-bridge\0--idle-timeout-v1\0'.encode())
        assert discovery.live_bridges(root) == [{'ip': '100.64.0.3', 'pid': 123}]


def test_lookalike_binary_names_are_not_bridges(tmp_path):
    for index, name in enumerate(['herdr-other', 'herdr.native.evil/x', 'herdrx', 'myherdr', 'herdr.native-']):
        root = tmp_path / str(index)
        root.mkdir()
        process = write_bridge(root)
        (process / 'cmdline').write_bytes(f'/bin/{name}\0remote-client-bridge\0'.encode())
        assert discovery.live_bridges(root) == []


def test_wrapped_bridge_still_requires_the_bridge_argument_and_tailscaled_parent(tmp_path):
    process = write_bridge(tmp_path)
    (process / 'cmdline').write_bytes(b'/home/u/.local/bin/herdr.native-untracked\0serve\0')
    assert discovery.live_bridges(tmp_path) == []
    (process / 'cmdline').write_bytes(b'/home/u/.local/bin/herdr.native-untracked\0remote-client-bridge\0')
    (tmp_path / '122' / 'cmdline').write_bytes(b'/usr/sbin/sshd\0ssh\0--remote-ip=100.64.0.3\0')
    assert discovery.live_bridges(tmp_path) == []


def test_bridge_start_time_is_read_from_proc_stat(tmp_path):
    process = write_bridge(tmp_path)
    # comm may contain spaces and parentheses; the start time is field 22 after the last ')'.
    fields = ['S', '122'] + ['0'] * 17 + ['987654'] + ['0'] * 5
    (process / 'stat').write_text('123 (herdr.native (x)) ' + ' '.join(fields) + '\n')
    assert discovery.live_bridges(tmp_path) == [{'ip': '100.64.0.3', 'pid': 123, 'start': 987654}]


# --- choosing the desktop the user is at ------------------------------------------------------

def usable(idle=None):
    return {'usable': True, 'os': 'Darwin', 'idle_seconds': idle}


def choose(candidates, probes):
    return discovery.select_desktop(candidates, lambda target: probes[target])


def test_single_usable_desktop_records_the_rule():
    result = choose([{'target': 'a'}, {'target': 'b'}], {'a': usable(), 'b': {'usable': False}})
    assert (result['target'], result['selected_by']) == ('a', 'only-usable')


def test_clearly_lower_idle_time_picks_the_desktop_in_use():
    result = choose([{'target': 'studio', 'bridge_start': 1}, {'target': 'laptop', 'bridge_start': 9}],
                    {'studio': usable(4.0), 'laptop': usable(2400.0)})
    assert (result['target'], result['selected_by']) == ('studio', 'idle-time')


def test_idle_time_needs_a_clear_margin_and_a_recent_user():
    both_active = {'a': usable(10.0), 'b': usable(40.0)}
    assert choose([{'target': 'a'}, {'target': 'b'}], both_active)['reason'] == 'ambiguous-desktops'
    both_away = {'a': usable(900.0), 'b': usable(5000.0)}
    assert choose([{'target': 'a'}, {'target': 'b'}], both_away)['reason'] == 'ambiguous-desktops'


def test_unknown_idle_time_falls_back_to_the_newest_bridge():
    result = choose([{'target': 'old', 'bridge_start': 100}, {'target': 'new', 'bridge_start': 900}],
                    {'old': usable(None), 'new': usable(None)})
    assert (result['target'], result['selected_by']) == ('new', 'newest-bridge')


def test_partly_unknown_idle_time_is_not_compared():
    result = choose([{'target': 'old', 'bridge_start': 100}, {'target': 'new', 'bridge_start': 900}],
                    {'old': usable(2.0), 'new': usable(None)})
    assert (result['target'], result['selected_by']) == ('new', 'newest-bridge')


def test_equal_or_missing_bridge_start_stays_ambiguous():
    probes = {'a': usable(), 'b': usable()}
    assert choose([{'target': 'a', 'bridge_start': 5}, {'target': 'b', 'bridge_start': 5}],
                  probes)['reason'] == 'ambiguous-desktops'
    assert choose([{'target': 'a'}, {'target': 'b', 'bridge_start': 5}],
                  probes)['reason'] == 'ambiguous-desktops'


def test_a_target_with_several_bridges_counts_its_newest():
    result = choose([{'target': 'a', 'bridge_start': 1}, {'target': 'a', 'bridge_start': 800},
                     {'target': 'b', 'bridge_start': 500}], {'a': usable(), 'b': usable()})
    assert (result['target'], result['selected_by']) == ('a', 'newest-bridge')


def test_candidates_carry_bridge_start_through():
    status = fabric([peer('100.64.0.3', 'actual')])
    [candidate] = discovery.bridge_candidates([{'ip': '100.64.0.3', 'pid': 5, 'start': 42}], status,
                                              known=lambda name: False)
    assert candidate['bridge_start'] == 42


def run_idle_snippet(text):
    namespace = {}
    exec(discovery.IDLE_SNIPPET, namespace)  # noqa: S102
    return namespace['hid_idle_seconds'](text)


def test_ioreg_hid_idle_time_is_parsed_from_nanoseconds():
    sample = '    | |   "HIDIdleTime" = 4500000000\n    | |   "Other" = 1\n'
    assert run_idle_snippet(sample) == 4.5
    assert run_idle_snippet('nothing here') is None
    assert run_idle_snippet('') is None


def test_probe_reports_idle_seconds_key():
    assert '"idle_seconds"' in discovery.DESKTOP_PROBE
    compile(discovery.DESKTOP_PROBE, 'probe', 'exec')


# --- host-key aliases ---------------------------------------------------------------------------

def known_only(*names):
    return lambda name: name in names


def test_alias_prefers_fqdn_then_short_name_then_hostname_then_ip():
    fqdn = 'mac-studio.tail0c50da.ts.net'
    extra = ['Studio-HostName', '100.108.36.51']
    assert discovery.host_key_alias(fqdn, extra, known_only(fqdn, 'mac-studio')) == fqdn
    assert discovery.host_key_alias(fqdn, extra, known_only('mac-studio', '100.108.36.51')) == 'mac-studio'
    assert discovery.host_key_alias(fqdn, extra, known_only('Studio-HostName', '100.108.36.51')) == 'Studio-HostName'
    assert discovery.host_key_alias(fqdn, extra, known_only('100.108.36.51')) == '100.108.36.51'
    assert discovery.host_key_alias(fqdn, extra, known_only()) is None


def test_candidate_gets_the_alias_that_known_hosts_holds():
    status = fabric([{**peer('100.64.0.3', 'mac-studio'), 'HostName': 'Studio'}])
    [candidate] = discovery.bridge_candidates([{'ip': '100.64.0.3', 'pid': 5}], status,
                                              known=known_only('mac-studio'))
    assert candidate['target'] == 'mac-studio.tail.example'
    assert candidate['host_key_alias'] == 'mac-studio'


def test_alias_lookup_uses_a_real_known_hosts_file(tmp_path, monkeypatch):
    if not shutil.which('ssh-keygen'):
        pytest.skip('ssh-keygen not installed')
    key = tmp_path / 'k'
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
    pub = key.with_suffix('.pub').read_text().split()
    home = tmp_path / 'home'
    (home / '.ssh').mkdir(parents=True)
    (home / '.ssh' / 'known_hosts').write_text(f'mac-studio {pub[0]} {pub[1]}\n')
    monkeypatch.setenv('HERDR_OPEN_KNOWN_HOSTS', str(home / '.ssh' / 'known_hosts'))
    assert discovery.host_key_alias('mac-studio.tail.example') == 'mac-studio'
    assert discovery.host_key_alias('other.tail.example') is None


def test_unsafe_alias_names_are_never_looked_up_or_used():
    seen = []
    assert discovery.host_key_alias('host', ['-oProxyCommand=x'], lambda n: seen.append(n) or n.startswith('-')) is None
    assert '-oProxyCommand=x' not in seen


def test_ssh_options_carry_the_alias_only_when_known():
    assert discovery.ssh_options('mac-studio') == ['-oHostKeyAlias=mac-studio']
    assert discovery.ssh_options(None) == []


def fake_ssh(tmp_path, monkeypatch):
    """A real executable `ssh` first on PATH that records its argv and prints a probe result."""
    log = tmp_path / 'argv.log'
    script = tmp_path / 'bin' / 'ssh'
    script.parent.mkdir()
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > ' + str(log)
                      + '\ncat >/dev/null\necho \'{"usable": true, "os": "Darwin", "idle_seconds": 3.0, "ok": true}\'\n')
    script.chmod(0o755)
    monkeypatch.setenv('PATH', f'{script.parent}:/usr/bin:/bin')
    return log


def test_probe_passes_the_host_key_alias_to_ssh(tmp_path, monkeypatch):
    log = fake_ssh(tmp_path, monkeypatch)
    assert discovery.probe_desktop('mac-studio.tail.example', 'mac-studio')['usable'] is True
    argv = log.read_text().split('\n')
    assert '-oHostKeyAlias=mac-studio' in argv and '-oBatchMode=yes' in argv
    assert 'StrictHostKeyChecking' not in log.read_text()
    discovery.probe_desktop('mac-studio.tail.example')
    assert 'HostKeyAlias' not in log.read_text()


def known_hosts_home(tmp_path, monkeypatch, name):
    if not shutil.which('ssh-keygen'):
        pytest.skip('ssh-keygen not installed')
    key = tmp_path / 'k'
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
    pub = key.with_suffix('.pub').read_text().split()
    home = tmp_path / 'home'
    (home / '.ssh').mkdir(parents=True)
    (home / '.ssh' / 'known_hosts').write_text(f'{name} {pub[0]} {pub[1]}\n')
    monkeypatch.setenv('HERDR_OPEN_KNOWN_HOSTS', str(home / '.ssh' / 'known_hosts'))


def test_transport_passes_the_alias_for_url_show_and_file(tmp_path, monkeypatch):
    from herdr_engineering import open_client as oc
    known_hosts_home(tmp_path, monkeypatch, 'mac-studio')
    log = fake_ssh(tmp_path, monkeypatch)
    fqdn = 'mac-studio.tail.example'
    assert oc.remote_request(fqdn, {'url': 'https://example.com'}, host_key_alias='mac-studio')['ok']
    assert '-oHostKeyAlias=mac-studio' in log.read_text().split('\n')
    # an explicit --target resolves its own alias through known_hosts
    log.unlink()
    assert oc.open_url('https://example.com', target=fqdn)['ok']
    assert '-oHostKeyAlias=mac-studio' in log.read_text().split('\n')
    log.unlink()
    page = tmp_path / 'page.html'
    page.write_text('<p>x</p>')
    assert oc.open_file(page, target=fqdn)['ok']
    assert '-oHostKeyAlias=mac-studio' in log.read_text().split('\n')
    # show() with an automatically discovered target uses the alias discovery found
    log.unlink()
    monkeypatch.setattr(oc, 'discover_target', lambda: {'target': fqdn, 'host_key_alias': 'mac-studio'})
    root = tmp_path / 'ws'
    root.mkdir()
    state = tmp_path / 'st' / 'task.json'
    oc.begin(root, state)
    (root / 'a.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'0' * 20)
    candidate = oc.discover(state)['candidates'][0]
    assert oc.show(state, [candidate['id']])['results'][0]['ok']
    assert '-oHostKeyAlias=mac-studio' in log.read_text().split('\n')


def test_unknown_target_gets_no_alias_option(tmp_path, monkeypatch):
    from herdr_engineering import open_client as oc
    known_hosts_home(tmp_path, monkeypatch, 'someone-else')
    log = fake_ssh(tmp_path, monkeypatch)
    assert oc.open_url('https://example.com', target='mac-studio.tail.example')['ok']
    assert 'HostKeyAlias' not in log.read_text()


def test_unknown_host_key_is_reported_when_nothing_is_usable():
    candidates = [{'target': 'a.tail.example', 'host_key_alias': None}]
    result = choose(candidates, {'a.tail.example': {'usable': False, 'reason': 'desktop-probe-unavailable'}})
    assert result == {'target': None, 'reason': 'host-key-unknown'}
    known = [{'target': 'a.tail.example', 'host_key_alias': 'a'}]
    assert choose(known, {'a.tail.example': {'usable': False}})['reason'] == 'no-usable-desktop'
