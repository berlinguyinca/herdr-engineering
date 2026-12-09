"""``herdr-eng panes --install-keys``: add the pane finder's key bindings to herdr's ``config.toml``.

Two ``[[keys.command]]`` entries inside one marked block: a popup (``prefix+f``, the finder with its preview drawn inside the
popup) and a docked pane (``prefix+shift+f``, the finder with a preview pane split to its right). Merging is idempotent (a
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
POPUP_KEYS = ("prefix+f", "prefix+alt+f", "prefix+ctrl+f")
PANE_KEYS = ("prefix+shift+f", "prefix+alt+shift+f", "prefix+ctrl+shift+f")


def default_config_path() -> Path:
    return Path(os.environ.get("HERDR_CONFIG_PATH") or Path.home() / ".config" / "herdr" / "config.toml")


def default_bound_keys(default_text: str) -> set[str]:
    """Every ``"prefix+..."`` chord in herdr's own default config (commented defaults count: they are bound)."""
    return {m.group(1).lower() for m in re.finditer(r'^#?\s*[a-z_]+\s*=\s*"([^"]*\+[^"]*)"', default_text, re.M)}


def user_bound_keys(text: str) -> set[str]:
    """Chords the user's config binds (``[keys]`` strings and ``[[keys.command]]`` keys), outside our own block."""
    data = tomllib.loads(strip_block(text))
    keys = data.get("keys", {}) if isinstance(data.get("keys"), dict) else {}
    found = {v.lower() for k, v in keys.items() if isinstance(v, str) and "+" in v}
    found |= {c["key"].lower() for c in keys.get("command", []) if isinstance(c, dict) and isinstance(c.get("key"), str)}
    return found


def strip_block(text: str) -> str:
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


def render_block(popup_key: str | None, pane_key: str | None, exe: str) -> str:
    q = shlex.quote(exe)
    parts = [BEGIN]
    if popup_key:
        parts.append(f'[[keys.command]]\nkey = "{popup_key}"\ntype = "popup"\ncommand = "{q} panes --popup"\nwidth = "90%"\nheight = "90%"\n')
    if pane_key:
        parts.append(f'[[keys.command]]\nkey = "{pane_key}"\ntype = "pane"\ncommand = "{q} panes"\n')
    parts.append(END + "\n")
    return "\n".join(parts)


def merge(text: str, default_text: str, exe: str) -> tuple[str, dict]:
    """(new config text, {"popup": key|None, "pane": key|None}). ``text`` must be valid TOML; the result is validated."""
    taken = default_bound_keys(default_text) | user_bound_keys(text)
    popup, pane = pick(POPUP_KEYS, taken), pick(PANE_KEYS, taken)
    block = render_block(popup, pane, exe)
    base = strip_block(text)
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
    tomllib.loads(new)
    return new, {"popup": popup, "pane": pane}


def install(path: Path, *, exe: str | None = None, dry_run: bool = False, reload: bool = True,
            herdr: str = "herdr") -> tuple[str, dict]:
    """Merge into ``path``. Returns (unified diff, chosen keys). Backs up and reloads unless ``dry_run``/``reload`` say no."""
    exe = exe or shutil.which("herdr-eng") or "herdr-eng"
    old = path.read_text() if path.exists() else ""
    try:
        default_text = subprocess.run([herdr, "--default-config"], capture_output=True, text=True, timeout=10,
                                      stdin=subprocess.DEVNULL, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        default_text = ""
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
