#!/bin/sh
# Install scripts/gh-app-shim as `gh` ahead of the real binary (docs/operations/gh-app-shim.md).
#
#   install-gh-app-shim.sh <path to gh-app-shim>
#
# Copies the shim to ~/.local/share/herdr-gh-app/gh-app-shim and points ~/.local/bin/gh at it.
# Idempotent; prints exactly one result line, which ansible/tasks/gh-app-shim.yml reads:
#   changed: ...    the shim or the link was (re)installed
#   unchanged: ...  already current
#   kept: ...       ~/.local/bin/gh is (or links to) a real gh binary: left alone, nothing linked
# An older copy of the shim at ~/.local/bin/gh (the hand install) is replaced by the link. The shim
# fails open (no App key, no installation: the real gh runs with the operator's login), so
# installing it never breaks `gh`; it only needs a real gh somewhere on PATH or in the usual places.
set -eu

src="${1:?usage: install-gh-app-shim.sh <path to gh-app-shim>}"
[ -f "$src" ] || { echo "install-gh-app-shim: no such file: $src" >&2; exit 2; }
mark="herdr-gh-app-shim"
legacy="gh wrapper: run agent \`gh\` calls on the herdr-engineering"
is_shim() { head -c 4096 "$1" 2>/dev/null | grep -qF -e "$mark" -e "$legacy"; }
is_shim "$src" || { echo "install-gh-app-shim: $src is not the gh-app-shim" >&2; exit 2; }

home="${HOME:?HOME is not set}"
dir="$home/.local/share/herdr-gh-app"
dest="$dir/gh-app-shim"
bindir="$home/.local/bin"
link="$bindir/gh"
changed=""

umask 022
mkdir -p "$dir" "$bindir"
if ! cmp -s "$src" "$dest"; then
  tmp="$dest.new.$$"
  cp "$src" "$tmp"
  chmod 0755 "$tmp"
  mv -f "$tmp" "$dest"
  changed="shim updated"
fi

if [ -L "$link" ]; then
  target="$(readlink "$link")"
  if [ "$target" != "$dest" ]; then
    # A link to a real gh (a tarball install linked into ~/.local/bin, say) may be the only way to
    # reach it: keep it. A dangling link or one to another copy of the shim is repointed.
    if [ -e "$link" ] && ! is_shim "$link"; then
      echo "kept: $link links to a real gh ($target), not the shim; move it elsewhere on PATH to enable the shim"
      exit 0
    fi
    ln -sfn "$dest" "$link"
    changed="${changed:+$changed, }link repointed"
  fi
elif [ -e "$link" ]; then
  if is_shim "$link"; then
    ln -sfn "$dest" "$link.new.$$" && mv -f "$link.new.$$" "$link"
    changed="${changed:+$changed, }old shim copy replaced by the link"
  else
    echo "kept: $link is a real gh binary, not the shim; move it elsewhere on PATH to enable the shim"
    exit 0
  fi
else
  ln -s "$dest" "$link"
  changed="${changed:+$changed, }link created"
fi

if [ -n "$changed" ]; then echo "changed: $changed ($link -> $dest)"; else echo "unchanged: $link -> $dest"; fi
