#!/usr/bin/env bash
# Install the locked artifact skill for Codex, Claude, Pi and OpenCode.
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1
root="$(cd "$(dirname "$0")/.." && pwd)"
offline=0
case "${1:-}" in --offline) offline=1 ;; "") ;; *) echo "usage: install-artifacts.sh [--offline]" >&2; exit 2 ;; esac
if [ "$offline" = 1 ]; then
  export GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL="" GIT_TERMINAL_PROMPT=0
fi
die() { printf 'herdr-artifacts not installed: %s\n' "$*" >&2; exit 1; }
[ -z "${HERDR_ARTIFACT_REF:-}" ] || die "HERDR_ARTIFACT_REF is retired; update lock/upstreams.yaml"
pin="$(awk '/^  herdr-artifacts:/{found=1; next} /^  [^ ]/{found=0} found && /^    revision:/{gsub(/"/,"",$2);print $2;exit}' "$root/lock/upstreams.yaml")"
[[ "$pin" =~ ^[0-9a-f]{40}$ ]] || die "invalid revision in lock/upstreams.yaml"
repo="${HERDR_ARTIFACT_REPO:-$root/../herdr-artifacts}"
cache="${HERDR_ARTIFACT_CACHE:-$HOME/.local/share/herdr-artifacts/$pin}"
files=(install/install.sh skill/herdr-artifact/SKILL.md skill/herdr-artifact/scripts/herdr-artifact)
resolve_pin() {
  local file resolved
  resolved="$(git -C "$1" rev-parse -q --verify "$pin^{commit}" 2>/dev/null)" || return 1
  for file in "${files[@]}"; do
    git -C "$1" cat-file blob "$resolved:$file" >/dev/null 2>&1 || return 1
  done
  printf '%s\n' "$resolved"
}
if ! sha="$(resolve_pin "$repo")"; then
  repo="$cache"
  legacy="$HOME/.local/share/herdr-artifacts/${pin:0:7}"
  if [ -z "${HERDR_ARTIFACT_CACHE:-}" ] && ! resolve_pin "$cache" >/dev/null && resolve_pin "$legacy" >/dev/null; then
    repo="$legacy"
  fi
  if ! sha="$(resolve_pin "$repo")"; then
    [ "$offline" = 0 ] || die "missing pinned checkout or cache for $pin"
    if [ ! -d "$repo/.git" ]; then
      git clone --quiet https://github.com/berlinguyinca/herdr-artifacts.git "$repo" || die "clone failed"
    else
      git -C "$repo" fetch --quiet origin || die "fetch failed"
    fi
    sha="$(resolve_pin "$repo")" || die "missing revision $pin"
  fi
fi
[[ "$sha" == "$pin" ]] || die "revision mismatch"
# Extract only committed files so local edits and future checkouts cannot change the linked skill.
base="$HOME/.local/share/herdr-engineering/artifact-skills"
mkdir -p "$base"
target="$base/$sha"
stage="$(mktemp -d "$base/stage.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
# The locked revision contains these three files. Read raw blobs without
# archive substitutions, export filters, or local newline conversion.
for file in "${files[@]}"; do
  mkdir -p "$stage/$(dirname "$file")"
  git -C "$repo" cat-file blob "$sha:$file" >"$stage/$file" || die "cannot read pinned $file"
done
chmod 755 "$stage/install/install.sh" "$stage/skill/herdr-artifact/scripts/herdr-artifact"
if [ ! -e "$target" ] && [ ! -L "$target" ]; then
  python3 -c 'import os,sys; os.rename(*sys.argv[1:])' "$stage" "$target" || die "cannot publish extracted files"
else
  if [ ! -d "$target" ] || [ -L "$target" ]; then die "invalid extracted directory"; fi
  if [ -n "$(find "$target" ! -type d ! -type f -print -quit)" ]; then
    die "unexpected file type in extracted directory"
  fi
  diff -qr "$stage" "$target" >/dev/null || die "extracted files do not match revision $sha"
fi
"$target/install/install.sh" || die "upstream installation failed"
if [ -n "${HERDR_ARTIFACT_SKILL_ROOT:-}" ]; then
  dirs=("$HERDR_ARTIFACT_SKILL_ROOT"/{codex,claude,pi,opencode}/skills)
else
  dirs=("${CODEX_HOME:-$HOME/.codex}/skills" "${CLAUDE_SKILLS_DIR:-$HOME/.claude/skills}" "${PI_SKILLS_DIR:-$HOME/.pi/agent/skills}" "${OPENCODE_SKILLS_DIR:-$HOME/.config/opencode/skills}")
fi
custom=0
for dir in "${dirs[@]}"; do
  if cmp -s "$target/skill/herdr-artifact/SKILL.md" "$dir/herdr-artifact/SKILL.md"; then
    wrapper="$dir/herdr-artifact/scripts/herdr-artifact"
    [ -f "$wrapper" ] || die "missing $wrapper"
    [ -x "$wrapper" ] || die "non-executable $wrapper"
    cmp -s "$target/skill/herdr-artifact/scripts/herdr-artifact" "$wrapper" || die "unverified $wrapper"
    continue
  else
    [ "$?" = 1 ] || die "cannot compare $dir/herdr-artifact/SKILL.md"
    if [ -f "$dir/herdr-artifact/SKILL.md" ]; then
      printf 'customized artifact skill preserved: %s\n' "$dir/herdr-artifact" >&2
      custom=1
      continue
    fi
    die "missing $dir/herdr-artifact/SKILL.md"
  fi
done
[ "$custom" = 0 ] || exit 42
printf 'herdr-artifacts: verified SKILL.md in four harnesses against %s\n' "$sha"
