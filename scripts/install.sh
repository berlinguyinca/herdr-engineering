#!/usr/bin/env bash
#
# HerdR Engineering installer (spec 0040/0050).
#
# Assumes `herdr` already exists on this machine and sets up the HerdR
# Engineering integration layer around it. It does NOT install, upgrade, or
# restart Herdr, and it never touches Herdr's own state (~/.config/herdr or
# ~/.local/state/herdr). Your running agent sessions are unaffected.
#
# What it does (idempotent):
#   1. verifies herdr is present (assumption)
#   2. creates a project .venv and installs herdr-engineering (editable + dev)
#   3. installs the pinned handoff/artifact skills and all four harness integrations,
#      plus the canonical `summary` skill (/summary in Pi, Claude Code, OpenCode; $summary in Codex)
#   4. creates the machine-local state + artifact directories
#   5. writes a safe private-by-default machine-local config (if absent)
#   6. enrolls THIS machine (detected host + OS) into the private fleet inventory
#      and brings it onto the Tailscale tailnet (auto only if you provide a
#      key via $TS_AUTH_KEY or ~/.config/herdr-engineering/tailscale-auth.key;
#      otherwise it prints the command and continues)
#   7. puts `herdr-eng` and `herdr-handoff` on PATH (~/.local/bin) when writable
#   7e. arms AUTOMATIC handoffs (default on): installs the Pi extension and the Claude
#       Code Stop/PreCompact hooks, so a session that reaches the context threshold hands
#       itself off to a fresh pane instead of waiting to be asked or losing detail to a
#       summarizer. `--no-handoff-autopilot` (or HERDR_HANDOFF_AUTOPILOT=off at runtime)
#       keeps handoffs on-request-only; `herdr-eng handoff autopilot uninstall` removes it.
#   8. runs `herdr-eng doctor` and prints a summary
#   2b. build-cache toolchain: checksum-pinned sccache 0.19.0 into ~/.local/bin
#      (per-user, no root; non-fatal). --no-build-cache-tools skips it;
#      --build-cache-tools-only runs just this step. Installing sccache does NOT
#      enable the feature (fabric_build_cache.enabled stays off by default).
#   (opt-in) --with-memory / HERDR_INSTALL_MEMORY=1: after step 7, plans and
#      installs the managed herdr-memory harness adapters (pi, claude, codex,
#      opencode) via `herdr-eng memory install`; harnesses that are not
#      installed are skipped and foreign config is reported, never overwritten.
#   (default on) step 7c registers the managed Claude Code workflow hooks
#      (SessionStart reminder, PreToolUse guard) via
#      `herdr-eng workflow install`; opt out with --no-workflow-hooks or
#      HERDR_INSTALL_WORKFLOW_HOOKS=0. Skipped when Claude Code is absent.
#   (default on) step 7c2 registers the managed SubagentStart/SubagentStop hooks
#      (the registry of running background agents per pane) via
#      `herdr-eng handoff auto install --subagents-only`; opt out with
#      --no-subagent-hooks or HERDR_INSTALL_SUBAGENT_HOOKS=0.
#   (default on) step 7d installs/updates berlinguyinca/screenwright, tracking
#      origin/main (not pinned), and links its screenwright-review skill via
#      scripts/install-screenwright.sh; opt out with --no-screenwright or
#      HERDR_INSTALL_SCREENWRIGHT=0. Non-fatal; dirty/non-main checkouts are skipped.
#   (default on) step 7e installs the disk-hygiene jobs (worktree, tmp and Xcode sweeps hourly,
#      low-disk simulator guard every 15 min, docker sweep nightly; systemd user timers on Linux, LaunchAgents on macOS) via
#      scripts/install-disk-hygiene.sh; opt out with --no-disk-hygiene or
#      HERDR_INSTALL_DISK_HYGIENE=0. Non-fatal. See docs/disk-hygiene.md.
#   (default on) step 7g installs the build-cleanup timer (systemd user unit on Linux,
#      launchd agent on macOS) and the managed cargo launcher via
#      `herdr-eng build-hygiene install`; opt out with --no-build-hygiene or
#      HERDR_INSTALL_BUILD_HYGIENE=0 (or build_cleanup.enabled: false in config). Non-fatal.
#   (default on) step 7c3 links the auto-handoff controller plugin and the session
#      side pane plugin into Herdr (`herdr-eng handoff controller link`; copies of
#      deploy/herdr-handoff-controller-plugin and deploy/herdr-session-pane-plugin with the
#      absolute herdr-eng path (the ~/.local/bin link when it points at this install,
#      else this checkout's .venv binary, with a warning), so Herdr's short PATH does not matter). Needs herdr 0.9.1+;
#      skipped otherwise. Linking does not start the controller: Herdr starts it
#      when it next starts, or run `herdr-eng handoff controller run`. Opt out with
#      --no-handoff-plugins or HERDR_INSTALL_HANDOFF_PLUGINS=0; without the controller
#      no session is handed off automatically (`herdr-eng handoff auto check` says so).
#
# Re-running produces no unexpected changes. No secrets are written anywhere.
#
set -euo pipefail

