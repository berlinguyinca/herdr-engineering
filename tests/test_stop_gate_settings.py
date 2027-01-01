"""A configured STOP gate must fail closed when its configuration becomes unavailable."""

from herdr_engineering.stop_gate import SETTINGS_REL, StopGate


def test_a_broken_settings_link_is_not_an_absent_setting(tmp_path):
    settings = tmp_path / SETTINGS_REL
    settings.parent.mkdir(parents=True)
    settings.symlink_to(tmp_path / "unavailable")
    assert StopGate("supervisor-dispatch", tmp_path).refusal()
