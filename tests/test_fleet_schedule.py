"""`sweep schedule print`: text only, correct intervals, and nothing is installed."""
import os
import plistlib
import re
import subprocess
import sys

import pytest

from herdr_engineering import fleet_schedule as sch
from herdr_engineering.fleet_sweep_store import StoreError
from tests.test_fleet_sweep import ROOT


@pytest.mark.parametrize("secs,expr", [(60, "* * * * *"), (600, "*/10 * * * *"), (1800, "*/30 * * * *"), (420, None), (3600, "0 * * * *"),
                                       (6 * 3600, "0 */6 * * *"), (86400, "0 0 * * *"), (5 * 3600, None), (90, None)])
def test_cron_expression(secs, expr):
    assert sch._cron_expr(secs) == expr


def test_render_has_all_three_forms_and_says_nothing_is_installed():
    text = sch.render("10m", "6h", binary="/usr/local/bin/herdr-eng")
    assert text.startswith("# NOT INSTALLED") and "no autostart" in text
    assert "*/10 * * * * /usr/local/bin/herdr-eng sweep watch --notify" in text
    assert "0 */6 * * * /usr/local/bin/herdr-eng sweep watch --full --notify" in text
    assert "OnUnitActiveSec=600s" in text and "OnUnitActiveSec=21600s" in text and "StartInterval" in text
    assert "persistence" in text and "RunAtLoad</key><false/>" in text


def test_launchd_snippets_are_valid_plists():
    text = sch.render("10m", "6h", binary="/bin/h&e")
    plists = re.findall(r"(<\?xml.*?</plist>)", text, re.S)
    assert len(plists) == 2
    docs = [plistlib.loads(p.encode()) for p in plists]
    assert docs[0]["StartInterval"] == 600 and docs[1]["StartInterval"] == 21600
    assert docs[0]["ProgramArguments"] == ["/bin/h&e", "sweep", "watch", "--notify"] and docs[0]["RunAtLoad"] is False


def test_no_notify_and_uneven_intervals():
    text = sch.render("7m", "5h", notify=False, binary="herdr-eng")
    assert "--notify" not in text.split("# ---- systemd")[0].replace("# NOT INSTALLED", "")
    assert "light: every 420s has no even crontab form" in text and "full: every 18000s" in text


@pytest.mark.parametrize("light", ["30s", "0m", "soon", ""])
def test_bad_intervals_are_refused(light):
    with pytest.raises(StoreError):
        sch.render(light, "6h")


def test_cli_prints_and_installs_nothing(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / "cfg"), XDG_STATE_HOME=str(tmp_path / "state"))
    done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "sweep", "schedule", "print", "--light", "10m", "--full", "6h"],
                          capture_output=True, text=True, cwd=ROOT, env=env, timeout=60, check=False)
    assert done.returncode == 0 and "NOT INSTALLED" in done.stdout and "*/10 * * * *" in done.stdout
    assert list(tmp_path.iterdir()) == []                      # no file or directory was created anywhere under HOME
    bad = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "sweep", "schedule", "print", "--light", "5s"],
                         capture_output=True, text=True, cwd=ROOT, env=env, timeout=60, check=False)
    assert bad.returncode == 2 and "1m minimum" in bad.stderr