# Opt-in herdr-memory step: `--with-memory` or HERDR_INSTALL_MEMORY=1.
WITH_MEMORY="${HERDR_INSTALL_MEMORY:-0}"
BUILD_CACHE_TOOLS=1
BUILD_CACHE_TOOLS_ONLY=0
WITH_WORKFLOW_HOOKS="${HERDR_INSTALL_WORKFLOW_HOOKS:-1}"
WITH_SUBAGENT_HOOKS="${HERDR_INSTALL_SUBAGENT_HOOKS:-1}"
WITH_SCREENWRIGHT="${HERDR_INSTALL_SCREENWRIGHT:-1}"
# Automatic handoffs are installed by default: the operator's rule is that a handoff is
# never something they have to ask for, so arming the triggers is the expected state of an
# installed machine. Opt out with --no-handoff-autopilot (or the runtime env var).
HANDOFF_AUTOPILOT="${HERDR_INSTALL_HANDOFF_AUTOPILOT:-1}"
WITH_DISK_HYGIENE="${HERDR_INSTALL_DISK_HYGIENE:-1}"
WITH_BUILD_HYGIENE="${HERDR_INSTALL_BUILD_HYGIENE:-1}"
WITH_HANDOFF_PLUGINS="${HERDR_INSTALL_HANDOFF_PLUGINS:-1}"
for arg in "$@"; do
  case "$arg" in
    --no-workflow-hooks) WITH_WORKFLOW_HOOKS=0 ;;
    --no-subagent-hooks) WITH_SUBAGENT_HOOKS=0 ;;
    --no-screenwright) WITH_SCREENWRIGHT=0 ;;
    --no-build-hygiene) WITH_BUILD_HYGIENE=0 ;;
    --no-disk-hygiene) WITH_DISK_HYGIENE=0 ;;
    --no-handoff-plugins) WITH_HANDOFF_PLUGINS=0 ;;
    --with-memory) WITH_MEMORY=1 ;;
    --no-build-cache-tools) BUILD_CACHE_TOOLS=0 ;;
    --build-cache-tools-only) BUILD_CACHE_TOOLS_ONLY=1 ;;
    --no-handoff-autopilot) HANDOFF_AUTOPILOT=0 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *) printf 'unknown option: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

VENV="$REPO_ROOT/.venv"
PY="$VENV/bin/python"
HERDR_BIN="${HERDR_BIN:-herdr}"
# The herdr-handoff pin lives in lock/upstreams.yaml and is resolved by
# scripts/install-handoff.sh; HERDR_HANDOFF_REF overrides it for a controlled rollout.
ARTIFACT_REF="${HERDR_ARTIFACT_REF:-c6156ea}"
ARTIFACT_REPO="${HERDR_ARTIFACT_REPO:-$REPO_ROOT/../herdr-artifacts}"
ARTIFACT_CACHE="${HERDR_ARTIFACT_CACHE:-$HOME/.local/share/herdr-artifacts/$ARTIFACT_REF}"

STATE_DIR="${HERDR_ENGINEERING_STATE:-$HOME/.local/share/herdr-engineering/state}"
ARTIFACT_DIR="${HERDR_ENGINEERING_ARTIFACT_ROOT:-$HOME/.local/share/herdr-engineering/artifacts}"
CONFIG_DIR="$HOME/.config/herdr-engineering"
CONFIG_FILE="$CONFIG_DIR/config.yaml"
INVENTORY="$REPO_ROOT/ansible/inventory/hosts.yml"
INVENTORY_EXAMPLE="$REPO_ROOT/ansible/inventory/hosts.example.yml"

step() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m  ! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m  x %s\033[0m\n' "$*" >&2; exit 1; }

install_build_cache_tools() {
  # Non-fatal by design: a failure warns loudly and the rest of the install continues.
  if "$REPO_ROOT/scripts/install-sccache.sh"; then
    return 0
  fi
  warn "BUILD-CACHE TOOLCHAIN NOT INSTALLED: sccache 0.19.0 is missing or too old."
  warn "  The build cache stays off/unavailable; builds are unaffected."
  warn "  Fix: $REPO_ROOT/scripts/install.sh --build-cache-tools-only"
  return 1
}

if [ "$BUILD_CACHE_TOOLS_ONLY" = "1" ]; then
  step "build-cache toolchain only (sccache 0.19.0, per-user)"
  install_build_cache_tools
  exit $?
fi

# --- 1. assume herdr exists ------------------------------------------------
step "1/7 verifying Herdr is present (assumption; will not install/upgrade it)"
if ! command -v "$HERDR_BIN" >/dev/null 2>&1; then
  die "herdr not found on PATH. This installer assumes Herdr already exists. "
      "Install Herdr first, then re-run (or set HERDR_BIN=/path/to/herdr)."
fi
HERDR_VERSION="$("$HERDR_BIN" --version 2>&1 | head -1)"
printf '  herdr %s\n' "$HERDR_VERSION"

# --- 2. venv + package -----------------------------------------------------
step "2/7 Python environment (project .venv; does not touch system Python)"
if [ ! -x "$PY" ]; then
  command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH"
  python3 -m venv "$VENV"
fi
"$PY" -m pip install --quiet --upgrade pip
"$PY" -m pip install --quiet -e "$REPO_ROOT[dev]"
printf '  installed herdr-engineering into %s\n' "$VENV"

# --- 2b. build-cache toolchain (sccache; per-user, non-fatal) ---------------
if [ "$BUILD_CACHE_TOOLS" = "1" ]; then
  step "2b/8 build-cache toolchain (sccache 0.19.0 -> ~/.local/bin; does not enable the feature)"
  install_build_cache_tools || true
else
  printf '\n  (build-cache tools skipped: --no-build-cache-tools)\n'
fi

# --- 3. required cross-harness handoff ------------------------------------
step "3/8 installing required herdr-handoff integration"
# One script resolves the pin, fetches it, installs the CLI, links the skills and attests the entrypoint on
# PATH. install.sh used to declare the revision a second time beside the lock entry, so bumping the pin in
# lock/upstreams.yaml changed what `herdr-eng fleet status` reported and not what this machine installed.
# Exit 2 is its collision verdict (a PATH entry that is not ours); it has already named the file, and under
# `set -e` it used to abort the whole install here. The rest of the install does not depend on it, so say
# what is unproven and go on; any other failure still stops.
handoff_rc=0
HANDOFF_UNATTESTED=0
HERDR_HANDOFF_PYTHON="$PY" bash "$REPO_ROOT/scripts/install-handoff.sh" || handoff_rc=$?
if [ "$handoff_rc" = 2 ]; then
  warn "herdr-handoff was NOT linked onto PATH: $HOME/.local/bin/herdr-handoff is a file or link this installer does not own"
  warn "(for example an old pip --user install). Remove it (rm $HOME/.local/bin/herdr-handoff) or run"
  warn "scripts/install-handoff.sh --migrate-copies to back it up, then re-run; the pinned CLI is unattested until then."
  HANDOFF_UNATTESTED=1
elif [ "$handoff_rc" != 0 ]; then
  die "scripts/install-handoff.sh failed (exit $handoff_rc)"
fi

if [ ! -f "$ARTIFACT_REPO/install/install.sh" ]; then
  command -v git >/dev/null 2>&1 || die "git is required to install herdr-artifacts"
  mkdir -p "$(dirname "$ARTIFACT_CACHE")"
  if [ ! -d "$ARTIFACT_CACHE/.git" ]; then
    git clone --quiet https://github.com/berlinguyinca/herdr-artifacts.git "$ARTIFACT_CACHE"
  fi
  git -C "$ARTIFACT_CACHE" fetch --quiet --depth 1 origin "$ARTIFACT_REF" || true
  git -C "$ARTIFACT_CACHE" checkout --quiet --detach "$ARTIFACT_REF"
  ARTIFACT_REPO="$ARTIFACT_CACHE"
fi
"$ARTIFACT_REPO/install/install.sh"
printf '  herdr-artifacts %s installed from %s\n' "$ARTIFACT_REF" "$ARTIFACT_REPO"

# Idempotent; never overwrites a customized summary skill or command.
"$PY" -m herdr_engineering.cli summary install || warn "summary skill install reported a problem (see above)"
# Read-only: skills in all four harnesses, OpenCode command, fabric listener, opt-in hook state (non-fatal).
"$PY" -m herdr_engineering.cli summary install --check --skill herdr-join || warn "/herdr::join setup check reported a problem (see above)"

# --- 4. state + artifact directories --------------------------------------
step "4/8 machine-local state + artifact directories"
mkdir -p "$STATE_DIR" "$ARTIFACT_DIR"
printf '  state:    %s\n' "$STATE_DIR"
printf '  artifacts: %s\n' "$ARTIFACT_DIR"

# --- 4. machine-local config (safe defaults) ------------------------------
step "5/8 machine-local config (private-by-default; preserved if present)"
mkdir -p "$CONFIG_DIR"
if [ -f "$CONFIG_FILE" ]; then
  printf '  config already present, leaving untouched: %s\n' "$CONFIG_FILE"
else
  cat > "$CONFIG_FILE" <<'YAML'
# HerdR Engineering machine-local config (written by scripts/install.sh).
# Private-by-default. No secrets here; add per-host overrides below.
version: 1

web:
  private_only: true
  host: 127.0.0.1
  port: 8787

artifacts:
  provider: filesystem
  retention_days: 30

dev_fabric:
  enabled: true
  logical_service_name: dev
  external_port_range: [18000, 28999]
  lease_ttl_seconds: 90
  heartbeat_seconds: 30
  private_only: true
  allowed_protocols: [http, https, tcp]

ci:
  provider: woodpecker
  base_url: https://ci.metabolomics.us
  # token is a secret: it lives in the central fleet config (ci.token, set by
  # `herdr-eng fleet config init`), never in this file

security:
  allow_public_listeners: false
  persist_hidden_reasoning: false
YAML
  printf '  wrote %s\n' "$CONFIG_FILE"
fi

# --- 5. enroll this machine into the private fleet inventory --------------
step "6/8 enrolling this machine into the private fleet inventory"
"$PY" - "$INVENTORY" "$INVENTORY_EXAMPLE" <<'PYCODE'
import socket, sys
from pathlib import Path
import yaml

inv_path, example_path = Path(sys.argv[1]), Path(sys.argv[2])

if inv_path.exists():
    data = yaml.safe_load(inv_path.read_text()) or {}
else:
    data = yaml.safe_load(example_path.read_text()) or {}

fleet = data.setdefault("all", {}) \
             .setdefault("children", {}) \
             .setdefault("herdr_fleet", {}) \
             .setdefault("children", {})

os_name = "linux" if sys.platform.startswith("linux") else "macos"
hosts = fleet.setdefault(os_name, {}).setdefault("hosts", {})

local = socket.gethostname()
added = local not in hosts
hosts[local] = {}

inv_path.parent.mkdir(parents=True, exist_ok=True)
header = ("# Private fleet inventory (managed by scripts/install.sh; NOT committed).\n"
          "# Connection users/addresses go in group_vars or ansible_* vars, never here.\n")
inv_path.write_text(header + yaml.safe_dump(data, sort_keys=False, default_flow_style=False))
print(f"  inventory: {inv_path}")
print(f"  enrolled host '{local}' under group '{os_name}' ({'added' if added else 'already present'})")
print(f"  fleet hosts: " + ", ".join(sorted(h for g in fleet.values()
                                            for h in (g.get('hosts', {}) or {}))))
PYCODE

# --- 5b. Tailscale tailnet reachability (private) -------------------------
# Auto-enrolls only if you've provided an auth key (a secret we never commit):
#   - env var TS_AUTH_KEY, or
#   - the file ~/.config/herdr-engineering/tailscale-auth.key  (gitignored)
# Otherwise it prints the exact command and continues (never blocks, never
# writes a secret to the repo). Requires sudo when not running as root.
step "6b/8 Tailscale (private tailnet reachability)"
TS_KEY_FILE="$HOME/.config/herdr-engineering/tailscale-auth.key"
if command -v tailscale >/dev/null 2>&1; then
  if tailscale status >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null || true)"
    TS_HOST="$(tailscale hostname 2>/dev/null || hostname)"
    printf '  already on tailnet: %s (%s) — nothing to do\n' "${TS_IP:-?}" "${TS_HOST:-?}"
  else
    TS_KEY="${TS_AUTH_KEY:-}"
    if [ -z "$TS_KEY" ] && [ -f "$TS_KEY_FILE" ]; then
      TS_KEY="$(tr -d '[:space:]' < "$TS_KEY_FILE")"
    fi
    if [ -n "$TS_KEY" ]; then
      if [ "$(id -u)" = "0" ]; then
        SUDO=""
      elif command -v sudo >/dev/null 2>&1; then
        SUDO="sudo"
      else
        SUDO=""
      fi
      if [ -n "$SUDO" ] || [ "$(id -u)" = "0" ]; then
        # The key goes to tailscale as a 0600 file (file:), never in argv: argv is world-readable in /proc and sudo logs it.
        # It lives under the config dir, not /tmp: a sandboxed tailscale CLI (macOS App Store build, snap) cannot read /tmp.
        TS_KEY_DIR="$HOME/.config/herdr-engineering"; mkdir -p -m 700 "$TS_KEY_DIR"
        TS_KEY_TMP="$(umask 077; mktemp "$TS_KEY_DIR/tailscale-up.XXXXXX")"; trap 'rm -f "$TS_KEY_TMP"' EXIT; printf '%s' "$TS_KEY" > "$TS_KEY_TMP"
        if TS_ERR="$($SUDO tailscale up --auth-key="file:$TS_KEY_TMP" 2>&1 >/dev/null)"; then
          printf '  enrolled on tailnet (tailscale up)\n'
        else
          warn "tailscale up failed (${TS_ERR:-no output}) — run manually: sudo tailscale up --authkey=***"
        fi
        rm -f "$TS_KEY_TMP"
      else
        warn "no sudo available to run 'tailscale up'. Run manually: sudo tailscale up --authkey=***"
      fi
    else
      warn "tailscale is installed but not up."
      warn "  1) get a key: https://login.tailscale.com/admin/settings/security"
      warn "  2) export TS_AUTH_KEY=tskey-... and re-run, OR"
      warn "     save it to $TS_KEY_FILE, OR"
      warn "     run now: sudo tailscale up --authkey=***"
    fi
  fi
