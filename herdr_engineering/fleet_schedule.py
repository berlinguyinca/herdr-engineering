"""``herdr-eng sweep schedule print``: example crontab, systemd-timer and launchd snippets for ``sweep watch``.

This module only builds text. It never writes a crontab, never touches ``~/.config/systemd`` or ``~/Library/LaunchAgents``,
never runs ``crontab``, ``systemctl`` or ``launchctl``. Installing anything is the person's decision: the sweep has no
autostart, no login persistence and no daemon unless they set one up themselves with these snippets.
"""
from __future__ import annotations

import shlex
import shutil

from .fleet_sweep_store import StoreError, parse_duration

MIN_INTERVAL_S = 60
LABEL = "us.metabolomics.herdr-sweep"
BANNER = ("# NOT INSTALLED. `herdr-eng sweep schedule print` only prints these examples. Nothing was written, enabled or started;\n"
          "# there is no autostart. Install one yourself only if you want it, and remove it the same way.")


def _seconds(text: str, what: str) -> int:
    secs = int(parse_duration(text))
    if secs < MIN_INTERVAL_S:
        raise StoreError(f"--{what} {text!r} is below the 1m minimum")
    return secs


def _cron_expr(secs: int) -> str | None:
    """A crontab schedule for a whole-minute or whole-hour interval that divides its unit evenly, else None."""
    if secs % 3600 == 0 and 24 % (secs // 3600) == 0 and secs // 3600 <= 24:
        h = secs // 3600
        return "0 * * * *" if h == 1 else ("0 0 * * *" if h == 24 else f"0 */{h} * * *")
    if secs % 60 == 0 and secs < 3600 and 60 % (secs // 60) == 0:
        m = secs // 60
        return "* * * * *" if m == 1 else f"*/{m} * * * *"
    return None


def _command(binary: str, full: bool, notify: bool) -> list[str]:
    return [binary, "sweep", "watch", *(["--full"] if full else []), *(["--notify"] if notify else [])]


def render(light: str, full: str, *, notify: bool = True, binary: str | None = None) -> str:
    """The text printed by ``sweep schedule print``. Raises ``StoreError`` for an unusable interval."""
    light_s, full_s = _seconds(light, "light"), _seconds(full, "full")
    exe = binary or shutil.which("herdr-eng") or "herdr-eng"
    jobs = [("light", light_s, _command(exe, False, notify)), ("full", full_s, _command(exe, True, notify))]
    out = [BANNER, "", "# ---- crontab (crontab -e) ----"]
    for name, secs, cmd in jobs:
        expr = _cron_expr(secs)
        out.append(f"{expr} {shlex.join(cmd)}  # {name}" if expr else f"# {name}: every {secs}s has no even crontab form, use a timer below")
    out += ["", "# ---- systemd user timers (~/.config/systemd/user/) ----"]
    for name, secs, cmd in jobs:
        out += [f"# herdr-sweep-{name}.service", "[Unit]", f"Description=herdr-eng sweep watch ({name}, one shot)", "[Service]", "Type=oneshot",
                f"ExecStart={shlex.join(cmd)}", "",
                f"# herdr-sweep-{name}.timer", "[Unit]", f"Description=herdr-eng sweep watch ({name})", "[Timer]", "OnBootSec=2min",
                f"OnUnitActiveSec={secs}s", "[Install]", "WantedBy=timers.target", ""]
    out += ["# enable by hand only if you want it:  systemctl --user enable --now herdr-sweep-light.timer herdr-sweep-full.timer", "",
            "# ---- launchd agents (~/Library/LaunchAgents/) ----",
            "# A LaunchAgent starts at every login and keeps running: that is persistence. Load it only if you decide you want that."]
    for name, secs, cmd in jobs:
        args = "".join(f"\n    <string>{_xml(a)}</string>" for a in cmd)
        out += [f"# {LABEL}.{name}.plist",
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
                f'<plist version="1.0"><dict>\n  <key>Label</key><string>{LABEL}.{name}</string>\n  <key>ProgramArguments</key><array>{args}\n  </array>\n'
                f"  <key>StartInterval</key><integer>{secs}</integer>\n  <key>RunAtLoad</key><false/>\n</dict></plist>", ""]
    out += ["# load by hand only if you want it:  launchctl bootstrap gui/$(id -u) <plist>   (undo: launchctl bootout gui/$(id -u) <plist>)"]
    return "\n".join(out)


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
