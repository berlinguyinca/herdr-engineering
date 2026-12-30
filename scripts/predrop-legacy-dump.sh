#!/usr/bin/env bash
# Operator prerequisite for retiring the old recovery cache. No schema or data changes.
set -euo pipefail
umask 077
if [[ $# != 1 || -z "$1" || -z "${PGDATABASE:-}" || -z "${PGHOST:-}" || -z "${PGUSER:-}" ]]; then
  echo 'Set PGHOST, PGUSER and PGDATABASE and supply a new output file.' >&2
  exit 2
fi
export LC_ALL=C
out=$1
[[ $out == /* ]] || out="$PWD/$out"
if [[ -e "$out" || -L "$out" ]]; then
  echo 'Refusing to replace an existing backup.' >&2
  exit 1
fi
dir=$(dirname "$out")
part=$(mktemp "$dir/.checkpoint-dump.XXXXXXXX")
trap 'rm -f -- "$part"' EXIT
tables=()
for suffix in manifests rows covered active; do
  tables+=("--table=public.recovery_checkpoint_${suffix}")
done
pg_dump --no-password --format=custom --strict-names "${tables[@]}" --file="$part"
[[ -s "$part" ]] || { echo 'Empty checkpoint dump.' >&2; exit 1; }
pg_restore --exit-on-error --file=/dev/null "$part"
# Link within the same directory. Even a concurrently created destination is never replaced.
python3 - "$part" "$out" <<'PY'
import os
import sys
with open(sys.argv[1], "rb") as dump:
    os.fsync(dump.fileno())
os.link(sys.argv[1], sys.argv[2])
PY
echo 'Verified a private checkpoint archive. No database changes were made.'
