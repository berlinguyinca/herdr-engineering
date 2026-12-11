#!/usr/bin/env bash
# Find stubs, mocks, fakes, placeholders and demo fallbacks in shipped (non-test) code.
# Usage: stub_scan.sh [DIR] (defaults to .). Exit 2 when anything is found, 0 when clean,
# 3 when the scan itself failed (unreadable path, grep/find error, zero files scanned).
# Run it locally on the worktree AND on the deployed tree (ssh host 'bash -s --' < stub_scan.sh /opt/app).
set -u
dir="${1:-.}"
pat='(\bstub\b|-stub\b|_stub\b|\bmock(ed|s)?\b|\bfake\b|\bdummy\b|placeholder|not ?implemented|NotImplementedError|TODO|FIXME|XXX|demo[_ -]?(data|mode|fallback)|return (all|every) peaks|hard-?coded (for now|result)|for now\b|temporary (hack|workaround)|lorem ipsum)'
fail(){ echo "STUB SCAN: ERROR - $*" >&2; echo "A scan that read nothing or hit errors proves nothing: fix the path or permissions and run it again." >&2; exit 3; }
[ -d "$dir" ] || fail "$dir is not a readable directory"
[ -r "$dir" ] && [ -x "$dir" ] || fail "$dir cannot be read"
work=$(mktemp -d) || fail "cannot create a scratch directory"
trap 'rm -rf "$work"' EXIT
exts=(--include='*.py' --include='*.ts' --include='*.tsx' --include='*.js' --include='*.go' --include='*.scala'
  --include='*.java' --include='*.rs' --include='*.html' --include='*.vue' --include='*.svelte')
excl=(--exclude-dir=node_modules --exclude-dir=.git --exclude-dir=.venv --exclude-dir=venv --exclude-dir=vendor
  --exclude-dir=tests --exclude-dir=test --exclude-dir=__tests__ --exclude-dir=e2e --exclude-dir=dist --exclude-dir=build)
# Count the files the scan will read (same filters), and surface traversal errors.
find "$dir" \( -name node_modules -o -name .git -o -name .venv -o -name venv -o -name vendor -o -name tests -o -name test \
  -o -name __tests__ -o -name e2e -o -name dist -o -name build \) -prune -o -type f \
  \( -name '*.py' -o -name '*.ts' -o -name '*.tsx' -o -name '*.js' -o -name '*.go' -o -name '*.scala' -o -name '*.java' \
  -o -name '*.rs' -o -name '*.html' -o -name '*.vue' -o -name '*.svelte' \) -print >"$work/files" 2>"$work/find.err"
[ -s "$work/find.err" ] && fail "could not traverse $dir: $(head -3 "$work/find.err" | tr '\n' ' ')"
nfiles=$(grep -v -E '(_test\.go|\.(test|spec)\.[A-Za-z]+|/test_[^/]*\.py)$' "$work/files" | wc -l | tr -d ' ')
[ "$nfiles" -gt 0 ] || fail "no source files were scanned under $dir (wrong directory?)"
grep -rInE --null -i "$pat" "$dir" "${exts[@]}" "${excl[@]}" >"$work/raw" 2>"$work/grep.err"
rc=$?
{ [ "$rc" -le 1 ] && [ ! -s "$work/grep.err" ]; } || fail "grep failed (exit $rc): $(head -3 "$work/grep.err" | tr '\n' ' ')"
# A UI placeholder="..." attribute (markup files only) is fine, but only the attribute is exempt: strip it and re-test the rest of the
# line, so a stub marker elsewhere on the same line is still reported.
# grep --null ends the file name with NUL, so colons in paths are safe: turn that NUL into SEP (\001) and match on it.
SEP=$'\001'
hits=$(tr '\0' '\001' <"$work/raw" | grep -v -E "(_test\.go|\.(test|spec)\.[A-Za-z]+|/test_[^/]*\.py)${SEP}[0-9]+:" \
  | sed -E -e "/\\.(html|vue|svelte|tsx)${SEP}[0-9]+:/{" -e ':a' -e "s/^(([^${SEP}]*)${SEP}[0-9]+:.*)placeholder=\"[^\"]*\"(.*)\$/\\1\\3/" -e 'ta' -e '}' | grep -iE "^[^${SEP}]*${SEP}[0-9]+:.*($pat)" | tr '\001' ':' || true)
if [ -n "$hits" ]; then
  echo "$hits" | head -100
  echo
  echo "STUB SCAN: $(echo "$hits" | wc -l | tr -d ' ') suspicious line(s) in shipped code under $dir."
  echo "Next: replace each stand-in with the real implementation (or the real dependency), then run this scan again."
  echo "A line that is genuinely fine (e.g. a UI placeholder attribute) goes in the final report with the reason."
  exit 2
fi
echo "STUB SCAN: clean ($dir, $nfiles file(s) scanned)"
