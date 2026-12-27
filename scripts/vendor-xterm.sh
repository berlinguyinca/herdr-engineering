#!/usr/bin/env bash
# Re-vendor xterm.js for the dashboard's live terminal. Usage: vendor-xterm.sh <empty scratch dir>
# Packs the pinned releases from npm WITHOUT running their scripts, checks each tarball's sha512 against the registry's
# dist.integrity, and copies only the modules, the stylesheet and the licence into packages/vendor/xterm/ (served like any
# other dashboard file). Then writes SHA256SUMS, which tests/control_plane/test_xterm_vendor.py checks.
set -euo pipefail
XTERM=6.0.0
FIT=0.11.0
work=${1:?usage: vendor-xterm.sh <empty scratch dir>}
here=$(cd "$(dirname "$0")" && pwd)
dest="$(dirname "$here")/packages/vendor/xterm"
mkdir -p "$work" "$dest"
[ -z "$(ls -A "$work")" ] || { echo "scratch dir $work is not empty" >&2; exit 1; }
cd "$work"
fetch() {   # fetch PACKAGE@VERSION TARBALL DIR
  npm pack "$1" --ignore-scripts --silent >/dev/null
  local want got
  want=$(npm view "$1" dist.integrity)
  got="sha512-$(openssl dgst -sha512 -binary "$2" | openssl base64 -A)"
  [ "$want" = "$got" ] || { echo "integrity mismatch for $1: registry $want, tarball $got" >&2; exit 1; }
  mkdir "$3" && tar -xzf "$2" -C "$3"
  echo "$1 $got"
}
fetch "@xterm/xterm@$XTERM" "xterm-xterm-$XTERM.tgz" xterm
fetch "@xterm/addon-fit@$FIT" "xterm-addon-fit-$FIT.tgz" fit
cp xterm/package/lib/xterm.mjs xterm/package/css/xterm.css xterm/package/LICENSE fit/package/lib/addon-fit.mjs "$dest/"
sed -i.bak '/^\/\/# sourceMappingURL=/d' "$dest/xterm.mjs" "$dest/addon-fit.mjs" && rm "$dest"/*.bak   # the maps are not vendored
(cd "$dest" && sha256sum LICENSE addon-fit.mjs xterm.css xterm.mjs > SHA256SUMS)
cat "$dest/SHA256SUMS"
