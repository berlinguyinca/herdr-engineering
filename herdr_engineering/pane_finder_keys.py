"""``herdr-eng panes --install-keys``: add the pane finder's key bindings to herdr's ``config.toml``.

Two ``[[keys.command]]`` entries inside one marked block: the overview popup (``prefix+o``, the finder with its preview drawn
inside the popup) and a docked pane (``prefix+shift+o``, the finder with a preview pane split to its right). The owner asked
for ``prefix+o``; herdr's defaults bind it to ``open_notification_target``, so that action is moved to a free chord with
one marked line in ``[keys]``. A chord the USER bound is never taken or moved. Merging is idempotent (a
current block is left alone, an older one is replaced), never touches anything outside the block, picks a free key when the
wanted one is already bound (by herdr's defaults or by the user), backs the file up before writing and writes atomically.
"""
from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

MARKER = "herdr-eng-panes:managed"
BEGIN, END = f"# {MARKER} begin", f"# {MARKER} end"
POPUP_KEYS = ("prefix+o", "prefix+f", "prefix+alt+f")
PANE_KEYS = ("prefix+shift+o", "prefix+shift+f", "prefix+alt+shift+f")
RELOCATE_KEYS = ("prefix+alt+o", "prefix+ctrl+o", "prefix+alt+n")
UPDATE_KEYS = ("prefix+u", "prefix+alt+u", "prefix+ctrl+u")   # `herdr-eng update` in a popup (fabric_update.py)
_MANAGED_LINE = re.compile(rf"^[a-z_]+[ \t]*=[ \t]*\"[^\"\n]*\"[ \t]*# {re.escape(MARKER)} \(moved[^\n]*\n?", re.M)


class ConfigError(Exception):
    """The config cannot be edited safely; nothing was written."""


def check_block(text: str) -> None:
    """Our block must be absent or exactly one begin followed by its end; anything else is refused, never guessed at."""
    begins = [m.start() for m in re.finditer(rf"^{re.escape(BEGIN)}", text, re.M)]
    ends = [m.start() for m in re.finditer(rf"^{re.escape(END)}", text, re.M)]
    if not begins and not ends:
        return
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise ConfigError(f"the config has an unbalanced '{BEGIN}' / '{END}' marker pair; fix or remove it by hand first "
                          "(nothing was changed)")


def default_config_path() -> Path:
    return Path(os.environ.get("HERDR_CONFIG_PATH") or Path.home() / ".config" / "herdr" / "config.toml")


def default_bound_keys(default_text: str) -> set[str]:
    """Every ``"prefix+..."`` chord in herdr's own default config (commented defaults count: they are bound)."""
    return set(default_actions(default_text))


def default_actions(default_text: str) -> dict[str, str]:
    """chord -> herdr action name, from herdr's own default config (commented defaults count: they are bound)."""
    return {m.group(2).lower(): m.group(1)
            for m in re.finditer(r'^#?\s*([a-z_]+)\s*=\s*"([^"]*\+[^"]*)"', default_text, re.M)}


def user_actions(text: str) -> set[str]:
    data = tomllib.loads(strip_block(text))
    keys = data.get("keys", {}) if isinstance(data.get("keys"), dict) else {}
    return {k for k, v in keys.items() if isinstance(v, str)}


def user_bound_keys(text: str) -> set[str]:
    """Chords the user's config binds (``[keys]`` strings and ``[[keys.command]]`` keys), outside our own block."""
    data = tomllib.loads(strip_block(text))
    keys = data.get("keys", {}) if isinstance(data.get("keys"), dict) else {}
    found = {v.lower() for k, v in keys.items() if isinstance(v, str) and "+" in v}
    found |= {c["key"].lower() for c in keys.get("command", []) if isinstance(c, dict) and isinstance(c.get("key"), str)}
    return found


def strip_block(text: str) -> str:
    """``text`` without our block and without our marked relocation lines."""
    text = _MANAGED_LINE.sub("", text)
    lines, out, skip = text.splitlines(True), [], False
    for ln in lines:
        if ln.startswith(BEGIN):
            skip = True
        if not skip:
            out.append(ln)
        if skip and ln.startswith(END):
            skip = False
    return "".join(out)


def pick(candidates, taken: set[str]) -> str | None:
    return next((c for c in candidates if c not in taken), None)


