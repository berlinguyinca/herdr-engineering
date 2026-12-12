"""Standard local secret store: plain files at ONE fixed path on every host.

    ~/.config/herdr-engineering/secrets/<NAME>     directory 0700, files 0600, content = the value

NAME is ``[A-Z][A-Z0-9_]{1,63}`` (usually the env var the secret feeds). There is no encryption by
design (owner decision 2026-12-09): the contract is a fixed, discoverable location and strict modes.

Nothing in this module logs, prints or puts a value in an exception message.
"""
from __future__ import annotations

import errno
import os
import re
import socket
import stat
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
ENV_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DIR_MODE = 0o700
FILE_MODE = 0o600
MAX_SECRET_BYTES = 64 * 1024
LEGACY_LLM_NAME = "HERDR_LLM_API_KEY"
LEGACY_LLM_FILE = ("~", ".config", "herdr-engineering", "llm-api-key")
REGISTRY_ENV = "HERDR_SECRETS_REGISTRY"
FIX_PERMS = "herdr-eng secret fix-perms"


class SecretError(ValueError):
    """Bad name, bad value or unsafe file. Messages never contain a secret value."""


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise SecretError(f"invalid secret name {name!r}: must match [A-Z][A-Z0-9_]{{1,63}}")
    return name


def secrets_dir() -> Path:
    """The store directory (not created). HOME is read at call time."""
    return Path(os.path.expanduser("~")) / ".config" / "herdr-engineering" / "secrets"


def ensure_secrets_dir() -> Path:
    d = secrets_dir()
    if d.is_symlink():
        raise SecretError(f"{d} is a symlink (refused): the store must be a real directory")
    d.mkdir(parents=True, exist_ok=True)
    if stat.S_IMODE(d.stat().st_mode) != DIR_MODE:
        os.chmod(d, DIR_MODE)
    return d


def secret_path(name: str) -> Path:
    return secrets_dir() / validate_name(name)


def legacy_path(name: str) -> Path | None:
    if name == LEGACY_LLM_NAME:
        return Path(os.path.expanduser(os.path.join(*LEGACY_LLM_FILE)))
    return None


