"""The per-repository review pipeline file (`.herdr/pipeline.yaml`) and the risky-path matcher."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import yaml

PIPELINE_FILE = ".herdr/pipeline.yaml"

DEFAULT_RISKY_GLOBS: tuple[str, ...] = (
    "deploy/**",
    "**/migrations/**",
    "**/*.sql",
    "**/*security*/**",
    "**/*auth*",
    "**/*auth*/**",
    "**/secrets*",
    "herdr_engineering/review_gate/**",
)
DEFAULT_TRUSTED_LOGINS: tuple[str, ...] = ("berlinguyinca",)


class Mode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"
    ON = "on"


@dataclass(frozen=True)
class PipelineConfig:
    mode: Mode
    risky_globs: tuple[str, ...]
    trusted_logins: tuple[str, ...]


class PipelineConfigError(ValueError):
    """The pipeline file is present but not valid."""


class _NoBoolLoader(yaml.SafeLoader):
    """SafeLoader that leaves on/off/yes/no/true/false as strings: `mode: on` is the word, not a YAML boolean."""


_NoBoolLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _string_list(data: dict[str, object], key: str) -> list[str] | None:
    """The key's value as a list of strings, or None when the key is absent."""
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, list):
        raise PipelineConfigError(f"{key} must be a list, not {type(value).__name__}")
    for i, item in enumerate(value):
        if not isinstance(item, str):
            raise PipelineConfigError(f"{key}[{i}] must be a string, not {type(item).__name__}")
    return value


def _globs(data: dict[str, object]) -> tuple[str, ...]:
    value = _string_list(data, "risky_globs")
    if value is None:
        return DEFAULT_RISKY_GLOBS
    if not value:
        raise PipelineConfigError("risky_globs must not be empty (omit it for the defaults)")
    return tuple(value)


def _logins(data: dict[str, object]) -> tuple[str, ...]:
    value = _string_list(data, "trusted_logins")
    if value is None:
        return DEFAULT_TRUSTED_LOGINS
    for i, item in enumerate(value):
        if not item.strip():
            raise PipelineConfigError(f"trusted_logins[{i}] must not be empty")
        if item != item.strip() or any(c.isspace() for c in item):
            raise PipelineConfigError(f"trusted_logins[{i}] ({item!r}) must not contain whitespace")
    return tuple(value)


def _check_glob(i: int, glob: str) -> None:
    if not glob.strip() or glob.startswith("/") or ".." in glob.split("/"):
        raise PipelineConfigError(
            f"risky_globs[{i}] must be a repo-relative glob (not empty, no leading /, no ..)"
        )
    if "**" in glob and set(glob) <= {"*", "/"}:
        raise PipelineConfigError(f"risky_globs[{i}] ({glob!r}) would match every path")


def parse_pipeline_config(text: str) -> PipelineConfig:
    try:
        data = yaml.load(text, Loader=_NoBoolLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise PipelineConfigError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PipelineConfigError("the file must be a mapping with at least `mode`")
    raw_mode = data.get("mode")
    try:
        mode = Mode(raw_mode)
    except ValueError as exc:
        allowed = " | ".join(m.value for m in Mode)
        raise PipelineConfigError(f"mode must be {allowed}, not {raw_mode!r}") from exc
    globs = _globs(data)
    for i, glob in enumerate(globs):
        _check_glob(i, glob)
    logins = _logins(data)
    return PipelineConfig(mode=mode, risky_globs=globs, trusted_logins=logins)


def _git(repo: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    except OSError as exc:
        raise PipelineConfigError(f"cannot run git in {repo}: {exc}") from exc
    if done.returncode != 0:
        raise PipelineConfigError(f"git {' '.join(args)} failed in {repo}: {done.stderr.strip()}")
    return done.stdout


def read_pipeline_config(repo: Path, ref: str) -> PipelineConfig | None:
    """The config at `ref`; None only when the file is absent at that valid ref (not enrolled).

    An invalid file, a bad ref, a directory that is not a git repository or any other git failure
    raises PipelineConfigError: a broken lookup must never read as "not enrolled".
    """
    _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if not _git(repo, "ls-tree", "--name-only", ref, "--", PIPELINE_FILE).strip():
        return None
    return parse_pipeline_config(_git(repo, "show", f"{ref}:{PIPELINE_FILE}"))


def glob_regex(glob: str) -> re.Pattern[str]:
    """`**/` = any directories (or none), `**` = anything, `*` = anything but `/`, `?` = one non-`/` character.
    A trailing `/` means everything below: `deploy/` is `deploy/**`. Case-insensitive."""
    if glob.endswith("/"):
        glob = glob.rstrip("/") + "/**"
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out, re.IGNORECASE)


def risky_paths(globs: Sequence[str], paths: Iterable[str]) -> list[str]:
    """The paths matching any glob. For a rename the caller passes both the old and the new name."""
    patterns = [glob_regex(g) for g in globs]
    return [p for p in paths if any(r.fullmatch(p) for r in patterns)]