else
  warn "tailscale not installed. Install it, then 'sudo tailscale up --authkey=***'"
  warn "  Debian/Ubuntu: sudo apt-get install -y tailscale && sudo systemctl enable --now tailscaled"
  warn "  macOS:         brew install --cask tailscale"
fi

# --- 7. put herdr tools on PATH -------------------------------------------
step "7/8 making herdr-eng and herdr-handoff available on PATH"
LINK_DIR="$HOME/.local/bin"
if [ -d "$LINK_DIR" ] || mkdir -p "$LINK_DIR" 2>/dev/null; then
  if command -v python3 >/dev/null 2>&1 && case "$PATH" in *"$LINK_DIR"*) true;; *) false;; esac; then
    # The same rule as for herdr-handoff, applied to this repo's own CLI: a PATH entry that is not a link to
    # this venv belongs to someone else's install and is reported, not repointed.
    eng_link="$LINK_DIR/herdr-eng"
    if { [ -L "$eng_link" ] && [ "$(readlink "$eng_link")" != "$VENV/bin/herdr-eng" ]; } || \
       { [ -e "$eng_link" ] && [ ! -L "$eng_link" ]; }; then
      warn "$eng_link exists and is not a link to $VENV/bin/herdr-eng; leaving it. Remove it to link this"
      warn "checkout's CLI ($VENV/bin/herdr-eng)."
    else
      ln -sfn "$VENV/bin/herdr-eng" "$eng_link"
      printf '  linked %s -> %s\n' "$eng_link" "$VENV/bin/herdr-eng"
    fi
    # Only nothing, or a link this installer made, may be replaced.  A regular file, or a symlink into
    # another tree (conda, a uv tool shim, a vendor checkout), is someone's own setup and replacing it
    # silently is how a deliberate PATH entry disappears.  Step 3 attests which CLI actually runs, so a
    # PATH entry it did not produce has to be reported rather than overwritten here.
    handoff_link="$LINK_DIR/herdr-handoff"
    if [ -L "$handoff_link" ] && [ "$(readlink "$handoff_link")" != "$VENV/bin/herdr-handoff" ]; then
      warn "$handoff_link links to $(readlink "$handoff_link"), not $VENV/bin/herdr-handoff; leaving it. Remove it to link the pinned CLI, or run scripts/install-handoff.sh --migrate-copies."
    elif [ -e "$handoff_link" ] && [ ! -L "$handoff_link" ]; then
      warn "$handoff_link is a file this installer does not own; leaving it. Remove it to link the pinned CLI ($VENV/bin/herdr-handoff)."
    else
      ln -sfn "$VENV/bin/herdr-handoff" "$handoff_link"
      printf '  linked %s -> %s\n' "$handoff_link" "$VENV/bin/herdr-handoff"
    fi
  else
    warn "$LINK_DIR is not on PATH; activate the venv instead: source $VENV/bin/activate"
  fi