def render_block(popup_key: str | None, pane_key: str | None, exe: str, keys_table: str = "",
                 update_key: str | None = None) -> str:
    q = shlex.quote(exe)
    parts = [BEGIN]
    if keys_table:
        parts.append(f"[keys]\n{keys_table}")
    if popup_key:
        parts.append(f'[[keys.command]]\nkey = "{popup_key}"\ntype = "popup"\ncommand = "{q} panes --popup"\nwidth = "90%"\nheight = "90%"\n')
    if pane_key:
        parts.append(f'[[keys.command]]\nkey = "{pane_key}"\ntype = "pane"\ncommand = "{q} panes"\n')
    if update_key:
        parts.append(f'[[keys.command]]\nkey = "{update_key}"\ntype = "popup"\ncommand = "{q} update --wait"\nwidth = "90%"\nheight = "80%"\n')
    parts.append(END + "\n")
    return "\n".join(parts)


def merge(text: str, default_text: str, exe: str) -> tuple[str, dict]:
    """(new config text, {"popup": key|None, "pane": key|None}). ``text`` must be valid TOML; the result is validated."""
    check_block(text)
    defaults, user = default_actions(default_text), user_bound_keys(text)
    taken = set(defaults) | user
    moved = None
    want = POPUP_KEYS[0]
    action = defaults.get(want)
    if want not in user and action and action not in user_actions(text):
        to = pick(RELOCATE_KEYS, taken)
        if to:   # free the owner's chosen chord by moving herdr's default action to a free chord
            moved = (action, want, to)
            taken = (taken - {want}) | {to}
    popup, pane = pick(POPUP_KEYS, taken), pick(PANE_KEYS, taken)
    update = pick(UPDATE_KEYS, taken | {popup, pane})
    line = f'{moved[0]} = "{moved[2]}"  # {MARKER} (moved from {moved[1]})\n' if moved else ""
    text = _MANAGED_LINE.sub("", text)

    def user_keys_header(t: str):
        b0, b1 = t.find(BEGIN), t.find(END)
        return next((m for m in re.finditer(r"^\[keys\][ \t]*(?:#[^\n]*)?(?:\n|\Z)", t, re.M)
                     if not (0 <= b0 <= m.start() <= b1)), None)   # the user's own [keys], never the one in our block

    def with_line(t: str) -> str:   # the user already has a [keys] table: the moved action must live inside it
        m = user_keys_header(t)
        if not (line and m):
            return t
        head = t[:m.end()]
        return head + ("" if head.endswith("\n") else "\n") + line + t[m.end():]

    in_user_table = bool(line and user_keys_header(text))
    block = render_block(popup, pane, exe, line if line and not in_user_table else "", update)
    base = with_line(strip_block(text))
    text = with_line(text)
    had = BEGIN in text
    if had:   # replace in place so the block keeps its position
        lines, out, done = text.splitlines(True), [], False
        i = 0
        while i < len(lines):
            if lines[i].startswith(BEGIN) and not done:
                out.append(block)
                while i < len(lines) and not lines[i].startswith(END):
                    i += 1
                done = True
            else:
                out.append(lines[i])
            i += 1
        new = "".join(out)
    else:
        new = base + ("" if not base or base.endswith("\n") else "\n") + ("\n" if base else "") + block
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as e:          # our own output, not the user's file: never blame theirs
        raise ConfigError(f"merging the bindings produced invalid TOML ({e}); nothing was changed") from e
    return new, {"popup": popup, "pane": pane, "update": update, "moved": moved}


def install(path: Path, *, exe: str | None = None, dry_run: bool = False, reload: bool = True,
            herdr: str | None = None) -> tuple[str, dict]:
    """Merge into ``path`` (a symlink is followed, so the link survives). Returns (unified diff, chosen keys). Backs up and
    reloads unless ``dry_run``/``reload`` say no. Raises ConfigError, writing nothing, when herdr's defaults cannot be read
    (without them a chord herdr already binds could be taken) or our marker block is damaged."""
    from .pane_finder import herdr_bin
    herdr = herdr or herdr_bin()
    exe = exe or shutil.which("herdr-eng") or "herdr-eng"
    path = path.resolve()
    old = path.read_text() if path.exists() else ""
    tomllib.loads(old)            # the user's own file first: its TOML error is the one to report, herdr or not
    try:
        done = subprocess.run([herdr, "--default-config"], capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL, check=False)
        default_text = done.stdout if done.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        default_text = ""
    if not default_actions(default_text):
        raise ConfigError(f"cannot read herdr's default key bindings from '{herdr} --default-config'; refusing to edit the "
                          "config without them (set HERDR_BIN_PATH to the herdr binary)")
    new, chosen = merge(old, default_text, exe)
    diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), str(path), str(path) + " (new)"))
    if dry_run or new == old:
        return diff, chosen
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + f".bak-{int(os.path.getmtime(path))}-{os.getpid()}"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-config-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if reload:
        subprocess.run([herdr, "server", "reload-config"], capture_output=True, timeout=10, stdin=subprocess.DEVNULL, check=False)
    return diff, chosen
