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


def _string_list(data: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, list):
        raise PipelineConfigError(f"{key} must be a list, not {type(value).__name__}")
    for i, item in enumerate(value):
        if not isinstance(item, str):
            raise PipelineConfigError(f"{key}[{i}] must be a string, not {type(item).__name__}")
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
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PipelineConfigError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PipelineConfigError("the file must be a mapping with at least `mode`")
    raw_mode = data.get("mode")
    if isinstance(raw_mode, bool):  # YAML 1.1 reads an unquoted `on` / `off` as a boolean
        raw_mode = Mode.ON if raw_mode else Mode.OFF
    try:
        mode = Mode(raw_mode)
    except ValueError as exc:
        allowed = " | ".join(m.value for m in Mode)
        raise PipelineConfigError(f"mode must be {allowed}, not {raw_mode!r}") from exc
    globs = _string_list(data, "risky_globs", DEFAULT_RISKY_GLOBS)
    for i, glob in enumerate(globs):
        _check_glob(i, glob)
    logins = _string_list(data, "trusted_logins", DEFAULT_TRUSTED_LOGINS)
    return PipelineConfig(mode=mode, risky_globs=globs, trusted_logins=logins)


def read_pipeline_config(repo: Path, ref: str) -> PipelineConfig | None:
    """The config at `ref`; None when the file is absent there (not enrolled). An invalid file raises."""
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}:{PIPELINE_FILE}"], cwd=repo, capture_output=True
    )
    if exists.returncode != 0:
        return None
    shown = subprocess.run(
        ["git", "show", f"{ref}:{PIPELINE_FILE}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return parse_pipeline_config(shown.stdout)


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