else
  warn "could not create $LINK_DIR; use: source $VENV/bin/activate"
fi

# --- 7b. opt-in herdr-memory harness adapters -------------------------------
if [ "$WITH_MEMORY" = "1" ]; then
  step "7b/8 herdr-memory harness adapters (opt-in; pinned adapter revision)"
  "$PY" -m herdr_engineering.cli memory plan || warn "memory plan reported conflicts (see above)"
  "$PY" -m herdr_engineering.cli memory install --all || warn "memory install reported conflicts (see above); foreign config was left untouched"
else
  printf '\n  (herdr-memory adapters not installed; opt in with --with-memory)\n'
fi

# --- 7c. managed Claude Code workflow hooks (default on) --------------------
if [ "$WITH_WORKFLOW_HOOKS" = "1" ]; then
  step "7c/8 Claude Code workflow hooks (managed; foreign hooks untouched)"
  "$PY" -m herdr_engineering.cli workflow install || warn "workflow hooks not installed (see above); settings.json was left untouched"
else
  printf '\n  (workflow hooks not installed; HERDR_INSTALL_WORKFLOW_HOOKS=0 or --no-workflow-hooks)\n'
fi

# --- 7c2. managed Claude Code subagent registry hooks (default on) ----------
# Skips (writes nothing) when Claude Code is absent: `claude` not on PATH and no ~/.claude, the same gate as 7c.
if [ "$WITH_SUBAGENT_HOOKS" = "1" ]; then
  step "7c2/8 Claude Code subagent registry hooks (managed; foreign hooks untouched)"
  "$PY" -m herdr_engineering.cli handoff auto install --subagents-only || warn "subagent hooks not installed (see above); settings.json was left untouched"
