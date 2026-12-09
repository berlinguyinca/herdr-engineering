#!/usr/bin/env bash
# Find stubs, mocks, fakes, placeholders and demo fallbacks in shipped (non-test) code.
# Usage: stub_scan.sh [DIR] (defaults to .). Exit 2 when anything is found, 0 when clean.
# Run it locally on the worktree AND on the deployed tree (ssh host 'bash -s' < stub_scan.sh /opt/app).
set -u
dir="${1:-.}"
pat='(\bstub\b|-stub\b|_stub\b|\bmock(ed|s)?\b|\bfake\b|\bdummy\b|placeholder|not ?implemented|NotImplementedError|TODO|FIXME|XXX|demo[_ -]?(data|mode|fallback)|return (all|every) peaks|hard-?coded (for now|result)|for now\b|temporary (hack|workaround)|lorem ipsum)'
hits=$(grep -rInE -i "$pat" "$dir" \
  --include='*.py' --include='*.ts' --include='*.tsx' --include='*.js' --include='*.go' --include='*.scala' \
  --include='*.java' --include='*.rs' --include='*.html' --include='*.vue' --include='*.svelte' \
  --exclude-dir=node_modules --exclude-dir=.git --exclude-dir=.venv --exclude-dir=venv --exclude-dir=vendor \
  --exclude-dir=tests --exclude-dir=test --exclude-dir=__tests__ --exclude-dir=e2e --exclude-dir=dist --exclude-dir=build \
  2>/dev/null | grep -v -E '(_test\.go|\.test\.|\.spec\.|test_[^/]*\.py):' | grep -v -E 'placeholder="' )
if [ -n "$hits" ]; then
  echo "$hits" | head -100
  echo
  echo "STUB SCAN: $(echo "$hits" | wc -l | tr -d ' ') suspicious line(s) in shipped code under $dir."
  echo "Next: replace each stand-in with the real implementation (or the real dependency), then run this scan again."
  echo "A line that is genuinely fine (e.g. a UI placeholder attribute) goes in the final report with the reason."
  exit 2
fi
echo "STUB SCAN: clean ($dir)"
