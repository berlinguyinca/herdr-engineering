#!/usr/bin/env bash
# Reports visual readiness only. GitHub branch protection still decides mergeability.
set -euo pipefail
root="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
base="$(git -C "$root" rev-parse --verify 'refs/remotes/origin/main^{commit}')"
target="$(git -C "$root" rev-parse --verify --end-of-options "${1:-HEAD}^{commit}")"
if [[ "$target" != "$base" ]] && git -C "$root" diff --quiet "$base...$target" -- packages; then
  echo "No packages changes relative to origin/main."
  exit 0
fi
exec python3 "$root/deploy/control-plane/main_visual_gate.py" "$base"