else
  printf '\n  (subagent hooks not installed; HERDR_INSTALL_SUBAGENT_HOOKS=0 or --no-subagent-hooks)\n'
fi

# --- 7c3. auto-handoff controller + session side pane plugins (default on) ---
# Linking registers the plugins; Herdr starts the controller's [[startup]] command only when the Herdr server next starts
# (measured on 0.9.1), so a running Herdr needs a restart or `herdr-eng handoff controller run`. The final check says which.
if [ "$WITH_HANDOFF_PLUGINS" = "1" ]; then
  step "7c3/8 auto-handoff controller and session side pane plugins (linked into Herdr)"
  # --herdr-eng is this install's own binary (the checkout's .venv: install.sh installs editable, it is not a release copy); the
  # manifests name $LINK_DIR/herdr-eng instead when that link points at it, else the venv binary with a warning.
  "$PY" -m herdr_engineering.cli handoff controller link --deploy-dir "$REPO_ROOT/deploy" --herdr-eng "$VENV/bin/herdr-eng" \
    --stable-link "$LINK_DIR/herdr-eng" --editable --herdr-bin "$HERDR_BIN" || \
    warn "handoff plugins not linked (see above); no session is handed off automatically until: herdr-eng handoff controller link"
  printf '  The controller starts at the next Herdr start; to start it now run: herdr-eng handoff controller run\n'
else
  printf '\n  (handoff plugins not linked; HERDR_INSTALL_HANDOFF_PLUGINS=0 or --no-handoff-plugins: no automatic handoff until: herdr-eng handoff controller link)\n'