def _clean(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    return text if text.strip() else None


def _load(path: Path) -> tuple[str | None, str | None]:
    """(value, problem) from ONE open of PATH: O_NOFOLLOW|O_NONBLOCK, every check by fstat on that fd,
    then the read from the same fd. (None, None) = absent; (None, problem) = refused; never truncates."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)) or os.path.islink(path):
            return None, f"{path} is a symlink (refused)"
        return None, f"{path} cannot be opened: {exc.strerror}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"{path} is not a regular file"
        if st.st_uid != os.getuid():
            return None, f"{path} is not owned by the current user"
        mode = stat.S_IMODE(st.st_mode)
        if mode != FILE_MODE:
            return None, f"{path} mode {mode:04o}, want 0600 (fix: {FIX_PERMS})"
        if st.st_size > MAX_SECRET_BYTES:
            return None, f"{path} is larger than {MAX_SECRET_BYTES} bytes"
        try:
            raw = os.read(fd, MAX_SECRET_BYTES + 1)
        except OSError as exc:
            return None, f"{path} cannot be read: {exc.strerror}"
    finally:
        os.close(fd)
    if len(raw) > MAX_SECRET_BYTES:
        return None, f"{path} is larger than {MAX_SECRET_BYTES} bytes"
    if b"\x00" in raw:
        return None, f"{path} contains a NUL byte"
    value = _clean(raw)
    if value is None:
        return None, f"{path} is empty or not valid UTF-8"
    return value, None


def file_problem(path: Path) -> str | None:
    """Why PATH is not an acceptable secret file, or None when it is fine or absent."""
    return _load(path)[1]


def _read_file(path: Path, strict: bool = False) -> str | None:
    """Value from PATH, or None if absent/refused. strict: a refused file raises OSError
    (names the path, never the content)."""
    value, problem = _load(path)
    if problem and strict:
        raise OSError(problem)
    return value


def read_secret(name: str, env: Mapping[str, str] = os.environ, strict: bool = False) -> str | None:
    """Value for NAME: ``env[NAME]``, then the file named by ``env[NAME_FILE]``, then the store file,
    then (HERDR_LLM_API_KEY only) the legacy ``llm-api-key`` file. None when nothing is set.
    A symlinked store directory is never read. strict=True raises OSError for a file that exists but is refused."""
    validate_name(name)
    direct = env.get(name)
    if direct and direct.strip():
        return direct
    file_env = env.get(f"{name}_FILE")
    if file_env:
        value = _read_file(Path(os.path.expanduser(file_env)), strict)
        if value is not None:
            return value
    dproblem = dir_problem()
    if dproblem:
        if strict:
            raise OSError(dproblem)
    else:
        value = _read_file(secret_path(name), strict)
        if value is not None:
            return value
    legacy = legacy_path(name)
    return _read_file(legacy, strict) if legacy else None


def exists(name: str) -> bool:
    p = secret_path(name)
    if p.is_file():
        return True
    legacy = legacy_path(name)
    return bool(legacy and legacy.is_file())


def write_secret(name: str, value: str) -> Path:
    """Atomic write: temp file in the store dir (0600), fsync, rename. Refuses empty values."""
    validate_name(name)
    if value.endswith("\r\n"):
        value = value[:-2]
    elif value.endswith("\n"):
        value = value[:-1]
    if value.endswith(("\n", "\r")):
        raise SecretError("value must not end with more than one line ending (the reader strips one)")
    if not value.strip():
        raise SecretError("refusing to store an empty value")
    if "\x00" in value:
        raise SecretError("refusing to store a value containing a NUL byte")
    data = value.encode("utf-8")
    if len(data) > MAX_SECRET_BYTES:
        raise SecretError(f"value larger than {MAX_SECRET_BYTES} bytes")
    d = ensure_secrets_dir()
    target = d / name
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        os.fchmod(fd, FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return target


def _same_object(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _fix_child(dfd: int, name: str) -> str:
    """Repair one regular file in the store, addressed relative to the directory fd. Returns "fixed",
    "skipped" (symlink, FIFO, foreign-owned or already 0600: left alone) or "failed" (an owned regular
    file that could not be repaired). Every change is bound to the lstat-validated inode: through an fd
    opened O_NOFOLLOW when the file is readable, else chmod(follow_symlinks=False) followed by a
    re-lstat that must still name the same inode and now be 0600."""
    try:
        st = os.lstat(name, dir_fd=dfd)
    except OSError:
        return "skipped"
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) == FILE_MODE:
        return "skipped"
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)
    except PermissionError:
        # unreadable (e.g. 0000). No O_PATH on macOS: chmod without following, then prove it hit the same inode.
        try:
            os.chmod(name, FILE_MODE, dir_fd=dfd, follow_symlinks=False)
            after = os.lstat(name, dir_fd=dfd)
        except (NotImplementedError, OSError):
            return "failed"
        ok = _same_object(st, after) and stat.S_ISREG(after.st_mode) and stat.S_IMODE(after.st_mode) == FILE_MODE
        return "fixed" if ok else "failed"
    except OSError:
        return "failed"
    try:
        fst = os.fstat(fd)
        if not _same_object(st, fst):
            return "skipped"          # swapped between lstat and open: not the validated object
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid():
            return "skipped"
        try:
            os.fchmod(fd, FILE_MODE)
        except OSError:
            return "failed"
        return "fixed"
    finally:
        os.close(fd)


def fix_perms() -> list[str]:
    """chmod dir 0700 and files 0600; returns what changed. See fix_perms_report for failures."""
    return fix_perms_report()[0]


def fix_perms_report() -> tuple[list[str], list[str]]:
    """(changed, failed). Children are repaired through the directory fd, never by a second pathname
    lookup and never through a symlink. failed names owned regular files that could not be repaired."""
    d = secrets_dir()
    changed: list[str] = []
    failed: list[str] = []
    if d.is_symlink():
        raise SecretError(f"{d} is a symlink (refused): nothing was changed")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dfd = None
    if os.path.lexists(d):
        try:
            dfd = os.open(d, flags)
        except PermissionError:      # e.g. mode 0000: confirm an owned directory, restore access, reopen
            try:
                st0 = os.lstat(d)
                if stat.S_ISDIR(st0.st_mode) and st0.st_uid == os.getuid():
                    os.chmod(d, DIR_MODE, follow_symlinks=False)
                    changed.append(str(d))
                    dfd = os.open(d, flags)
            except (NotImplementedError, OSError):
                dfd = None
            if dfd is None:
                raise SecretError(f"cannot repair {d}: chmod 700 it manually") from None
        except NotADirectoryError:
            raise SecretError(f"{d} exists but is not a directory: move it aside (mv {d} {d}.old), "
                              "then run `herdr-eng secret set <NAME>`; nothing was changed") from None
        except OSError:
            dfd = None
    if dfd is None:
        _fix_legacy(changed, failed)
        return changed, failed
    try:
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return changed, failed
        if stat.S_IMODE(st.st_mode) != DIR_MODE:
            os.fchmod(dfd, DIR_MODE)
            changed.append(str(d))
        for name in sorted(os.listdir(dfd)):
            result = _fix_child(dfd, name)
            if result == "fixed":
                changed.append(name)
            elif result == "failed":
                failed.append(name)
    finally:
        os.close(dfd)
    _fix_legacy(changed, failed)
    return changed, failed


def _fix_legacy(changed: list[str], failed: list[str]) -> None:
    """The legacy llm-api-key file is read for HERDR_LLM_API_KEY, so its mode is repaired too."""
    lp = legacy_path(LEGACY_LLM_NAME)
    if lp is None:
        return
    try:
        pfd = os.open(lp.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return
    try:
        result = _fix_child(pfd, lp.name)
        if result == "fixed":
            changed.append(str(lp))
        elif result == "failed":
            failed.append(str(lp))
    finally:
        os.close(pfd)


# ---- registry ---------------------------------------------------------------------------------

def short_hostname() -> str:
    return socket.gethostname().split(".")[0].lower()


def registry_path() -> Path:
    override = os.environ.get(REGISTRY_ENV)
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / "secrets_registry.yaml"   # package data, so an installed copy has it


@dataclass(frozen=True)
class RegistryEntry:
    name: str
    purpose: str = ""
    env: tuple[str, ...] = ()
    consumers: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ("all",)
    optional: bool = False
    external: bool = False       # lives outside the store (e.g. ~/.aws); documented only

    def applies_to(self, host: str) -> bool:
        return "all" in self.hosts or host in self.hosts


def _registry_strings(item: dict, key: str, where: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    """A registry field that is a string or a list of strings; a scalar string is wrapped, never split."""
    val = item.get(key)
    if val is None or val == []:
        return default
    if isinstance(val, str):
        return (val,)
    if isinstance(val, list) and all(isinstance(v, str) for v in val):
        return tuple(val)
    raise SecretError(f"{where}: `{key}` must be a string or a list of strings")


def _registry_bool(item: dict, key: str, where: str) -> bool:
    """Only a real YAML boolean: the string "false" must not silently become True."""
    val = item.get(key, False)
    if not isinstance(val, bool):
        raise SecretError(f"{where}: `{key}` must be true or false (an unquoted YAML boolean), not {type(val).__name__}")
    return val


def load_registry(path: Path | None = None) -> list[RegistryEntry]:
    import yaml
    p = path or registry_path()
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise SecretError(f"cannot read the secrets registry {p}: {type(exc).__name__}") from None
    if not isinstance(doc, dict):
        raise SecretError(f"secrets registry {p} is not a mapping")
    if "secrets" not in doc:
        raise SecretError(f"secrets registry {p} has no `secrets` key (found: {sorted(map(str, doc))})")
    items = doc["secrets"]
    if not isinstance(items, list):
        raise SecretError(f"secrets registry {p}: `secrets` must be a list of mappings, not {type(items).__name__}")
    out: list[RegistryEntry] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise SecretError(f"secrets registry {p}: item {i} of `secrets` must be a mapping with a string `name`")
        try:
            name = validate_name(item["name"])
        except SecretError as exc:
            raise SecretError(f"secrets registry {p}: item {i}: {exc}") from None
        where = f"secrets registry {p}: item {i} ({name})"
        out.append(RegistryEntry(
            name=name, purpose=str(item.get("purpose", "")),
            env=_registry_strings(item, "env", where), consumers=_registry_strings(item, "consumers", where),
            hosts=tuple(h.lower() for h in _registry_strings(item, "hosts", where, default=("all",))),
            optional=_registry_bool(item, "optional", where), external=_registry_bool(item, "external", where)))
    return out


@dataclass
class Entry:
    name: str
    status: str                      # ok | bad-mode | missing | optional-missing | unregistered | invalid-name | legacy
    mode: str | None = None
    size: int | None = None
    mtime: float | None = None
    age_seconds: int | None = None
    fix: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "mode": self.mode, "size": self.size,
                "mtime": self.mtime, "age_seconds": self.age_seconds, "fix": self.fix}


def dir_problem() -> str | None:
    d = secrets_dir()
    if d.is_symlink():
        return f"{d} is a symlink (refused): the store must be a real directory"
    try:
        st = d.stat()
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return f"{d} is not a directory"
    if stat.S_IMODE(st.st_mode) != DIR_MODE:
        return f"{d} mode {stat.S_IMODE(st.st_mode):04o}, want 0700 (fix: {FIX_PERMS})"
    return None


def _entry_for(path: Path, status_ok: str = "ok") -> Entry:
    st = path.stat()
    mode = stat.S_IMODE(st.st_mode)
    entry = Entry(name=path.name, status=status_ok, mode=f"{mode:04o}", size=st.st_size,
                  mtime=st.st_mtime, age_seconds=max(0, int(time.time() - st.st_mtime)))
    problem = file_problem(path)
    if mode != FILE_MODE or problem:
        entry.status = "bad-mode" if mode != FILE_MODE else "unsafe"
        entry.fix = FIX_PERMS if mode != FILE_MODE else problem
    return entry


def list_entries(host: str | None = None, registry: list[RegistryEntry] | None = None) -> list[Entry]:
    host = host or short_hostname()
    registry = load_registry() if registry is None else registry
    by_name = {r.name: r for r in registry}
    entries: dict[str, Entry] = {}
    d = secrets_dir()
    if d.is_symlink():
        return [Entry(name=d.name, status="unsafe", fix=dir_problem())]
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.name.startswith("."):
                continue
            if p.is_symlink() or not p.is_file():
                entries[p.name] = Entry(name=p.name, status="unsafe", fix=file_problem(p) or f"{p} is not a regular file")
                continue
            if not NAME_RE.fullmatch(p.name):
                e = _entry_for(p)
                e.status = "invalid-name"
                entries[p.name] = e
                continue
            e = _entry_for(p)
            if p.name not in by_name and e.status == "ok":
                e.status = "unregistered"
            entries[p.name] = e
    for r in registry:
        if r.external or r.name in entries or not r.applies_to(host):
            continue
        legacy = legacy_path(r.name)
        if legacy and os.path.lexists(legacy) and not legacy.is_file():
            entries[r.name] = Entry(name=r.name, status="unsafe",
                                    fix=file_problem(legacy) or f"{legacy} is not a regular file")
            continue
        if legacy and legacy.is_file():
            e = _entry_for(legacy, "legacy")
            e.name = r.name
            entries[r.name] = e
            continue
        entries[r.name] = Entry(
            name=r.name, status="optional-missing" if r.optional else "missing",
            fix=f"herdr-eng secret set {r.name}")
    return [entries[k] for k in sorted(entries)]


def missing_for_host(host: str | None = None, registry: list[RegistryEntry] | None = None) -> list[str]:
    return [e.name for e in list_entries(host, registry) if e.status == "missing"]