fi

# --- 7d. screenwright (default on; tracks origin/main, never pinned) --------
if [ "$WITH_SCREENWRIGHT" = "1" ]; then
  step "7d/8 screenwright (latest origin/main; skill linked into the harnesses)"
  bash "$REPO_ROOT/scripts/install-screenwright.sh" || warn "screenwright not installed/updated (see above); the rest of the install is unaffected"
else
  printf '\n  (screenwright not installed; HERDR_INSTALL_SCREENWRIGHT=0 or --no-screenwright)\n'
fi

# --- 7e. automatic handoff triggers (default on) ----------------------------
if [ "$HANDOFF_AUTOPILOT" = "1" ]; then
  step "7e/8 arming automatic handoffs (Pi extension + Claude Code hooks)"
  # Idempotent and content-checked: a second run reports every item unchanged. It only ever
  # rewrites the hook group it wrote itself, so the workflow hooks in 7c - and any foreign
  # ~/.claude/settings.json entries - stay exactly where the previous steps put them.
  "$PY" -m herdr_engineering.cli handoff autopilot install \
    || warn "automatic handoff triggers are not fully installed (see above); handoffs will still work when asked for"
else
  printf '\n  (automatic handoffs not armed; handoffs will have to be asked for. Re-run without --no-handoff-autopilot)\n'
fi

# --- 7f. disk hygiene jobs (default on) --------------------------------------
if [ "$WITH_DISK_HYGIENE" = "1" ]; then
  step "7f/8 disk hygiene (worktree, docker, tmp, xcode, low-disk timers)"
  HERDR_ENG="$VENV/bin/herdr-eng" bash "$REPO_ROOT/scripts/install-disk-hygiene.sh" install || warn "disk-hygiene timers not installed (see above); the rest of the install is unaffected"
else
  printf '\n  (disk-hygiene timers not installed; HERDR_INSTALL_DISK_HYGIENE=0 or --no-disk-hygiene)\n'
fi

# --- 7f2. handoff pane-reap timer: unit files always, started only where config.yaml opts in -------
step "7f2/8 handoff pane reap (herdr-handoff reap --apply timer; off unless handoff_reap.enabled: true)"
HERDR_ENG="$VENV/bin/herdr-eng" bash "$REPO_ROOT/scripts/install-handoff-reap.sh" install || warn "handoff-reap timer not installed (see above); the rest of the install is unaffected"

# --- 7g. build hygiene (default on): build-cleanup timer + managed cargo launcher -------
if [ "$WITH_BUILD_HYGIENE" = "1" ]; then
  step "7g/8 build hygiene (build-cleanup timer, managed cargo launcher; non-fatal)"
  "$PY" -m herdr_engineering.cli build-hygiene install || warn "build hygiene not installed (see above); opt out with build_cleanup.enabled: false"
else
  printf '\n  (build hygiene not installed; HERDR_INSTALL_BUILD_HYGIENE=0 or --no-build-hygiene)\n'
fi

# --- 8. doctor ------------------------------------------------------------
step "8/8 running herdr-eng doctor"
"$PY" -m herdr_engineering.cli doctor || warn "doctor reported warnings (see above)"

step "auto-handoff policy (controller and side pane)"
HERDR_BIN="$HERDR_BIN" "$PY" -m herdr_engineering.cli handoff auto check || \
  warn "NO AUTOMATIC HANDOFF POLICY is active yet (see the lines above): link the controller with 'herdr-eng handoff controller link', then restart Herdr or run 'herdr-eng handoff controller run'"

step "Done."
cat <<EOF

  HerdR Engineering is set up on this machine.

  Try:
    herdr-eng doctor            # health/capability/security checks
    herdr-eng name --prompt "add a health endpoint"
    herdr-eng machines --json   # read-only view of saved Herdr machines
    herdr-eng web --port 8787   # private web/mobile control surface

  This machine is now in the private inventory at: $INVENTORY
  Herdr was NOT modified; your running agent sessions are unaffected.
EOF

# Honest ending: an old CLI may still be what runs on PATH, so "set up" with exit 0 would be a false report.
if [ "$HANDOFF_UNATTESTED" = 1 ]; then
  warn "installed with warnings: the herdr-handoff CLI was not attested (see step 3); exiting 3"
  exit 3
fi
