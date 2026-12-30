#!/usr/bin/env bash
# Build the control-plane web image from a git ref and roll it, with rollback.
#
#   deploy/control-plane/deploy.sh [--ref origin/main] [--dry-run] [--no-fetch] [--with-dashboard-proxy]
#                                  [--fleet-config PATH] [--collab-lock-wait SECONDS]
#                                  [--deploy-lock-wait SECONDS]
#                                  [--checkpoint-lock-wait SECONDS] [--pause-worker]
#                                  [--checkpoint-timeout SECONDS] [--checkpoint-memory LIMIT] [--allow-full-replay] [--checkpoint-only]
#                                  [--with-memory [--memory-checkout PATH]]
#                                  [--memory-client-config PATH]
#                                  [--memory-private-egress --memory-private-egress-gateway IPV4/32]
#                                  [--no-memory-private-egress]
#                                  [--memory-private-egress-cidr CIDR]
#                                  [--memory-private-egress-recover SAVED_ATTEMPT]
#                                  [--allow-divergent] [--allow-script-mismatch]
#   The script that runs is not the target's: it deploys --ref's compose files and helpers. Right after it
#   resolves --ref (under the lock, before any deploy step), the whole deploy/control-plane/ directory it runs
#   from (deploy.sh and the helpers it sources) is compared with that directory at the target commit, working
#   tree included: uncommitted edits and untracked files count. Identical: silent.
#   Different, and this IS the pinned tool (realpath of ${HERDR_DEPLOY_TOOL:-~/.local/bin/herdr-deploy}): one
#   WARNING naming up to 5 differing paths and the count, then it deploys (the tool was tested before it was
#   installed). Different from any other checkout or worktree: refused, exit 1, naming the pinned tool path
#   (git pull it, or use the tool); --allow-script-mismatch continues with a WARNING. --dry-run only warns.
#
# What it does, in order:
#   1. checks the central fleet config (default
#      ~/.config/herdr-engineering/fleet/fleet-config.yaml, created by
#      `herdr-eng fleet config init`) exists, validates, and sits ALONE in its
#      directory (symlinks are resolved): that directory is what gets mounted
#   2. resolves REF (default origin/main) to a commit and builds
#      herdr-engineering:<sha12> from a clean detached worktree of exactly that commit
#   3. renders the variables docker compose itself needs (images' passwords, ports,
#      bind address) from the central file into a transient 0600 env file inside a
#      0700 directory (`herdr-eng fleet config render-compose`), removed on exit
#   4. recreates control-plane-web, control-plane-worker, llm-proxy, fabric-gateway and herdr-web
#      on that one image tag (postgres, rustfs, coredns untouched) using the
#      compose files from that same commit. Recreating fabric-gateway drops its in-memory
#      port leases for the restart window; the fabric agents re-register them on their next
#      keepalive (herdr_engineering/fabric_agent.py, _keepalive: a heartbeat for an unknown
#      lease, or a failed one, re-registers the same target and lease id), so dev:<port> URLs
#      return without operator action, but expect a short gap in every forwarded service.
#      The central file's DIRECTORY is
#      mounted read-only at /etc/herdr/fleet/ (a single-file mount would keep the old
#      inode after a rename-replace, so edits would never reach the server).
#      With the collaboration marker it also renders control_plane.collab (and only
#      that) to a stable 0600 slice, writes the edge nginx.conf in place at a stable
#      path (reloading the edge when it changed), refreshes the Cognito key/membership
#      files, the edge certificate and their timers (collab-sync.sh), and recreates
#      collab-public + collab-edge
#      Share links: control_plane.share is always validated (render-share; `enabled: true` without a
#      signing_secret is refused before anything runs, the secret never printed). Only when it is enabled
#      (which needs the collaboration marker) is its slice installed at a stable 0600 path, the edge
#      nginx.conf rendered with the share host's own server block (control_plane.share.public_url; the edge
#      certificate must name that host, or the deploy is refused), and share-public force-recreated once,
#      before the edge;
#      disabled, a running share-public is stopped and the edge conf is the repo file unchanged. A rollback
#      recreates share-public from the previous commit when the restored edge conf routes /s/, else stops it
#      Artifact host (member-owned artifacts): control_plane.artifact_host is always validated
#      (render-artifact-host; an enabled but incomplete block is refused before anything runs, no value
#      printed). Only when it is enabled (which needs the collaboration marker, and share-public off) is its
#      configuration installed 0644 in a 0700 directory (Compose ignores secret modes; see compose.yaml),
#      its image built from the same commit, the edge conf rendered with its server block and /mcp/artifacts,
#      and the host project (deploy/artifact-host/compose.yaml: db, public, internal) migrated and brought up
#      healthy BEFORE the control plane's compose up, which attaches control-plane-web and the edge to the
#      host's two networks (compose.artifact-host.yaml). `--dry-run` renders and validates all of it.
#   5. waits for /api/v1/health to report the new commit AND for every recreated
#      container (web, worker, llm-proxy, collab-public/edge) to be running, not
#      restarting and not unhealthy. Nothing on the host changes before the image is
#      built; slices, nginx.conf and the collab-sync units are installed after it and
#      restored from a backup on any failure. If an install step, compose up or the
#      checks fail, rolls back: the commit recorded in the
#      running image's receipt is checked out in a temporary worktree and ITS compose
#      files are run with pinned image IDs and a protected previous config snapshot.
#      Recovery metadata and 0600 snapshots persist under STATE_DIR before service changes.
#      Successful deployments mount the selected canonical source, never a temporary copy. Prints
#      "rolled back ... and healthy" (exit 1) only when the old commit answers health
#      again, otherwise FAILED TO ROLL BACK with the manual command (exit 3). A first
#      deploy, or one whose running commit predates the directory-mounted fleet
#      config, has no automatic rollback and says so.
#      A service container that is MISSING when the deploy starts (an interrupted
#      recreate removed it) is recorded as absent, not an error: the deploy recreates it,
#      and a rollback recreates it from the previous web's pinned image.
#
# The checkpoint prewarm needs the per-schema projection materializer lock, which the
# running worker's periodic refresh holds for most of each cycle. By default the prewarm
# waits for it (--checkpoint-lock-wait, default 420s: longer than one 300s refresh cycle
# plus a pass), failing with the lock's reason only after that. --pause-worker (opt-in)
# instead stops herdr-cp-worker for the prewarm and starts it again straight after, on
# success, failure or interrupt; the worker's jobs (artifacts, collab bridge) idle for
# that time. See docs/operations/projection-checkpoints.md.
#
# The prewarm container is bounded: `docker run --init` (reaped, so it can be stopped), a
# memory ceiling (--checkpoint-memory, default 8g, swap off) and a wall-clock limit
# (--checkpoint-timeout, default 21600s) enforced by polling, which bash honours where it
# defers a signal while waiting on a foreground child. Either limit fails into the same
# prewarm_failed outcome, with no host file or service changed. 2026-11-30: an unbounded
# prewarm grew to 139 GiB in 2.5 h and could only be killed by hand.
#
# One deploy at a time: every real deploy holds STATE_DIR/deploy.lock from before it
# changes anything until it exits (rollback included), waiting --deploy-lock-wait
# seconds (default 600) for another deploy to finish, else failing untouched.
# collab-public is recreated exactly ONCE per deploy (forced only when its slice
# changed); the 2026-10-29 "removal of container ... is already in progress" came most
# probably from recreating it twice back to back (or from two concurrent deploys).
# Defence in depth: with collaboration enabled the deploy also holds collab-sync's own
# lock (<collab-sync dir>.lock, the one `collab-sync.sh once` takes; that run only
# reloads the edge's nginx, it never removes a container), waiting --collab-lock-wait
# seconds (default 300). The kernel drops both locks on any exit, even SIGKILL, so
# nothing is left paused. A compose up that still hits that removal error waits for
# the removal to finish and is retried (bounded); any other failure is not retried.
#
# GitHub App key (optional, fleet config `github.app`): ~/.config/herdr-engineering/github-app/
# is mounted read-only at /etc/herdr/github-app/ into control-plane-web (the only service
# that reads GitHub). It must be a real 0700 directory owned by the deploying user holding
# nothing or exactly one regular file `github-app.pem` (no symlink, owned by the deploying
# user, mode exactly 0600 or 0400), else the deploy refuses before building. A missing directory is created empty
# (0700) on a real deploy. The container runs as root (rootless docker: as the deploying
# user), so an owner-only file is readable there, exactly like the fleet file: never
# loosen its mode. Set `github.app.private_key_file: /etc/herdr/github-app/github-app.pem`.
#
# Deployment definitions (fleet config `control_plane.deployment_definitions: /etc/herdr/pipelines`):
# ~/.local/share/herdr-engineering/pipelines/ is mounted read-only at /etc/herdr/pipelines/ into
# control-plane-web (the only reader). It must be a real directory owned by the deploying user, not
# writable by group/other, holding only regular *.yaml files (no symlinks, at most 256, each at most
# 64 KiB), else the deploy refuses before building. A missing one is created empty (0755) on a real
# deploy. Its content is kept equal to InferWeave's deploy/pipelines on origin/main by the
# herdr-pipelines-sync timer (pipelines-sync.sh), installed by every real deploy.
#
# OPTIONAL Hindsight shared memory (--with-memory, off unless given; docs/operations/memory-hindsight.md):
# after the control plane above is deployed, verified and receipted, a SEPARATE health-gated step builds the pinned
# herdr-memory image (lock/upstreams.yaml `herdr-memory-deploy`: revision, default checkout; --memory-checkout or
# HERDR_MEMORY_CHECKOUT override the path) and recreates ONLY hindsight-db and hindsight-api (compose profile
# `memory`). Refused before anything changes unless: this is an amd64 host (the pinned image digests are linux/amd64),
# control_plane.memory.enabled is true and complete in the central file, the checkout holds the pinned revision, and
# (real deploy) the model directory has onnx/model.onnx. The memory step can never take the control plane down: it
# touches no control-plane container; a failure there exits 4 with the control plane running as deployed.
#   Rollback of the memory step: the previous api image is re-tagged and the api recreated from the PREVIOUS config
#   snapshot, then verified; if it cannot be restored it says so (exit 4, "FAILED TO ROLL BACK memory"). The database
#   service and its volume are never rolled back or deleted. FIRST memory deploy: there is nothing to roll back to,
#   so a failed first deploy STOPS the new memory containers (data volume kept) and says so. --dry-run validates all
#   of it (config, pin, checkout, arch, `docker compose --profile memory config`) and changes nothing.
#
#   HERDR_CP_HEALTH_URL / _TRIES (900) / _INTERVAL (2s) tune the health check.
#
# The central file is the only configuration source: no env file is authored or
# kept. Nothing from it is printed by this script or written to a receipt.
set -euo pipefail

# GNU and BSD stat use different format flags and permission specifiers.
deploy_stat() {
  local field=$1
  case "$field" in a|u|g|s) ;; *) return 2 ;; esac
  if [ "$OSTYPE" = darwin ] || [[ "$OSTYPE" == darwin* ]] || [[ "$OSTYPE" == freebsd* ]]; then
    if [ "$field" = a ]; then field=Lp; fi
    if [ "$field" = s ]; then field=z; fi
    stat -f "%$field" "$2"
  else
    stat -c "%$field" -- "$2"
  fi
}

REF="origin/main"; DRY=0; FETCH=1; ALLOW_DIVERGENT=0; COLLAB_LOCK_WAIT=300; DEPLOY_LOCK_WAIT=600
CHECKPOINT_LOCK_WAIT=420; PAUSE_WORKER=0; WORKER_PAUSED=0
CHECKPOINT_TIMEOUT=21600; CHECKPOINT_MEMORY=""; PREWARM_NAME=; PREWARM_PID=
ALLOW_FULL_REPLAY=0; CHECKPOINT_ONLY=0; DASHBOARD=0
MEMORY_PRIVATE_EGRESS=auto; MEMORY_PRIVATE_EGRESS_RECOVER=""
MEMORY_PRIVATE_EGRESS_CIDR="172.31.252.32/29"; MEMORY_PRIVATE_EGRESS_CIDR_SET=0
MEMORY_PRIVATE_EGRESS_GATEWAY="${HERDR_CP_MEMORY_PRIVATE_EGRESS_GATEWAY:-}"
MEMORY=0; MEMORY_CHECKOUT="${HERDR_MEMORY_CHECKOUT:-}"
MEMORY_CLIENT_CONFIG="${HERDR_CP_MEMORY_CLIENT_CONFIG:-}"
CENTRAL="$HOME/.config/herdr-engineering/fleet/fleet-config.yaml"
ALLOW_SCRIPT_MISMATCH=0
while [ $# -gt 0 ]; do
  case "$1" in
    --ref) REF="${2:?--ref needs a value}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --with-dashboard-proxy) DASHBOARD=1; shift ;;
    --no-fetch) FETCH=0; shift ;;
    --allow-divergent) ALLOW_DIVERGENT=1; shift ;;
    --allow-script-mismatch) ALLOW_SCRIPT_MISMATCH=1; shift ;;
    --fleet-config) CENTRAL="${2:?--fleet-config needs a value}"; shift 2 ;;
    --collab-lock-wait) COLLAB_LOCK_WAIT="${2:?--collab-lock-wait needs a value}"; shift 2 ;;
    --deploy-lock-wait) DEPLOY_LOCK_WAIT="${2:?--deploy-lock-wait needs a value}"; shift 2 ;;
    --checkpoint-lock-wait) CHECKPOINT_LOCK_WAIT="${2:?--checkpoint-lock-wait needs a value}"; shift 2 ;;
    --checkpoint-timeout) CHECKPOINT_TIMEOUT="${2:?--checkpoint-timeout needs a value}"; shift 2 ;;
    --checkpoint-memory) CHECKPOINT_MEMORY="${2:?--checkpoint-memory needs a value}"; shift 2 ;;
    --allow-full-replay) ALLOW_FULL_REPLAY=1; shift ;;
    --checkpoint-only) CHECKPOINT_ONLY=1; shift ;;
    --pause-worker) PAUSE_WORKER=1; shift ;;
    --memory-private-egress-recover) MEMORY_PRIVATE_EGRESS_RECOVER="${2:?needs the saved deploy attempt}"; shift 2 ;;
    --memory-private-egress) MEMORY_PRIVATE_EGRESS=1; shift ;;
    --no-memory-private-egress) MEMORY_PRIVATE_EGRESS=0; shift ;;
    --memory-private-egress-cidr) MEMORY_PRIVATE_EGRESS_CIDR="${2:?needs a CIDR}"; MEMORY_PRIVATE_EGRESS_CIDR_SET=1; shift 2 ;;
    --memory-private-egress-gateway) MEMORY_PRIVATE_EGRESS_GATEWAY="${2:?needs an explicit IPv4/32}"; shift 2 ;;
    --with-memory) MEMORY=1; shift ;;
    --memory-checkout) MEMORY_CHECKOUT="${2:?--memory-checkout needs a value}"; shift 2 ;;
    --memory-client-config) MEMORY_CLIENT_CONFIG="${2:?--memory-client-config needs a path}"; shift 2 ;;
    -h|--help) sed -n '2,/^[^#]/{/^#/p}' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
# A full replay needs more headroom than normal checkpoint prewarm. Give the dedicated rebuild
# job a separate budget while preserving an explicit operator override and the normal deploy cap.
if [ -z "$CHECKPOINT_MEMORY" ]; then
  CHECKPOINT_MEMORY=8g
  if [ "$CHECKPOINT_ONLY" = 1 ] && [ "$ALLOW_FULL_REPLAY" = 1 ]; then
    CHECKPOINT_MEMORY=48g
  fi
fi
[[ "$COLLAB_LOCK_WAIT" =~ ^[0-9]+$ ]] || { echo "--collab-lock-wait needs a whole number of seconds" >&2; exit 2; }
[[ "$CHECKPOINT_LOCK_WAIT" =~ ^[0-9]+$ ]] || { echo "--checkpoint-lock-wait needs a whole number of seconds" >&2; exit 2; }
[[ "$CHECKPOINT_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || { echo "--checkpoint-timeout needs a whole number of seconds" >&2; exit 2; }
[[ "$CHECKPOINT_MEMORY" =~ ^[1-9][0-9]*[bkmg]?$ ]] || { echo "--checkpoint-memory needs a docker memory limit such as 4g" >&2; exit 2; }
[[ "$DEPLOY_LOCK_WAIT" =~ ^[0-9]+$ ]] || { echo "--deploy-lock-wait needs a whole number of seconds" >&2; exit 2; }
if [ -n "$MEMORY_CLIENT_CONFIG" ]; then
  MEMORY_CLIENT_CONFIG="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().absolute())' "$MEMORY_CLIENT_CONFIG")"
fi

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
REF_REPO="$REPO"
# The interpreter for every python helper below: the repository's own virtualenv when it has one (the fleet config needs
# PyYAML and pydantic, which a bare system python3 may lack), else python3. HERDR_DEPLOY_PYTHON overrides.
PY="${HERDR_DEPLOY_PYTHON:-}"
[ -n "$PY" ] || { [ -x "$REPO/.venv/bin/python" ] && PY="$REPO/.venv/bin/python"; } || PY=python3
# The artifact host's names, networks and addresses are FIXED: the edge's :8082 deny, the internal role's bind address and
# the project the rollback and the disable path stop are all derived from them. They exist as environment variables only
# so the real-Docker tests can run a second copy beside a live one; a deploy refuses them rather than let a stray export
# make the deny list describe a different network than the one Docker creates.
for v in HERDR_ARTIFACT_HOST_PROJECT HERDR_ARTIFACT_NET_PREFIX HERDR_ARTIFACT_EDGE_SUBNET HERDR_ARTIFACT_INTERNAL_SUBNET \
    HERDR_ARTIFACT_INTERNAL_IP HERDR_ARTIFACT_HOST_DIR HERDR_ARTIFACT_HOST_TAG; do
  if [ -n "${!v:-}" ]; then
    echo "$v is set in the environment: the artifact host's project, networks and addresses are fixed by the repository" \
         "and are not deploy settings (unset $v)" >&2
    exit 2
  fi
done
case "$REF" in
  HEAD|HEAD[~^:@]*|@|@[~^:]*|'@{'*)
    # A canonical tool worktree has its own HEAD. Never substitute that for the
    # caller's revision, and never trust an unrelated clone merely sharing SHAs.
    CALLER_COMMON="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
    TOOL_COMMON="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)"
    if [ -z "$CALLER_COMMON" ] || ! [ "$CALLER_COMMON" -ef "$TOOL_COMMON" ]; then
      echo "cannot resolve caller-local HEAD without a shared Git repository; use --ref <published ref> or --ref <full commit SHA>" >&2
      exit 2
    fi
    REF_REPO="$(pwd -P)"
    ;;
esac
PROJECT="${HERDR_CP_PROJECT:-herdr-control-plane}"
HEALTH_URL="${HERDR_CP_HEALTH_URL:-}"
STATE_DIR="$HOME/.local/state/herdr-engineering/deploys"
STATE_HELPER="$HERE/deploy-state.py"
# shellcheck source=deploy-lock.sh
source "$HERE/deploy-lock.sh"

# Permission-only hard-interruption recovery. Reuse the SAME lock and saved
# attempt; never guess or recreate an image/config/profile from partial state.
if [ -n "$MEMORY_PRIVATE_EGRESS_RECOVER" ]; then
  [ "$DRY" = 0 ] || { echo "permission recovery is explicit and cannot run in --dry-run; no changes made" >&2; exit 2; }
  deploy_lock_acquire || exit $?
  trap 'deploy_lock_cleanup' EXIT
  trap '' INT TERM HUP
  deploy_compat_lock_acquire || exit $?
  source "$HERE/web-egress-deploy.sh"
  RECOVER_ATTEMPT="$("$PY" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve(strict=True))' "$MEMORY_PRIVATE_EGRESS_RECOVER")" || exit 3
  web_egress_cmd recover --current "$STATE_DIR/web-egress/current.json" \
    --attempt "$RECOVER_ATTEMPT/web-egress" --lock-fd "$DEPLOY_LOCK_FD" \
    --lock-path "$STATE_DIR/rollout.lock" || exit 3
  echo "private egress permission recovery phase finished; network/image/config/profile restoration is NOT completed; preserve and review the saved attempt" >&2
  exit 3
fi
MOUNT_TARGET="/etc/herdr/fleet/fleet-config.yaml"
# Collaboration network (HCN) is opt-in per host: it is layered on only when this
# marker file exists, so an ordinary deploy never switches it on elsewhere.
COLLAB_MARKER="$HOME/.config/herdr-engineering/collab-enabled"

# The mounted central file is a bind source, so it must be an absolute path.
case "$CENTRAL" in /*) ;; *) CENTRAL="$PWD/$CENTRAL" ;; esac
INIT_HINT="create it with: herdr-eng fleet config init --path $CENTRAL"
[ -r "$CENTRAL" ] || { echo "central fleet config not readable: $CENTRAL ($INIT_HINT)" >&2; exit 1; }
# The containers get the file's DIRECTORY read-only, so everything in it is exposed:
# it must hold only fleet-config.yaml (writers' transient .fleet-config.yaml.*.tmp aside).
CENTRAL_REAL="$(readlink -f "$CENTRAL")"
FLEET_DIR="$(dirname "$CENTRAL_REAL")"
CENTRAL_HASH="$(sha256sum "$CENTRAL_REAL" | cut -d' ' -f1)"
if [ "$(basename "$CENTRAL_REAL")" != "fleet-config.yaml" ]; then
  echo "central fleet config must be named fleet-config.yaml (it is mounted as $MOUNT_TARGET): $CENTRAL_REAL" >&2
  exit 1
fi
OTHERS="$(find "$FLEET_DIR" -mindepth 1 -maxdepth 1 ! -name fleet-config.yaml ! -name '.fleet-config.yaml.*.tmp' -exec printf '%s ' {} +)"
if [ -n "$OTHERS" ]; then
  echo "$FLEET_DIR must hold only fleet-config.yaml (the directory is mounted into the containers); also found: $OTHERS" >&2
  echo "move the file into its own directory (default ~/.config/herdr-engineering/fleet/) and leave a symlink at the old path" >&2
  exit 1
fi

# The GitHub App key gets its OWN read-only mount (the fleet dir holds only the config).
GITHUB_APP_DIR="$HOME/.config/herdr-engineering/github-app"
check_github_app_dir() {   # nothing printed but names; never the key
  local d="$GITHUB_APP_DIR" mode others f
  [ -e "$d" ] || [ -L "$d" ] || return 0
  if [ -L "$d" ] || [ ! -d "$d" ]; then
    echo "$d must be a real directory (not a symlink or a file)" >&2; return 1
  fi
  if [ "$(deploy_stat u "$d")" != "$(id -u)" ]; then
    echo "$d must be owned by the deploying user (uid $(id -u))" >&2; return 1
  fi
  mode="$(deploy_stat a "$d")"
  if [ "$mode" != 700 ]; then
    echo "$d must be mode 0700 (it is $mode): chmod 700 $d" >&2; return 1
  fi
  others="$(find "$d" -mindepth 1 -maxdepth 1 ! -name github-app.pem -exec printf '%s ' {} +)" || return 1
  if [ -n "$others" ]; then
    echo "$d must hold only github-app.pem (the directory is mounted into control-plane-web); also found: $others" >&2
    return 1
  fi
  f="$d/github-app.pem"
  [ -e "$f" ] || [ -L "$f" ] || return 0
  if [ -L "$f" ] || [ ! -f "$f" ]; then
    echo "$f must be a regular file (not a symlink)" >&2; return 1
  fi
  if [ "$(deploy_stat u "$f")" != "$(id -u)" ]; then
    echo "$f must be owned by the deploying user (uid $(id -u))" >&2; return 1
  fi
  mode="$(deploy_stat a "$f")"
  if [ "$mode" != 600 ] && [ "$mode" != 400 ]; then
    echo "$f must be mode 0600 or 0400 (it is $mode): chmod 600 $f" >&2; return 1
  fi
}
check_github_app_dir || exit 1

# Assistant app connections (personal_assistant.apps): the AES key that encrypts stored Google refresh tokens, in its
# OWN read-only mount. deploy.sh creates the (empty) directory; the operator creates apps.key, never this script.
APPS_DIR="$HOME/.config/herdr-engineering/apps"
check_apps_dir() {   # names and sizes only, never content
  local d="$APPS_DIR" mode others f
  [ -e "$d" ] || [ -L "$d" ] || return 0
  if [ -L "$d" ] || [ ! -d "$d" ]; then
    echo "$d must be a real directory (not a symlink or a file)" >&2; return 1
  fi
  if [ "$(deploy_stat u "$d")" != "$(id -u)" ]; then
    echo "$d must be owned by the deploying user (uid $(id -u))" >&2; return 1
  fi
  mode="$(deploy_stat a "$d")"
  if [ "$mode" != 700 ]; then
    echo "$d must be mode 0700 (it is $mode): chmod 700 $d" >&2; return 1
  fi
  others="$(find "$d" -mindepth 1 -maxdepth 1 ! -name apps.key -exec printf '%s ' {} +)" || return 1
  if [ -n "$others" ]; then
    echo "$d must hold only apps.key (the directory is mounted into control-plane-web); also found: $others" >&2
    return 1
  fi
  f="$d/apps.key"
  [ -e "$f" ] || [ -L "$f" ] || return 0
  if [ -L "$f" ] || [ ! -f "$f" ]; then
    echo "$f must be a regular file (not a symlink)" >&2; return 1
  fi
  if [ "$(deploy_stat u "$f")" != "$(id -u)" ]; then
    echo "$f must be owned by the deploying user (uid $(id -u))" >&2; return 1
  fi
  mode="$(deploy_stat a "$f")"
  if [ "$mode" != 600 ]; then
    echo "$f must be mode 0600 (it is $mode): chmod 600 $f" >&2; return 1
  fi
  if [ "$(deploy_stat s "$f")" != 32 ]; then
    echo "$f must be exactly 32 bytes (it is $(deploy_stat s "$f")): head -c 32 /dev/urandom > $f" >&2; return 1
  fi
}
check_apps_dir || exit 1

# Deployment definitions: their OWN read-only mount, refreshed by pipelines-sync.sh.
PIPELINES_DIR="$HOME/.local/share/herdr-engineering/pipelines"
check_pipelines_dir() {   # names only, never content
  local d="$PIPELINES_DIR" bad n
  [ -e "$d" ] || [ -L "$d" ] || return 0
  if [ -L "$d" ] || [ ! -d "$d" ]; then
    echo "$d must be a real directory (not a symlink or a file)" >&2; return 1
  fi
  if [ "$(deploy_stat u "$d")" != "$(id -u)" ]; then
    echo "$d must be owned by the deploying user (uid $(id -u))" >&2; return 1
  fi
  local permissions
  permissions="$(deploy_stat a "$d")" || return 1
  if [ $(( 0$permissions & 022 )) != 0 ]; then
    echo "$d must not be writable by group or other: chmod 755 $d" >&2; return 1
  fi
  bad="$(find "$d" -mindepth 1 -maxdepth 1 \( ! -type f -o ! -name '*.yaml' -o -perm -020 -o -perm -002 -o -size +65536c \) -exec printf '%s ' {} +)" || return 1
  if [ -n "$bad" ]; then
    echo "$d must hold only regular *.yaml files of at most 64 KiB, not writable by group/other (it is mounted into control-plane-web); found: $bad" >&2
    return 1
  fi
  n="$(find "$d" -mindepth 1 -maxdepth 1 -print0 | tr -cd '\000' | wc -c)" || return 1
  if [ "$n" -gt 256 ]; then echo "$d holds $n files (at most 256)" >&2; return 1; fi
}
check_pipelines_dir || exit 1

WORK=""; ENV_DIR=""; PREV_WORK=""
HOST_MUTATED=0
DEPLOY_FINISHED=0
# Start the worker again if --pause-worker stopped it. Idempotent; never fatal.
# shellcheck disable=SC2317
resume_worker() {
  [ "$WORKER_PAUSED" = 1 ] || return 0
  if docker start herdr-cp-worker >/dev/null 2>&1; then
    echo "resumed herdr-cp-worker"
  else
    echo "WARNING: could not start herdr-cp-worker; start it with: docker start herdr-cp-worker" >&2
    return 0
  fi
  WORKER_PAUSED=0
}
# Called by the EXIT trap via finish().
# shellcheck disable=SC2317
cleanup() {
  if [ -n "$PREV_WORK" ]; then git -C "$REPO" worktree remove --force "$PREV_WORK" >/dev/null 2>&1 || true; fi
  [ -z "$ENV_DIR" ] || rm -rf "$ENV_DIR"
  if [ -n "$WORK" ]; then
    if [ "$DRY" = 1 ]; then rm -rf "$WORK"
    else git -C "$REPO" worktree remove --force "$WORK" >/dev/null 2>&1 || rm -rf "$WORK"; fi
  fi
  deploy_lock_cleanup
}
# shellcheck disable=SC2317
finish() {
  local status=$? rollback_status=0
  # Repeated interrupts must not cut short recovery or release ownership early.
  trap '' INT TERM HUP
  trap - EXIT
  # The backgrounded prewarm has SIGINT ignored and is not the shell's foreground job, so an interrupt would otherwise
  # leave the container migrating the live database after the deploy lock is released. The `docker run` client must go
  # too: an interrupt that lands before the daemon has created the container would otherwise let the client start it
  # after the kill, so the client is stopped and reaped first and the name is cleared once more afterwards.
  if [ -n "${PREWARM_NAME:-}" ]; then
    docker kill "$PREWARM_NAME" >/dev/null 2>&1 || true
    local prewarm_pids="${PREWARM_PID:-}"
    [ -n "$prewarm_pids" ] || prewarm_pids=$(jobs -p 2>/dev/null || true)
    if [ -n "$prewarm_pids" ]; then
      # shellcheck disable=SC2086
      kill $prewarm_pids 2>/dev/null || true
      # shellcheck disable=SC2086
      wait $prewarm_pids 2>/dev/null || true
    fi
    docker kill "$PREWARM_NAME" >/dev/null 2>&1 || true
    docker rm -f "$PREWARM_NAME" >/dev/null 2>&1 || true
  fi
  resume_worker
  if [ "$HOST_MUTATED" = 1 ] && [ "$DEPLOY_FINISHED" = 0 ]; then
    rollback || rollback_status=$?
    [ "$rollback_status" != 3 ] || status=3
  fi
  deploy_lock_phase cleanup || true
  cleanup
  exit "$status"
}
trap finish EXIT
trap 'trap "" INT TERM HUP; exit 130' INT
trap 'trap "" INT TERM HUP; exit 143' TERM HUP

# Compare this deploy/control-plane/ directory (deploy.sh and the helpers it sources or runs from $HERE) with the
# target's: tracked edits, committed differences and untracked files all count. Called right after FULL is resolved,
# before any deploy step; a refusal exits holding the deploy lock, which the kernel releases.
differing_control_plane_paths() {
  # The target's objects may live in another repository (REF_REPO); borrow them read-only for the diff.
  local objs
  objs="$(git -C "$REF_REPO" rev-parse --path-format=absolute --git-path objects)"
  {
    GIT_ALTERNATE_OBJECT_DIRECTORIES="$objs" git -C "$HERE" diff --relative --name-only "$FULL" -- . \
      || echo "(could not compare with $SHA)"
    git -C "$HERE" ls-files --others --exclude-standard -- . || true
  } | sort -u
}

check_control_plane_matches_target() {
  local self msg tool paths count shown
  git -C "$REF_REPO" rev-parse --verify -q "$FULL:deploy/control-plane/deploy.sh" >/dev/null 2>&1 \
    || { echo "WARNING: $SHA has no deploy/control-plane/deploy.sh; running this one" >&2; return 0; }
  paths="$(differing_control_plane_paths)"
  [ -n "$paths" ] || return 0
  count="$(printf '%s\n' "$paths" | wc -l)"
  # awk reads all its input (head would close the pipe early: SIGPIPE, and set -e under pipefail would end the deploy silently)
  shown="$(printf '%s\n' "$paths" | awk 'NR <= 5 { printf "%s%s", (NR > 1 ? ", " : ""), $0 }')"
  [ "$count" -le 5 ] || shown="$shown, and $((count - 5)) more"
  self="$(readlink -f "${BASH_SOURCE[0]}")"
  tool="${HERDR_DEPLOY_TOOL:-$HOME/.local/bin/herdr-deploy}"
  msg="this deploy/control-plane ($HERE) differs from $SHA's in $count path(s): $shown"
  if [ "$DRY" = 1 ]; then
    echo "WARNING: $msg; a real deploy from a checkout is refused (the pinned tool $tool only warns, and --allow-script-mismatch deploys anyway)" >&2
  elif [ "$self" = "$(readlink -f "$tool" 2>/dev/null || true)" ]; then
    echo "WARNING: $msg; deploying with the pinned tool's own scripts" >&2
  elif [ "$ALLOW_SCRIPT_MISMATCH" = 1 ]; then
    echo "WARNING: $msg; continuing because of --allow-script-mismatch" >&2
  else
    echo "$msg: deploy with the pinned tool $tool, or git pull this checkout; --allow-script-mismatch overrides" >&2
    exit 1
  fi
}
# One deploy at a time (both locks released by the kernel on any exit). A dry run changes
# nothing, so it neither takes nor waits for the lock.
if [ "$DRY" = 0 ]; then
  deploy_lock_acquire || exit $?
  DEPLOY_LOCK="$STATE_DIR/deploy.lock"
  if ! deploy_compat_lock_acquire; then
    echo "another deploy.sh is still running after ${DEPLOY_LOCK_WAIT}s (lock $DEPLOY_LOCK); nothing was changed. Retry, or raise --deploy-lock-wait" >&2
    exit 1
  fi
fi

if [ "$DRY" = 0 ] && [ "$FETCH" = 1 ]; then git -C "$REPO" fetch -q origin; fi
FULL="$(git -C "$REF_REPO" rev-parse --verify "$REF^{commit}")"
SHA="${FULL:0:12}"
TAG="$SHA"
check_control_plane_matches_target

# Verify the exact main revision before staging anything. A pinned rollback
# to a different commit must remain possible when the current tip is broken.
if [ "$DRY" = 0 ]; then
  main_tip="$(git -C "$REPO" rev-parse --verify -q 'refs/remotes/origin/main^{commit}' || true)"
  case "$REF" in
    main|refs/heads/main|origin/main|refs/remotes/origin/main) check_visual=1 ;;
    *) check_visual=0 ;;
  esac
  if [ "$check_visual" = 1 ] || [ "$FULL" = "$main_tip" ]; then
    "$PY" "$HERE/main_visual_gate.py" "$FULL" || exit 1
  fi
fi

WORK="$(mktemp -d)"
# Only the tracked build inputs need to be readable by non-root image users.
# The enclosing directory stays private. Credentials and receipts keep the caller's mask.
(
  umask 022
  if [ "$DRY" = 1 ]; then
    git -c tar.umask=0022 -C "$REPO" archive "$FULL" | tar -x -C "$WORK"
  else
    git -C "$REPO" worktree add -q --detach "$WORK" "$FULL"
  fi
)
# herdr-eng from exactly the commit being deployed, so the rendered variables match
# the compose files that ship with it.
# Run from inside $WORK: `"$PY" -m` puts the cwd first on sys.path, so a caller
# standing in another checkout would otherwise get that checkout's code.
herdr_eng() { (cd "$WORK" && PYTHONPATH="$WORK" "$PY" -m herdr_engineering.cli "$@"); }

# Validation prints revision and host count only, never a value.
if ! herdr_eng fleet config validate --path "$CENTRAL" >/dev/null 2>&1; then
  echo "central fleet config is invalid: $CENTRAL (check it with: herdr-eng fleet config validate --path $CENTRAL; or $INIT_HINT)" >&2
  exit 1
fi

echo "deploying $REF = $SHA"
echo "central config: $CENTRAL -> its directory $FLEET_DIR mounted read-only, file at $MOUNT_TARGET"
COLLAB_FILES=()
EDGE_SERVICE=()
COLLAB=0
if [ -e "$COLLAB_MARKER" ]; then
  COLLAB=1
  COLLAB_FILES=(-f "$WORK/deploy/control-plane/compose.collab.yaml")
  EDGE_SERVICE=(collab-public collab-edge)
  echo "collaboration network: enabled (marker $COLLAB_MARKER)"
fi

# Transient compose variables: 0600 file in a 0700 directory, gone on any exit.
# NOTHING on the host changes before the image is built: the compose env and both
# slices are rendered into this temp dir first and installed by forward() below.
ENV_DIR="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/herdr-cp-env.XXXXXX")"
ENV_FILE="$ENV_DIR/compose.env"
herdr_eng fleet config render-compose --path "$CENTRAL" --out "$ENV_FILE" >/dev/null
chmod 600 "$ENV_FILE"

# ---- optional Hindsight memory: validated BEFORE anything changes (also in --dry-run) ----
MEM_PIN=""; MEM_CK=""; MEM_TAG=""; MEM_PORT=""; MEM_MODEL_DIR=""; MEM_STATE_DIR="$HOME/.local/state/herdr-engineering/memory"
if [ "$MEMORY" = 1 ]; then
  # the memory functions come from the commit being deployed (same rule as herdr_eng): sourced, not forked
  MEM_LIB="$WORK/deploy/control-plane/memory-deploy.sh"
  [ -r "$MEM_LIB" ] || { echo "--with-memory: $MEM_LIB is missing in $SHA; nothing was changed" >&2; exit 1; }
  # shellcheck source=memory-deploy.sh
  . "$MEM_LIB"
fi
if [ "$MEMORY" = 1 ]; then memory_preflight || exit 1; fi

# The read-only explorer's CLI/profile use the app's existing rollout, lock
# and rollback, independently of the optional backend memory step.
MEMORY_CLIENT_LIB="$WORK/deploy/control-plane/memory-client-deploy.sh"
[ -f "$MEMORY_CLIENT_LIB" ] || MEMORY_CLIENT_LIB="$HERE/memory-client-deploy.sh"
. "$MEMORY_CLIENT_LIB"
memory_client_preflight || exit 1
# Private bridge activation is an explicit, separately reviewed opt-in.
source "$HERE/web-egress-deploy.sh"
web_egress_preflight || exit 1

# only_file <dir> <name>: the directory (mounted whole into a container) holds nothing else
only_file() {
  [ -d "$1" ] || return 0
  local others
  others="$(find "$1" -mindepth 1 -maxdepth 1 ! -name "$2" ! -name ".$2.*.tmp" -exec printf '%s ' {} +)" || return 1
  if [ -n "$others" ]; then
    echo "$1 must hold only $2 (it is mounted into a container); also found: $others" >&2
    return 1
  fi
}

# llm-proxy gets ONLY the llm slice (llm + control_plane.llm_proxy), in a directory of
# its own that is mounted read-only; never the central file.
NEW_LLM="$ENV_DIR/new/llm-proxy/llm-config.json"
if ! herdr_eng fleet config render-llm --path "$CENTRAL" --out "$NEW_LLM" >/dev/null; then
  echo "the llm section is missing or invalid in $CENTRAL (needed by llm-proxy)" >&2
  exit 1
fi
if [ "$DRY" = 1 ]; then LLM_DIR="$(dirname "$NEW_LLM")"
else LLM_DIR="$HOME/.config/herdr-engineering/llm-proxy"; only_file "$LLM_DIR" llm-config.json || exit 1; fi
export HERDR_LLM_SLICE_DIR="$LLM_DIR"

# Share links: share-public gets ONLY the render-share slice (control_plane.share serving keys + the Cognito
# identifiers). The slice is always rendered (to validate), installed only when share is enabled. An older
# candidate without the command has no share wiring at all.
SHARE=0; NEW_SHARE=""
if grep -q '"render-share"' "$WORK/herdr_engineering/cli.py" 2>/dev/null; then
  NEW_SHARE="$ENV_DIR/new/share/share-config.json"
  # render-share prints the reason (key names and how to fix it, never a value) on failure
  if ! SHARE_OUT="$(herdr_eng fleet config render-share --path "$CENTRAL" --out "$NEW_SHARE")"; then
    echo "control_plane.share is incomplete or invalid in $CENTRAL; nothing was changed" >&2
    exit 1
  fi
  case "$SHARE_OUT" in *share=enabled) SHARE=1 ;; esac
fi
if [ "$SHARE" = 1 ] && [ "$COLLAB" = 0 ]; then
  echo "control_plane.share.enabled is true but the collaboration network is off: share links are served behind" \
       "the collab edge (create $COLLAB_MARKER), or set control_plane.share.enabled: false" >&2
  exit 1
fi
if [ "$DRY" = 1 ]; then
  SHARE_DIR="$ENV_DIR/new/share"
  export HERDR_SHARES_DIR="$ENV_DIR/shares" HERDR_SHARE_EVENTS_DIR="$ENV_DIR/share-events"
  export HERDR_COLLAB_MIRROR_DIR="$ENV_DIR/collab-mirror"
  export HERDR_COLLAB_OUTBOX_DIR="$ENV_DIR/collab-outbox"
  export HERDR_COLLAB_SPOOL_DIR="$ENV_DIR/collab-spool"
else
  SHARE_DIR="$HOME/.config/herdr-engineering/share"
  if [ "$SHARE" = 1 ]; then only_file "$SHARE_DIR" share-config.json || exit 1; fi
  # bundles (web writes, worker sweeps, share-public reads) and share-public's events file (worker reads)
  export HERDR_SHARES_DIR="$HOME/.local/share/herdr-engineering/shares"
  export HERDR_SHARE_EVENTS_DIR="$HOME/.local/share/herdr-engineering/share-events"
  # collaborator bridge, beside them on the same large storage: the worker's mirror (collab-public reads it) and
  # spool (assembled uploads, worker-private), and the outbox collab-public writes. Pairwise disjoint siblings.
  export HERDR_COLLAB_MIRROR_DIR="$HOME/.local/share/herdr-engineering/collab-mirror"
  export HERDR_COLLAB_OUTBOX_DIR="$HOME/.local/share/herdr-engineering/collab-outbox"
  export HERDR_COLLAB_SPOOL_DIR="$HOME/.local/share/herdr-engineering/collab-spool"
fi
export HERDR_SHARE_CONFIG_DIR="$SHARE_DIR"
SHARE_CONFIG="$SHARE_DIR/share-config.json"
SHARE_SERVICE=()
[ "$SHARE" = 0 ] || SHARE_SERVICE=(share-public)

# Artifact host: a DIRECTORY rendered from control_plane.artifact_host, the Cognito identifiers of control_plane.collab and
# the digest of control_plane.artifact_library.host_key: one config slice per role (public.json, internal.json,
# migrate.json), the database admin's password and roles.sql. Always rendered (to validate), installed only when enabled.
# An older candidate without the command has no host wiring at all.
ARTIFACT_HOST=0; NEW_AH=""
AH_PROJECT="herdr-artifact-host"
if grep -q '"render-artifact-host"' "$WORK/herdr_engineering/cli.py" 2>/dev/null \
    && [ -f "$WORK/deploy/artifact-host/compose.yaml" ] && [ -f "$WORK/deploy/control-plane/compose.artifact-host.yaml" ]; then
  NEW_AH="$ENV_DIR/new/artifact-host"
  if ! AH_OUT="$(herdr_eng fleet config render-artifact-host --path "$CENTRAL" --out "$NEW_AH")"; then
    echo "control_plane.artifact_host is incomplete or invalid in $CENTRAL; nothing was changed" >&2
    exit 1
  fi
  case "$AH_OUT" in *artifact_host=enabled) ARTIFACT_HOST=1 ;; esac
fi
if [ "$ARTIFACT_HOST" = 1 ] && [ "$COLLAB" = 0 ]; then
  echo "control_plane.artifact_host.enabled is true but the collaboration network is off: the host is served behind" \
       "the collab edge (create $COLLAB_MARKER), or set control_plane.artifact_host.enabled: false" >&2
  exit 1
fi
if [ "$DRY" = 1 ]; then AH_DIR="$NEW_AH"; else AH_DIR="$HOME/.config/herdr-engineering/artifact-host"; fi
AH_FILES=(public.json internal.json migrate.json db-admin-password roles.sql)
AH_PUBLIC_HOST=""; AH_MEMBER_HOST=""; SHARE_MEMBER_HOST=""
[ "$ARTIFACT_HOST" = 1 ] && { AH_PUBLIC_HOST="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["public_host"])' "$NEW_AH/public.json")" \
  && [ -n "$AH_PUBLIC_HOST" ] || { echo "cannot read the artifact host's public name from its rendered slice" >&2; exit 1; }; }
# Optional own origin for the member web UI (control_plane.artifact_host.member_host): empty when unset.
[ "$ARTIFACT_HOST" = 1 ] && { AH_MEMBER_HOST="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("member_host", ""))' "$NEW_AH/public.json")" \
  || { echo "cannot read the artifact host's member name from its rendered slice" >&2; exit 1; }; }
# What the PREVIOUS deploy left running: the marker it wrote on success, else (older deploys) whether the project has
# containers. A rollback restores THIS, not whatever the new configuration says.
AH_STATE="$HOME/.config/herdr-engineering/artifact-host.state"
PREV_AH=0
if [ -f "$AH_STATE" ]; then [ "$(cat "$AH_STATE" 2>/dev/null)" != enabled ] || PREV_AH=1
elif [ -n "$(docker ps -q --filter "label=com.docker.compose.project=$AH_PROJECT" 2>/dev/null || true)" ]; then PREV_AH=1; fi
# ah_run <worktree> <image tag> <compose args...>: the artifact host's own project (that worktree's compose file, none of the
# control plane's), with this deploy's config directory. The only place the host's variables are set (see the refusal above).
ah_run() {
  local tree="$1" tag="$2"; shift 2
  # Both release trees are disposable. Keep the relay bind readable across
  # restarts, even with umask 077, using the config of the requested ref.
  if [ "$1" = up ] && [[ " $* " == *" artifact-host-relay "* ]]; then
    install -m 0644 "$tree/deploy/artifact-host/relay/nginx.conf" "$AH_DIR/relay-nginx.conf.tmp" \
      && mv -f "$AH_DIR/relay-nginx.conf.tmp" "$AH_DIR/relay-nginx.conf" || return 1
  fi
  HERDR_ARTIFACT_HOST_TAG="$tag" HERDR_ARTIFACT_HOST_DIR="$AH_DIR" \
    docker compose -p "$AH_PROJECT" -f "$tree/deploy/artifact-host/compose.yaml" -f "$HERE/relay-mount.yaml" "$@"
}
ah_compose() { ah_run "$WORK" "$TAG" "$@"; }
AH_MIGRATED=0        # set when the deploy may have changed the SCHEMA (a failed migration, or the applied-migration count moved)
AH_MANUAL=0          # a rollback that could not revert the host and says so
AH_BACKUP_FILE=""

# The edge bind-mounts this single nginx.conf, so it is written IN PLACE (same inode): a
# rename-replace would leave the running container reading the old file.
EDGE_CONF_CHANGED=0
write_edge_conf() {   # <source file>: in place; sets EDGE_CONF_CHANGED when it changed
  [ -e "$HERDR_COLLAB_EDGE_CONF" ] || install -m 0644 /dev/null "$HERDR_COLLAB_EDGE_CONF"
  if ! cmp -s "$1" "$HERDR_COLLAB_EDGE_CONF"; then
    cat "$1" > "$HERDR_COLLAB_EDGE_CONF"
    EDGE_CONF_CHANGED=1
  fi
}
reload_edge_if_changed() {
  if [ "$EDGE_CONF_CHANGED" = 1 ] && docker inspect herdr-collab-edge >/dev/null 2>&1; then
    docker exec herdr-collab-edge nginx -s reload >/dev/null
  fi
  EDGE_CONF_CHANGED=0
}

NEW_COLLAB=""
if [ "$COLLAB" = 1 ]; then
  # collab-public gets ONLY control_plane.collab (public identifiers), never the central
  # file. The slice's own directory is mounted (not the file), so a re-render is seen.
  NEW_COLLAB="$ENV_DIR/new/collab/collab-config.json"
  if ! herdr_eng fleet config render-collab --path "$CENTRAL" --out "$NEW_COLLAB" >/dev/null; then
    echo "collaboration is enabled ($COLLAB_MARKER) but control_plane.collab is missing or invalid in $CENTRAL" >&2
    exit 1
  fi
  if [ "$DRY" = 1 ]; then COLLAB_DIR="$(dirname "$NEW_COLLAB")"
  else COLLAB_DIR="$HOME/.config/herdr-engineering/collab"; only_file "$COLLAB_DIR" collab-config.json || exit 1; fi
  COLLAB_CONFIG="$COLLAB_DIR/collab-config.json"
  if ! grep -qE '^HERDR_COLLAB_CERT_DIR=.+' "$ENV_FILE"; then
    echo "collaboration is enabled ($COLLAB_MARKER) but control_plane.compose.HERDR_COLLAB_CERT_DIR is not set in $CENTRAL" >&2
    exit 1
  fi
  export HERDR_COLLAB_CONFIG_DIR="$COLLAB_DIR"
  # The edge conf for this config: the repo file, plus the share host server only when share is enabled.
  NEW_EDGE="$ENV_DIR/new/collab-edge/nginx.conf"
  EDGE_TEMPLATE="$WORK/deploy/control-plane/collab-edge/nginx.conf"
  if [ -n "$NEW_SHARE" ] || [ -n "$NEW_AH" ]; then
    herdr_eng fleet config render-edge --path "$CENTRAL" --template "$EDGE_TEMPLATE" --out "$NEW_EDGE" >/dev/null || exit 1
  else
    mkdir -p "$(dirname "$NEW_EDGE")" && cp "$EDGE_TEMPLATE" "$NEW_EDGE"
  fi
  if [ "$DRY" = 1 ]; then
    # Placeholders so the offline compose validation can resolve the paths.
    export HERDR_COLLAB_EDGE_CONF="$NEW_EDGE"
    export HERDR_COLLAB_DATA_DIR="$ENV_DIR/collab-data"
    export HERDR_COLLAB_SYNC_DIR="$ENV_DIR/collab-sync"
    export HERDR_ACCESS_DIR="$ENV_DIR/access"
  else
    export HERDR_COLLAB_EDGE_CONF="$HOME/.config/herdr-engineering/collab-edge/nginx.conf"
    export HERDR_COLLAB_DATA_DIR="$HOME/.local/share/herdr-engineering/collab"
    export HERDR_COLLAB_SYNC_DIR="$HOME/.local/share/herdr-engineering/collab-sync"
    export HERDR_ACCESS_DIR="$HOME/.local/share/herdr-engineering/access"
    # The edge mounts control_plane.compose.HERDR_COLLAB_CERT_DIR; collab-sync copies the
    # certificate there (the timer has no environment, so it gets the path as a flag).
    CERT_DIR_VALUE="$(grep -E '^HERDR_COLLAB_CERT_DIR=' "$ENV_FILE" | cut -d= -f2- | tr -d "'\"")"
  fi
fi

# Fabric-trust listener (SPEC 6a): only with the collab overlay AND control_plane.collab.fabric_trust.listen_* set.
# The address was validated (tailnet range) by the config; docker publishes exactly that host:port.
FABRIC=0
FABRIC_SERVICE_ORPHAN=0
FABRIC_SERVICE=()   # the services only the fabric overlay defines; rebuilt per checkout on rollback
# An older candidate (a rollback target, a pinned --ref) has neither the helper nor the overlay: no listener then.
if [ "$COLLAB" = 1 ] && grep -q 'fabric-listener' "$WORK/herdr_engineering/cli.py" 2>/dev/null \
    && [ -f "$WORK/deploy/control-plane/compose.collab-fabric.yaml" ]; then
  if ! FABRIC_LISTEN="$(herdr_eng fleet config fabric-listener --path "$CENTRAL")"; then
    echo "control_plane.collab.fabric_trust is invalid in $CENTRAL" >&2
    exit 1
  fi
  if [ -n "$FABRIC_LISTEN" ]; then
    FABRIC=1
    read -r FABRIC_HOST FABRIC_PORT <<< "$FABRIC_LISTEN"
    export HERDR_COLLAB_FABRIC_BIND="$FABRIC_HOST" HERDR_COLLAB_FABRIC_PORT="$FABRIC_PORT"
    if [ "$DRY" = 1 ]; then export HERDR_COLLAB_FABRIC_WHOIS_DIR="$ENV_DIR/fabric-whois"
    else export HERDR_COLLAB_FABRIC_WHOIS_DIR="$HOME/.local/share/herdr-engineering/collab-fabric-whois"; fi
    COLLAB_FILES+=(-f "$WORK/deploy/control-plane/compose.collab-fabric.yaml")
    EDGE_SERVICE=(fabric-whois ${EDGE_SERVICE[@]+"${EDGE_SERVICE[@]}"})
    FABRIC_SERVICE=(fabric-whois)
    echo "fabric-trust listener: $FABRIC_HOST:$FABRIC_PORT (whois sidecar fabric-whois)"
    # Host hardening the listener relies on but a deploy cannot install (root): warn, never fail.
    FABRIC_FW="$WORK/deploy/control-plane/collab-fabric-firewall.sh"
    if [ -x "$FABRIC_FW" ]; then
      FW_RC=0; "$FABRIC_FW" --check >/dev/null 2>&1 || FW_RC=$?
      case "$FW_RC" in
        0) ;;
        2) FW_BOOT=""
           if systemctl is-enabled herdr-collab-fabric-firewall.service >/dev/null 2>&1; then
             FW_BOOT="; boot unit herdr-collab-fabric-firewall.service is enabled"
           fi
           echo "NOTE: fabric network firewall rules could not be verified without root${FW_BOOT}. To verify: sudo $FABRIC_FW --check" >&2 ;;
        *) echo "WARNING: fabric network firewall is not confirmed present: collab-public's network has a default route" \
             "and can reach this host's own addresses. As root run: $FABRIC_FW --install  (docs/operations/fabric-trust.md, Required hardening)" >&2 ;;
      esac
    fi
    if [ ! -e /etc/systemd/system/docker.service.d/after-tailscale.conf ]; then
      echo "WARNING: docker is not ordered after tailscaled: after a reboot the published fabric port may fail to bind and the PUBLIC collab site" \
        "stay down. Install $WORK/deploy/control-plane/docker-after-tailscale.conf as /etc/systemd/system/docker.service.d/after-tailscale.conf" >&2
    fi
  fi
fi

COMPOSE_FILES=(-f "$WORK/deploy/control-plane/compose.yaml" ${COLLAB_FILES[@]+"${COLLAB_FILES[@]}"})
if [ "$WEB_EGRESS_COMPOSE_ENABLED" = 1 ]; then
  COMPOSE_FILES+=(-f "$WEB_EGRESS_OVERLAY")
fi
if [ "$ARTIFACT_HOST" = 1 ] && [ -f "$WORK/deploy/control-plane/compose.artifact-host.yaml" ]; then
  COMPOSE_FILES+=(-f "$WORK/deploy/control-plane/compose.artifact-host.yaml")
fi
# The herdr-jobs container (compose.jobs.yaml: gateway monitor and both backups under supercronic) replaces the headnode's
# systemd timers. Older commits (a rollback target, a pinned --ref) lack the overlay: no jobs container then.
JOBS=0
if [ -f "$WORK/deploy/control-plane/compose.jobs.yaml" ] && [ -f "$WORK/deploy/control-plane/jobs/Dockerfile" ]; then
  JOBS=1
  COMPOSE_FILES+=(-f "$WORK/deploy/control-plane/compose.jobs.yaml")
  # Non-secret facts about the deploying user, substituted by compose (never written to the rendered env file): the
  # container runs as this user (so the backups it writes stay theirs), with the docker socket's group.
  # The gid comes from the socket ONLY: with no socket, compose would create the bind-mount source /var/run/docker.sock as a
  # root-owned directory, and a guessed `docker` group would hide that. (HERDR_JOBS_DOCKER_SOCK is a test seam for the check;
  # the compose mount is always /var/run/docker.sock.)
  JOBS_DOCKER_SOCK="${HERDR_JOBS_DOCKER_SOCK:-/var/run/docker.sock}"
  if [ ! -S "$JOBS_DOCKER_SOCK" ]; then
    echo "the herdr-jobs container needs the host docker socket, but $JOBS_DOCKER_SOCK is not a socket (is docker running here?); not deploying" >&2
    exit 1
  fi
  JOBS_DOCKER_GID="$(deploy_stat g "$JOBS_DOCKER_SOCK")"
  if ! [[ "${JOBS_DOCKER_GID:-}" =~ ^[0-9]+$ ]]; then
    echo "cannot read the group of the docker socket $JOBS_DOCKER_SOCK for the herdr-jobs container" >&2
    exit 1
  fi
  HERDR_JOBS_UID="$(id -u)"; HERDR_JOBS_GID="$(id -g)"
  export HERDR_JOBS_UID HERDR_JOBS_GID HERDR_JOBS_HOME="$HOME" HERDR_JOBS_DOCKER_GID="$JOBS_DOCKER_GID"
  # Sources of the mounts that vary by host (compose.jobs.yaml). Each is the real path when this host has the feature and an
  # empty placeholder under JOBS_PLACEHOLDERS otherwise (docker would create a missing source as a root-owned directory, and a
  # directory where a file is expected breaks the mount). A caller may pre-set any HERDR_JOBS_* to point elsewhere.
  JOBS_PLACEHOLDERS="$HOME/.local/share/herdr-engineering/jobs-placeholder"
  JOBS_PH_DIRS=(); JOBS_PH_FILES=()
  jobs_source() {   # jobs_source <var> <kind: d|f> <real path> <placeholder name>
    local var="$1" kind="$2" real="$3" name="$4" cur="${!1:-}"
    if [ -n "$cur" ]; then :
    elif [ "$DRY" = 1 ]; then cur="$real"
    elif [ "$kind" = d ] && [ -d "$real" ]; then cur="$real"
    elif [ "$kind" = f ] && [ -f "$real" ]; then cur="$real"
    else
      cur="$JOBS_PLACEHOLDERS/$name"
      if [ "$kind" = d ]; then JOBS_PH_DIRS+=("$cur"); else JOBS_PH_FILES+=("$cur"); fi
    fi
    export "$var=$cur"
  }
  # collab: the real directories when collab is deployed here (the deploy lock is the SAME file collab-sync takes)
  if [ "$COLLAB" = 1 ]; then
    export HERDR_JOBS_COLLAB_SYNC_DIR="$HERDR_COLLAB_SYNC_DIR" HERDR_JOBS_COLLAB_DATA_DIR="$HERDR_COLLAB_DATA_DIR" \
      HERDR_JOBS_COLLAB_CERT_DIR="${CERT_DIR_VALUE:-$ENV_DIR/collab-edge-certs}"
  else
    export HERDR_JOBS_COLLAB_SYNC_DIR="$JOBS_PLACEHOLDERS/collab-sync" HERDR_JOBS_COLLAB_DATA_DIR="$JOBS_PLACEHOLDERS/collab" \
      HERDR_JOBS_COLLAB_CERT_DIR="$JOBS_PLACEHOLDERS/collab-edge-certs"
    JOBS_PH_DIRS+=("$JOBS_PLACEHOLDERS/collab-sync" "$JOBS_PLACEHOLDERS/collab" "$JOBS_PLACEHOLDERS/collab-edge-certs")
    JOBS_PH_FILES+=("$JOBS_PLACEHOLDERS/collab-sync.lock")
  fi
  jobs_source HERDR_JOBS_AWS_CREDENTIALS f "$HOME/.aws/credentials" aws-credentials
  jobs_source HERDR_JOBS_AWS_CONFIG f "$HOME/.aws/config" aws-config
  jobs_source HERDR_JOBS_ACME_CREDENTIALS f "$HOME/.config/herdr-engineering/aws-acme-credentials" aws-acme-credentials
  jobs_source HERDR_JOBS_SSH_KEY f "$HOME/.ssh/id_ed25519" ssh-key
  jobs_source HERDR_JOBS_SSH_KNOWN_HOSTS f "$HOME/.ssh/known_hosts" ssh-known-hosts
  jobs_source HERDR_JOBS_SSH_CONFIG f "$HOME/.ssh/config" ssh-config
  jobs_source HERDR_JOBS_TAILSCALE_DIR d /var/run/tailscale tailscale
  jobs_source HERDR_JOBS_CI_RELAY_KEY_FILE f "$HOME/.config/herdr-engineering/ci-report-relay.env" ci-relay-key
fi
export HERDR_CP_WEB_EGRESS_CIDR="$MEMORY_PRIVATE_EGRESS_CIDR"
export HERDR_CP_WEB_EGRESS_GENERATION="$WEB_EGRESS_GENERATION"
# Every service of ours that runs the herdr-engineering image and reads the fleet
# config: rolled forward (and back) together on one tag.
APP_SERVICES=(control-plane-web control-plane-worker llm-proxy fabric-gateway herdr-web)
# A proxy may run on a non-default port. Never create a listener or change its existing bind.
if [ "$DASHBOARD" = 1 ]; then
  export HERDR_DASHBOARD_PROXY_KEY_DIR="$HOME/.config/herdr-engineering/dashboard-proxy"
  PROXY_BIND="$(grep -E '^HERDR_CP_WEB_BIND=' "$ENV_FILE" | cut -d= -f2- | tr -d "'\"")"
  HERDR_DASHBOARD_PROXY_PORT="$("$PY" "$STATE_HELPER" dashboard-port "$PROJECT" "$PROXY_BIND" "$HERDR_DASHBOARD_PROXY_KEY_DIR")" || exit 1
  export HERDR_DASHBOARD_PROXY_PORT
  APP_SERVICES+=(dashboard-proxy)
fi
# herdr-jobs runs its own image, built from the same commit on top of herdr-engineering:$TAG; it rolls forward and back
# with the rest (rollback_services drops it for a release that predates it).
[ "$JOBS" = 0 ] || APP_SERVICES+=(herdr-jobs)

ENROLLMENT_DIR="$HOME/.local/state/herdr-engineering/app-enrollment"
check_enrollment_dir() {
  if [ -e "$ENROLLMENT_DIR" ] || [ -L "$ENROLLMENT_DIR" ]; then
    if [ -L "$ENROLLMENT_DIR" ] || [ ! -d "$ENROLLMENT_DIR" ] || [ ! -O "$ENROLLMENT_DIR" ] ||
       [ "$(deploy_stat a "$ENROLLMENT_DIR")" != 700 ]; then
      echo "app-enrollment must be a real directory owned by the deploy user with mode 0700" >&2
      return 1
    fi
  fi
}
if [ "$CHECKPOINT_ONLY" != 1 ]; then check_enrollment_dir || exit 1; fi

if [ "$DRY" = 1 ]; then
  echo "[dry-run] rendered the compose variables to a 0600 file in a 0700 temp dir (removed on exit)"
  if docker compose version >/dev/null 2>&1; then
    # -q prints nothing on success; errors are withheld so no value can leak.
    if HERDR_CP_FLEET_DIR="$FLEET_DIR" HERDR_CP_GITHUB_APP_DIR="$GITHUB_APP_DIR" \
        HERDR_CP_APPS_DIR="$APPS_DIR" HERDR_CP_PIPELINES_DIR="$PIPELINES_DIR" HERDR_CP_IMAGE_TAG="$TAG" HERDR_CP_GIT_COMMIT="$SHA" \
        docker compose --env-file "$ENV_FILE" -p "$PROJECT" ${COMPOSE_FILES[@]+"${COMPOSE_FILES[@]}"} config -q >/dev/null 2>&1; then
      echo "[dry-run] docker compose config: valid"
    else
      echo "[dry-run] docker compose config FAILED (details withheld; they could contain values)" >&2
      exit 1
    fi
    if [ "$ARTIFACT_HOST" = 1 ]; then
      if ah_run "$WORK" "$TAG" config -q >/dev/null 2>&1; then
        echo "[dry-run] artifact host docker compose config: valid"
      else
        echo "[dry-run] artifact host docker compose config FAILED (details withheld; they could contain values)" >&2
        exit 1
      fi
    fi
  else
    echo "[dry-run] docker compose not available: skipped offline compose validation"
  fi
  if [ "$MEMORY" = 1 ]; then
    if docker compose version >/dev/null 2>&1; then
      if HERDR_CP_FLEET_DIR="$FLEET_DIR" HERDR_CP_GITHUB_APP_DIR="$GITHUB_APP_DIR" \
          HERDR_CP_APPS_DIR="$APPS_DIR" HERDR_CP_PIPELINES_DIR="$PIPELINES_DIR" HERDR_CP_IMAGE_TAG="$TAG" HERDR_CP_GIT_COMMIT="$SHA" \
          docker compose --env-file "$ENV_FILE" -p "$PROJECT" --profile memory ${COMPOSE_FILES[@]+"${COMPOSE_FILES[@]}"} config -q >/dev/null 2>&1; then
        echo "[dry-run] docker compose --profile memory config: valid"
      else
        echo "[dry-run] docker compose --profile memory config FAILED (details withheld; they could contain values)" >&2
        exit 1
      fi
    fi
    echo "[dry-run] memory: amd64 host, control_plane.memory complete, pin $MEM_PIN found in $MEM_CK"
    echo "[dry-run] memory: after the control plane is verified, would build herdr-memory-hindsight:$MEM_TAG from the pinned checkout and recreate ONLY hindsight-db and hindsight-api (loopback port $MEM_PORT); a failure exits 4 and never touches the control plane"
    if [ "$JOBS" = 1 ]; then
      echo "[dry-run] memory: the Hindsight backup is scheduled by the herdr-jobs container (NO herdr-hindsight-backup.timer installed); would record ~/.local/state/herdr-engineering/memory/deployed.json"
    else
      echo "[dry-run] memory: would install the backup timer (herdr-hindsight-backup.timer) and record ~/.local/state/herdr-engineering/memory/deployed.json"
    fi
  fi
  # the same checks the real install makes (JOBS=1 AND the candidate's script knows --jobs-container) decide the wording
  DRY_PIPES_UNIT="timer"; DRY_COLLAB_UNITS="the collab-sync, collab-cert-renew and collab-spawn timers"
  if [ "$JOBS" = 1 ] && grep -q -- '--jobs-container' "$WORK/deploy/control-plane/pipelines-sync.sh" 2>/dev/null; then
    DRY_PIPES_UNIT="fallback service unit and NO timer (the herdr-jobs container runs the sync; an existing herdr-pipelines-sync.timer is disabled once the container is healthy, but kept while ${HERDR_JOBS_SSH_KEY:-$HOME/.ssh/id_ed25519} is missing or empty)"
  fi
  if [ "$JOBS" = 1 ] && grep -q -- '--jobs-container' "$WORK/deploy/control-plane/collab-sync.sh" 2>/dev/null; then
    DRY_COLLAB_UNITS="the collab-sync and collab-cert-renew fallback service units but NOT their timers (the herdr-jobs container runs both), plus the herdr-collab-spawn timer, which stays native"
  fi
  echo "[dry-run] would run: herdr-eng fleet config render-compose --path <central> --out <file>"
  echo "[dry-run] control-plane-web and worker mount $FLEET_DIR read-only; the file is $MOUNT_TARGET"
  echo "[dry-run] control-plane-web mounts $GITHUB_APP_DIR read-only at /etc/herdr/github-app$([ -d "$GITHUB_APP_DIR" ] || echo ' (would create it empty, 0700)')"
  echo "[dry-run] control-plane-web mounts $APPS_DIR read-only at /etc/herdr/apps$([ -d "$APPS_DIR" ] || echo ' (missing: a real deploy makes it empty, 0700; the operator adds apps.key)')"
  echo "[dry-run] control-plane-web mounts $PIPELINES_DIR read-only at /etc/herdr/pipelines$([ -d "$PIPELINES_DIR" ] || echo ' (missing: a real deploy creates it empty, 0755)'); after the build would install the herdr-pipelines-sync ${DRY_PIPES_UNIT}"
  echo "[dry-run] would dump the control-plane database before the migration (predeploy-controlplane-*.dump, newest 5)$([ "$JOBS" = 0 ] && echo ' and, after the deploy, install the herdr-controlplane-backup timer')"
  echo "[dry-run] llm-proxy mounts only the llm slice (rendered to a temp dir; would install it at ~/.config/herdr-engineering/llm-proxy/)"
  if [ "$COLLAB" = 1 ]; then
    echo "[dry-run] rendered control_plane.collab to a temp slice; after the build would install it at ~/.config/herdr-engineering/collab/, the edge nginx.conf, and ${DRY_COLLAB_UNITS}"
  fi
  if [ "$SHARE" = 1 ]; then
    echo "[dry-run] share links enabled: rendered the share slice to a temp dir (would install it at ~/.config/herdr-engineering/share/), the edge conf gains the share host's server block, the edge certificate must name that host, share-public would be force-recreated before the edge"
  fi
  if [ "$ARTIFACT_HOST" = 1 ]; then
    echo "[dry-run] artifact host enabled: rendered its configuration to a temp dir (would install it in a 0700 $AH_DIR), the edge conf gains its server block and /mcp/artifacts, would build herdr-artifact-host:$TAG, create the database roles, back the database up, run migrate, and bring up project $AH_PROJECT (db, public, internal, relay) healthy BEFORE the control plane's compose up"
  fi
  if [ "$JOBS" = 1 ]; then
    echo "[dry-run] herdr-jobs: would build herdr-jobs:$TAG on herdr-engineering:$TAG (gateway monitor, both backups, fabric and collab certificates, collab sync, pipelines sync and the CI report relay under supercronic, running as uid $HERDR_JOBS_UID with docker gid $HERDR_JOBS_DOCKER_GID), create its bind-mounted directories, and install NO systemd backup timer; once it is healthy would disable the superseded user timers herdr-gateway-monitor.timer, herdr-hindsight-backup.timer, herdr-controlplane-backup.timer, herdr-fabric-certs.timer, herdr-collab-cert-renew.timer, herdr-collab-sync.timer, herdr-pipelines-sync.timer and herdr-ci-report-relay.timer if present; herdr-collab-spawn stays native"
  fi
  echo "[dry-run] would prewarm the target image checkpoint on an existing deployment when its CLI supports it, before host or service changes (waiting up to ${CHECKPOINT_LOCK_WAIT}s for the worker's materializer lock; stopped after ${CHECKPOINT_TIMEOUT}s or at ${CHECKPOINT_MEMORY} of memory$([ "$PAUSE_WORKER" = 1 ] && echo '; --pause-worker: herdr-cp-worker is stopped for the prewarm and started again after'))"
  if [ "$CHECKPOINT_ONLY" = 1 ]; then
    echo "[dry-run] would stop after checkpoint prewarm and record checkpoint_ready"
    exit 0
  fi
  echo "[dry-run] would build herdr-engineering:$TAG and recreate ${APP_SERVICES[*]}${EDGE_SERVICE[*]:+ ${EDGE_SERVICE[*]}}${SHARE_SERVICE[*]:+ ${SHARE_SERVICE[*]}}"
  exit 0
fi

check_fabric_token_dir() {   # create it 0700 when missing, then verify it; never prints token content
  local d="$HOME/.config/herdr-engineering/fabric-gateway" mode
  if [ ! -e "$d" ] && [ ! -L "$d" ]; then
    mkdir -p "$(dirname "$d")" && mkdir -m 700 "$d" || return 1
  fi
  if [ -L "$d" ] || [ ! -d "$d" ]; then
    echo "$d (the fabric-gateway token mount) must be a real directory (not a symlink or a file)" >&2; return 1
  fi
  if [ "$(deploy_stat u "$d")" != "$(id -u)" ]; then
    echo "$d (the fabric-gateway token mount) must be owned by the deploying user (uid $(id -u)); docker creates it root-owned when it is missing at compose time" >&2; return 1
  fi
  mode="$(deploy_stat a "$d")"
  if [ "$mode" != 700 ]; then
    echo "$d (the fabric-gateway token mount) must be mode 0700 (it is $mode): chmod 700 $d" >&2; return 1
  fi
  if [ -L "$d/token" ] || [ ! -f "$d/token" ] || [ "$(deploy_stat u "$d/token")" != "$(id -u)" ] ||
     [ "$(deploy_stat a "$d/token")" != 600 ] || ! python3 -c 'import pathlib,sys; token = pathlib.Path(sys.argv[1]).read_text(encoding="ascii").strip(); sys.exit(not token or len(token) > 4096 or not token.isprintable())' "$d/token" 2>/dev/null; then
    echo "Provision a nonempty user-owned 0600 fabric gateway token at $d/token before deployment" >&2
    return 1
  fi
}
if [ "$CHECKPOINT_ONLY" != 1 ]; then check_fabric_token_dir || exit 1; fi

PREVIOUS_IMAGE="$(docker inspect -f '{{.Config.Image}}' herdr-cp-web 2>/dev/null || true)"
echo "currently running: ${PREVIOUS_IMAGE:-nothing}"
# What to roll back to: the commit recorded in the running image's receipt, deployed
# again with THAT commit's compose files. Only a commit whose compose.yaml carries
# `x-herdr-deploy-layout: 2` can run on this script's variables; anything older (or no
# receipt at all) gets no automatic rollback and a manual recipe instead.
PREV_COMMIT=""; PREV_SHA=""; PREV_TAG=""; PREV_COLLAB_HASH=""; ROLLBACK_NOTE=""
PREV_RECEIPT_TAG=""; VERIFIED_PREV_COMMIT=""
if [ -n "$PREVIOUS_IMAGE" ]; then
  # Protected rollback uses image IDs as Config.Image. Recover its logical tag
  # from the actual image buildstamp, cross-checked against the existing receipt.
  PREVIOUS_IDENTITY="$("$PY" "$STATE_HELPER" verified-previous "$STATE_DIR" "$PREVIOUS_IMAGE")" || exit 1
  read -r PREV_RECEIPT_TAG VERIFIED_PREV_COMMIT <<< "$PREVIOUS_IDENTITY"
fi
if [ -z "$PREVIOUS_IMAGE" ]; then
  ROLLBACK_NOTE="nothing was running (first deploy)"
elif ! [[ "$PREV_RECEIPT_TAG" =~ ^[0-9a-f]{12}$ ]] || [ ! -r "$STATE_DIR/$PREV_RECEIPT_TAG.json" ]; then
  ROLLBACK_NOTE="no deploy receipt for the running image $PREVIOUS_IMAGE"
else
  receipt_field() {
    "$PY" -c 'import json,sys; v=json.load(open(sys.argv[1])).get(sys.argv[2]); print(v if isinstance(v,str) else "")' \
      "$STATE_DIR/$PREV_RECEIPT_TAG.json" "$1" 2>/dev/null || true
  }
  CANDIDATE="$(receipt_field commit)"
  if [ "$CANDIDATE" != "$VERIFIED_PREV_COMMIT" ]; then
    echo "previous deployment receipt changed after image verification; refusing deployment" >&2
    exit 1
  fi
  PREV_COLLAB_HASH="$(receipt_field collab_slice_sha256)"
  # (no `git show | grep -q` under pipefail: grep's early exit would SIGPIPE git)
  PREV_COMPOSE=""
  if [[ "$CANDIDATE" =~ ^[0-9a-f]{40}$ ]]; then
    PREV_COMPOSE="$(git -C "$REPO" show "$CANDIDATE:deploy/control-plane/compose.yaml" 2>/dev/null || true)"
  fi
  if ! [[ "$CANDIDATE" =~ ^[0-9a-f]{40}$ ]] \
      || ! git -C "$REPO" cat-file -e "$CANDIDATE^{commit}" 2>/dev/null; then
    ROLLBACK_NOTE="the receipt of $PREVIOUS_IMAGE names no commit present in this repository"
  elif [[ "$PREV_COMPOSE" != *"x-herdr-deploy-layout: 2"* ]]; then
    ROLLBACK_NOTE="the running commit ${CANDIDATE:0:12} predates the current deploy layout (directory-mounted central fleet config, no relative bind mounts)"
    PREV_COMMIT_OLD="$CANDIDATE"
  else
    PREV_COMMIT="$CANDIDATE"; PREV_SHA="${CANDIDATE:0:12}"; PREV_TAG="$PREV_RECEIPT_TAG"
  fi
fi
if [ -n "$PREV_COMMIT" ]; then
  echo "automatic rollback target: $PREVIOUS_IMAGE (commit $PREV_SHA)"
else
  echo "no automatic rollback for this deploy: $ROLLBACK_NOTE"
  if [[ "$PREVIOUS_IMAGE" == sha256:* ]]; then
    echo "cannot validate a rollback target for the pinned running image; refusing deployment" >&2
    exit 1
  fi
fi

# Apply the ancestry guard to every verified previous commit, even old layouts
# lacking automatic rollback. Missing history cannot prove a safe forward roll.
# This guards only forward entry; rollback() always uses its protected snapshot.
if [ -n "$VERIFIED_PREV_COMMIT" ] && [ "$ALLOW_DIVERGENT" = 0 ] \
    && ! git -C "$REPO" merge-base --is-ancestor "$VERIFIED_PREV_COMMIT" "$FULL"; then
  echo "candidate $SHA does not descend from verified deployed commit $VERIFIED_PREV_COMMIT; refusing stale/divergent rollout before build or host changes. Use --allow-divergent only for an intentional manual rollback." >&2
  exit 1
fi

if [ -z "$HEALTH_URL" ]; then
  # The UI is published on HERDR_CP_WEB_BIND:HERDR_CP_WEB_PUBLIC_PORT.
  BIND="$(grep -E '^HERDR_CP_WEB_BIND=' "$ENV_FILE" | cut -d= -f2- | tr -d "'\"")"
  PORT="$(grep -E '^HERDR_CP_WEB_PUBLIC_PORT=' "$ENV_FILE" | cut -d= -f2- | tr -d "'\"")"
  case "$BIND" in *:*) BIND="[$BIND]" ;; esac   # IPv6 literal
  HEALTH_URL="http://${BIND:-127.0.0.1}:${PORT:-80}/api/v1/health?probe=1"
fi
HEALTH_TRIES="${HERDR_CP_HEALTH_TRIES:-900}"
HEALTH_INTERVAL="${HERDR_CP_HEALTH_INTERVAL:-2}"

COLLAB_HASH=""
if [ "$COLLAB" = 1 ]; then
  COLLAB_HASH="$(sha256sum "$NEW_COLLAB" | cut -d' ' -f1)"
  # collab-public runs as HERDR_COLLAB_CERT_UID and must be able to read its 0700 slice dir.
  WANT_UID="$(grep -E '^HERDR_COLLAB_CERT_UID=' "$ENV_FILE" | cut -d= -f2- | tr -d "'\"" || true)"
  WANT_UID="${WANT_UID:-1000}"
  HAVE_UID="$(deploy_stat u "$COLLAB_DIR" 2>/dev/null || id -u)"
  if [ "$HAVE_UID" != "$WANT_UID" ]; then
    echo "WARNING: $COLLAB_DIR is owned by uid $HAVE_UID but collab-public runs as uid $WANT_UID" \
         "(control_plane.compose.HERDR_COLLAB_CERT_UID); it will not be able to read its config." \
         "Fix: run deploy.sh as that user, or set HERDR_COLLAB_CERT_UID to $HAVE_UID." >&2
  fi
  # share-public runs as the same uid: it reads its slice and writes the events directory
  if [ "$SHARE" = 1 ] && [ "$(id -u)" != "$WANT_UID" ]; then
    echo "WARNING: share-public runs as uid $WANT_UID (control_plane.compose.HERDR_COLLAB_CERT_UID) but this deploy" \
         "creates $SHARE_DIR and $HERDR_SHARE_EVENTS_DIR as uid $(id -u); it will not be able to read or write them." >&2
  fi
  # collab-public runs as the same uid: it writes the outbox and reads the mirror (both created below as the deploying uid)
  if [ "$(id -u)" != "$WANT_UID" ]; then
    echo "WARNING: collab-public runs as uid $WANT_UID (control_plane.compose.HERDR_COLLAB_CERT_UID) but this deploy" \
         "creates $HERDR_COLLAB_MIRROR_DIR and $HERDR_COLLAB_OUTBOX_DIR as uid $(id -u); it will not be able to write the outbox." >&2
  fi
fi

deploy_lock_phase build

# A failed build exits here: no running service or installed profile changed.
memory_client_build || exit 1
docker build -q -f "$WORK/deploy/fabric-stack/Dockerfile" --build-arg "GIT_COMMIT=$SHA" \
  ${MEMORY_CLIENT_BUILD_ARGS[@]+"${MEMORY_CLIENT_BUILD_ARGS[@]}"} -t "herdr-engineering:$TAG" "$WORK" >/dev/null
# The jobs image is the same commit's scheduler and job scripts on top of the image just built.
if [ "$JOBS" = 1 ]; then
  docker build -q -f "$WORK/deploy/control-plane/jobs/Dockerfile" --build-arg "BASE_IMAGE=herdr-engineering:$TAG" \
    -t "herdr-jobs:$TAG" "$WORK" >/dev/null
fi
# The host's image comes from the same commit (only the standalone herdr_artifact_host package goes into it).
if [ "$ARTIFACT_HOST" = 1 ]; then
  docker build -q -f "$WORK/deploy/artifact-host/Dockerfile" --build-arg "GIT_COMMIT=$SHA" \
    -t "herdr-artifact-host:$TAG" "$WORK" >/dev/null
fi

# Use this checkout's helper, not the target commit's possibly older deploy tooling.
# The selected canonical source stays the forward mount. Snapshots live outside
# ENV_DIR so cleanup, logout and a failed rollout cannot destroy recovery inputs.
ATTEMPT="$("$PY" "$STATE_HELPER" prepare "$STATE_DIR" "$CENTRAL_REAL" "$FULL" \
  "$PREV_COMMIT" "$PREVIOUS_IMAGE" "$COLLAB" "$DASHBOARD")" || exit 1
if [ "$CENTRAL_HASH" != "$(sha256sum "$ATTEMPT/candidate/fleet-config.yaml" | cut -d' ' -f1)" ]; then
  "$PY" "$STATE_HELPER" outcome "$ATTEMPT" config_changed
  echo "canonical config changed during preparation; refusing to recreate services" >&2
  exit 1
fi
ROLLBACK_IMAGES=""
ABSENT="$("$PY" -c 'import json,sys; print(" ".join(json.load(open(sys.argv[1]))["previous"].get("absent", [])))' \
  "$ATTEMPT/metadata.json" 2>/dev/null || true)"
if [ -n "$ABSENT" ]; then
  echo "missing service containers (will be created by this deploy): $ABSENT"
fi

# The backup script to run: the candidate's if it knows --target (a rollback by an older ref does not), else the installed
# stable copy if it does, else none (empty): a legacy ref must stay deployable.
pick_backup_script() {
  local c
  for c in "$WORK/deploy/control-plane/memory-backup.sh" "$HOME/.local/share/herdr-engineering/memory-backup.sh"; do
    if [ -f "$c" ] && grep -q -- '--target' "$c"; then printf '%s\n' "$c"; return 0; fi
  done
  return 0
}
BACKUP_SCRIPT="$(pick_backup_script)"

# Prewarm with the TARGET image while the previous release still serves. Only the
# protected config snapshot is mounted: compose run would create the web service's
# missing host bind directories before prewarm succeeded. Share the live web's
# network namespace so its database names/routes work without starting any service.
# A first deploy has no live database/network; legacy targets lack this CLI.
if [ -n "$PREVIOUS_IMAGE" ] && grep -q '^def _cmd_cp_checkpoint(' "$WORK/herdr_engineering/cli.py"; then
  CHECKPOINT_REPLAY_ARGS=()
  if [ "$ALLOW_FULL_REPLAY" = 0 ]; then
    if ! grep -Fq '"--require-checkpoint"' "$WORK/herdr_engineering/cli.py"; then
      "$PY" "$STATE_HELPER" outcome "$ATTEMPT" schema_rebuild_required
      echo "schema_rebuild_required: this older target cannot verify checkpoint compatibility; pass --allow-full-replay to deploy it explicitly" >&2
      exit 1
    fi
    CHECKPOINT_REPLAY_ARGS+=(--require-checkpoint)
  fi
  CANDIDATE_IMAGE_ID="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["candidate"]["image_id"])' "$ATTEMPT/metadata.json")"
  PREWARM_LOG="$ATTEMPT/checkpoint-prewarm.log"
  (umask 077; : > "$PREWARM_LOG")
  chmod 600 "$PREWARM_LOG"
  CP_BACKUP_FILE=""
  if [ -z "$BACKUP_SCRIPT" ]; then
    echo "WARNING: neither this ref nor the installed copy of memory-backup.sh supports --target; no pre-migration dump could be taken for this legacy ref, continuing without one" >&2
  else
    deploy_lock_phase predeploy-backup
    # The prewarm applies the candidate's migrations to the live database BEFORE the rollback point, and a rollback returns the
    # image, not the schema: take a verified dump first (database only, newest five kept apart from the daily series), as the
    # artifact host does in backup_ah_database. No dump, no migration.
    echo "dumping the control-plane database before the migration"
    if ! CP_BACKUP_OUT="$("$BACKUP_SCRIPT" backup --target control-plane \
        --prefix predeploy-controlplane --keep 5 --no-objects 2>&1)"; then
      "$PY" "$STATE_HELPER" outcome "$ATTEMPT" backup_failed
      echo "the control-plane database backup before the migration failed; nothing was migrated: $CP_BACKUP_OUT" >&2
      exit 1
    fi
  fi
  deploy_lock_phase checkpoint-prewarm
  if [ -n "$BACKUP_SCRIPT" ]; then
    CP_BACKUP_FILE="$(printf '%s\n' "$CP_BACKUP_OUT" | sed -n 's/.*"path":"\([^"]*\)".*/\1/p' | head -n 1)"
    echo "pre-migration dump: $CP_BACKUP_FILE"
  fi
  echo "prewarming target projection checkpoint before host or service changes"
  if [ "$PAUSE_WORKER" = 1 ]; then
    if [ "$(docker inspect -f '{{.State.Running}}' herdr-cp-worker 2>/dev/null || true)" = true ]; then
      echo "pausing herdr-cp-worker for the prewarm (restarted right after, even on failure)"
      WORKER_PAUSED=1
      if ! docker stop -t 60 herdr-cp-worker >/dev/null 2>&1; then
        echo "could not stop herdr-cp-worker; no host files or services changed" >&2
        resume_worker
        exit 1
      fi
    else
      echo "herdr-cp-worker is not running; nothing to pause"
    fi
  fi
  # The prewarm runs in the background and is waited on by polling: bash defers a trap or SIGTERM while it waits on a
  # foreground child, so a plain `timeout docker run` cannot stop a runaway container. --init reaps it (a container
  # without an init left a zombie that `docker stop` could not clear) and --memory makes the kernel stop it at a ceiling
  # instead of letting it take the host. Either limit fails into the prewarm_failed path below.
  PREWARM_NAME="herdr-cp-prewarm-$(basename "$ATTEMPT")"
  PREWARM_TIMED_OUT=0
  # No --rm: the exit state is read below (was it the memory limit?) before the container is removed.
  docker run --init --name "$PREWARM_NAME" \
      --memory "$CHECKPOINT_MEMORY" --memory-swap "$CHECKPOINT_MEMORY" \
      --network container:herdr-cp-web \
      --mount "type=bind,src=$ATTEMPT/candidate,dst=/etc/herdr/fleet,readonly" \
      --entrypoint herdr-eng "$CANDIDATE_IMAGE_ID" \
      control-plane checkpoint --fleet-config "$MOUNT_TARGET" \
      --migrations /app/control-plane/migrations \
      --lock-wait "$CHECKPOINT_LOCK_WAIT" ${CHECKPOINT_REPLAY_ARGS[@]+"${CHECKPOINT_REPLAY_ARGS[@]}"} >"$PREWARM_LOG" 2>&1 &
  PREWARM_PID=$!
  PREWARM_DEADLINE=$((SECONDS + CHECKPOINT_TIMEOUT))
  while kill -0 "$PREWARM_PID" 2>/dev/null; do
    if [ "$SECONDS" -ge "$PREWARM_DEADLINE" ]; then
      PREWARM_TIMED_OUT=1
      echo "checkpoint prewarm exceeded --checkpoint-timeout ${CHECKPOINT_TIMEOUT}s; killing $PREWARM_NAME" | tee -a "$PREWARM_LOG" >&2
      docker kill "$PREWARM_NAME" >/dev/null 2>&1 || true
      kill "$PREWARM_PID" 2>/dev/null || true
      break
    fi
    sleep 1
  done
  PREWARM_RC=0
  wait "$PREWARM_PID" || PREWARM_RC=$?
  PREWARM_OOM=$(docker inspect --format '{{.State.OOMKilled}}' "$PREWARM_NAME" 2>/dev/null || true)
  # A prewarm that failed must not keep migrating after the lock is released (a stuck client can exit early), so kill it
  # by name; "no such container" is the usual answer and not an error.
  [ "$PREWARM_RC" = 0 ] && [ "$PREWARM_TIMED_OUT" = 0 ] || docker kill "$PREWARM_NAME" >/dev/null 2>&1 || true
  docker rm -f "$PREWARM_NAME" >/dev/null 2>&1 || true
  PREWARM_NAME=
  PREWARM_PID=
  if [ "$PREWARM_TIMED_OUT" = 1 ] || [ "$PREWARM_RC" != 0 ]; then
    resume_worker
    if grep -q '"reason": "schema_rebuild_required"' "$PREWARM_LOG"; then
      "$PY" "$STATE_HELPER" outcome "$ATTEMPT" schema_rebuild_required
      echo "schema_rebuild_required: build a compatible checkpoint before deploying, or explicitly pass --allow-full-replay" >&2
    else
      "$PY" "$STATE_HELPER" outcome "$ATTEMPT" prewarm_failed
    fi
    [ "$PREWARM_TIMED_OUT" = 0 ] || echo "the prewarm was stopped at the ${CHECKPOINT_TIMEOUT}s wall-clock limit (--checkpoint-timeout; memory limit ${CHECKPOINT_MEMORY}, --checkpoint-memory)" >&2
    if [ "$PREWARM_TIMED_OUT" = 0 ] && { [ "$PREWARM_OOM" = true ] || { [ "$PREWARM_RC" = 137 ] && [ "$PREWARM_OOM" != false ]; }; }; then
      if [ "$PREWARM_OOM" = true ]; then
        echo "the prewarm was killed for exceeding its memory limit of ${CHECKPOINT_MEMORY} (docker reports OOMKilled); raise it with --checkpoint-memory" >&2
      else
        echo "the prewarm exited 137 (killed), most likely for exceeding its memory limit of ${CHECKPOINT_MEMORY}; docker did not report OOMKilled, so this is inferred from the exit status. Raise it with --checkpoint-memory" >&2
      fi
    fi
    echo "target projection checkpoint prewarm failed. Host files and services were not changed, but the prewarm applies migrations to the live database, so the database schema may have changed." >&2
    echo "pre-migration dump: ${CP_BACKUP_FILE:-none taken (legacy ref)} (restore: docs/operations/control-plane-backup-restore.md). Reason and output saved in private log: $PREWARM_LOG" >&2
    exit 1
  fi
  resume_worker
  echo "projection checkpoint prewarm succeeded; metrics saved in private log: $PREWARM_LOG"
  if [ "$CHECKPOINT_ONLY" = 1 ]; then
    "$PY" "$STATE_HELPER" outcome "$ATTEMPT" checkpoint_ready
    echo "checkpoint_ready: candidate checkpoint is available in PostgreSQL"
    exit 0
  fi
else
  if [ "$CHECKPOINT_ONLY" = 1 ]; then
    "$PY" "$STATE_HELPER" outcome "$ATTEMPT" prewarm_failed
    echo "--checkpoint-only requires a running control plane and a target with checkpoint support" >&2
    exit 1
  fi
  echo "projection checkpoint prewarm skipped (first deploy or target predates checkpoint CLI)"
fi

# Keep the timer-driven collab-sync out of this deploy: take the SAME lock its once()
# takes and hold it (released by the kernel on any exit) across every host and
# container change below, rollback included.
if [ "$COLLAB" = 1 ]; then
  COLLAB_LOCK="${HERDR_COLLAB_SYNC_DIR}.lock"
  mkdir -p "$(dirname "$COLLAB_LOCK")"
  exec {COLLAB_LOCK_FD}>>"$COLLAB_LOCK"
  if ! flock -w "$COLLAB_LOCK_WAIT" "$COLLAB_LOCK_FD"; then
    "$PY" "$STATE_HELPER" outcome "$ATTEMPT" collab_sync_busy
    echo "collab-sync is still running after ${COLLAB_LOCK_WAIT}s (lock $COLLAB_LOCK); nothing was changed. Retry, or raise --collab-lock-wait" >&2
    exit 1
  fi
  echo "holding the collab-sync lock ($COLLAB_LOCK) until this deploy exits"
fi
# the GitHub App key mount source must exist (empty is fine: github.app then fails closed)
if [ ! -e "$GITHUB_APP_DIR" ]; then
  mkdir -p "$(dirname "$GITHUB_APP_DIR")" && mkdir -m 700 "$GITHUB_APP_DIR"
fi
check_github_app_dir || exit 1
if [ ! -e "$APPS_DIR" ]; then
  mkdir -p "$(dirname "$APPS_DIR")" && mkdir -m 700 "$APPS_DIR"
fi
check_apps_dir || exit 1
if [ ! -e "$PIPELINES_DIR" ]; then
  mkdir -p "$(dirname "$PIPELINES_DIR")" && mkdir -m 755 "$PIPELINES_DIR"
fi
check_pipelines_dir || exit 1
# Recheck immediately before changing service mounts.
check_fabric_token_dir || exit 1

# The fabric-gateway bind-mounts this at /fabric-local (host-local route files). Create it as the deploying user
# first: otherwise docker creates it root-owned and `scripts/fabric-stack.sh memory-route enable` cannot write to it.
FABRIC_LOCAL_DIR="$HOME/.config/herdr-engineering/fabric"
check_fabric_local_dir() {
  local d="$FABRIC_LOCAL_DIR"
  if [ -L "$d" ] || { [ -e "$d" ] && [ ! -d "$d" ]; }; then
    echo "$d must be a real directory (not a symlink or a file)" >&2; return 1
  fi
  if [ -d "$d" ] && [ "$(deploy_stat u "$d")" != "$(id -u)" ]; then
    echo "$d must be owned by the deploying user (uid $(id -u)); fix with: sudo chown $(id -un) $d" >&2; return 1
  fi
}
check_fabric_local_dir || exit 1
mkdir -p "$FABRIC_LOCAL_DIR" || { echo "cannot create $FABRIC_LOCAL_DIR" >&2; exit 1; }

# ---- host files this deploy may change, backed up so every failure path restores them
BACKUP_DIR="$ENV_DIR/backup"; mkdir -p "$BACKUP_DIR"
BACKED_UP=()
backup_file() {   # <path>: remember its content (or that it did not exist)
  local key; key="$(printf '%s' "$1" | sha256sum | cut -c1-16)"
  if [ -e "$1" ]; then cp -p "$1" "$BACKUP_DIR/$key"; else : > "$BACKUP_DIR/$key.absent"; fi
  BACKED_UP+=("$1")
}
SYNC_STABLE="$HOME/.local/share/herdr-engineering/collab-sync.sh"
UNIT_DIR="$HOME/.config/systemd/user"
SYNC_UNITS=(herdr-collab-sync.service herdr-collab-sync.timer herdr-collab-cert-renew.service herdr-collab-cert-renew.timer)
backup_file "$LLM_DIR/llm-config.json"
PIPELINES_SYNC="$WORK/deploy/control-plane/pipelines-sync.sh"
if [ -f "$PIPELINES_SYNC" ]; then   # the pipelines-sync script, its validator copy and units
  for f in "$HOME/.local/share/herdr-engineering/pipelines-sync.sh" \
      "$HOME/.local/share/herdr-engineering/pipelines-validator/deployment_definitions.py" \
      "$UNIT_DIR/herdr-pipelines-sync.service" "$UNIT_DIR/herdr-pipelines-sync.timer"; do backup_file "$f"; done
fi
if [ "$COLLAB" = 1 ]; then
  backup_file "$COLLAB_CONFIG"
  backup_file "$HERDR_COLLAB_EDGE_CONF"
  backup_file "$SYNC_STABLE"
  backup_file "$HOME/.config/herdr-engineering/collab-jobs/jobs.env"
  for u in ${SYNC_UNITS[@]+"${SYNC_UNITS[@]}"}; do backup_file "$UNIT_DIR/$u"; done
fi
if [ "$SHARE" = 1 ]; then backup_file "$SHARE_CONFIG"; fi
if [ "$ARTIFACT_HOST" = 1 ]; then for f in ${AH_FILES[@]+"${AH_FILES[@]}"}; do backup_file "$AH_DIR/$f"; done; fi

# restore_host_state: every backed-up file back to its pre-deploy content. nginx.conf in
# place (same inode, then the edge reloads); the collab-sync units reload in systemd.
restore_host_state() {
  local f key rc=0
  for f in ${BACKED_UP[@]+"${BACKED_UP[@]}"}; do
    key="$(printf '%s' "$f" | sha256sum | cut -c1-16)"
    if [ -e "$BACKUP_DIR/$key.absent" ]; then
      rm -f "$f" || rc=1
    elif [ "$f" = "${HERDR_COLLAB_EDGE_CONF:-}" ]; then
      write_edge_conf "$BACKUP_DIR/$key" || rc=1
    else
      cp -p "$BACKUP_DIR/$key" "$f.restore.tmp" && mv -f "$f.restore.tmp" "$f" || rc=1
    fi
  done
  if [ "$COLLAB" = 1 ]; then reload_edge_if_changed || rc=1; fi
  if [ "$COLLAB" = 1 ] || [ -f "$PIPELINES_SYNC" ]; then systemctl --user daemon-reload >/dev/null 2>&1 || true; fi
  return "$rc"
}

install_private() {   # <src> <dest>: 0600 file in a 0700 dir, atomic
  mkdir -p "$(dirname "$2")" && chmod 700 "$(dirname "$2")" \
    && install -m 0600 "$1" "$2.install.tmp" && mv -f "$2.install.tmp" "$2"
}

memory_client_snapshot || exit 1
web_egress_snapshot || exit 1

# compose_run <worktree> <env file> <image tag> <commit> <compose args...>: that
# worktree's compose files with the given env file and this deploy's paths. Rollback
# passes the previous commit's worktree and an env file rendered by ITS code.
compose_run() {
  local tree="$1" envf="$2" tag="$3" commit="$4"; shift 4
  local files=(-f "$tree/deploy/control-plane/compose.yaml")
  if [ "$COLLAB" = 1 ]; then files+=(-f "$tree/deploy/control-plane/compose.collab.yaml"); fi
  if [ "$FABRIC" = 1 ] && [ -f "$tree/deploy/control-plane/compose.collab-fabric.yaml" ]; then
    files+=(-f "$tree/deploy/control-plane/compose.collab-fabric.yaml")
  fi
  if [ "$ARTIFACT_HOST" = 1 ] && [ -f "$tree/deploy/control-plane/compose.artifact-host.yaml" ]; then
    files+=(-f "$tree/deploy/control-plane/compose.artifact-host.yaml")
  fi
  if [ "$JOBS" = 1 ] && [ -f "$tree/deploy/control-plane/compose.jobs.yaml" ]; then
    files+=(-f "$tree/deploy/control-plane/compose.jobs.yaml")
  fi
  if [ "$WEB_EGRESS_COMPOSE_ENABLED" = 1 ]; then files+=(-f "$WEB_EGRESS_OVERLAY"); fi
  if [ -n "$ROLLBACK_IMAGES" ]; then files+=(-f "$ROLLBACK_IMAGES"); fi
  # TRANSITION: a rollback to the release BEFORE the apps mount builds that release's compose.yaml, which still
  # requires HERDR_CP_GOOGLE_DIR (mounted at /etc/herdr/google:ro). Docker would create a missing bind source as
  # root, so point it at $APPS_DIR (exists, read-only, harmless). Remove after the next release.
  HERDR_CP_WEB_EGRESS_CIDR="$MEMORY_PRIVATE_EGRESS_CIDR" HERDR_CP_WEB_EGRESS_GENERATION="$WEB_EGRESS_GENERATION" \
  HERDR_CP_FLEET_DIR="$FLEET_DIR" HERDR_LLM_SLICE_DIR="$LLM_DIR" \
    HERDR_CP_GITHUB_APP_DIR="$GITHUB_APP_DIR" HERDR_CP_APPS_DIR="$APPS_DIR" HERDR_CP_GOOGLE_DIR="$APPS_DIR" HERDR_CP_PIPELINES_DIR="$PIPELINES_DIR" HERDR_CP_IMAGE_TAG="$tag" HERDR_CP_GIT_COMMIT="$commit" \
    docker compose --env-file "$envf" -p "$PROJECT" ${files[@]+"${files[@]}"} "$@"
}

# wait_removals: until no service container is mid-removal (gone or any other state
# is fine: compose creates a missing one). Bounded; true when nothing is removing.
REMOVAL_POLLS=60
wait_removals() {
  local i svc st busy
  for i in $(seq 1 "$REMOVAL_POLLS"); do
    busy=""
    for svc in ${APP_SERVICES[@]+"${APP_SERVICES[@]}"} ${EDGE_SERVICE[@]+"${EDGE_SERVICE[@]}"} ${SHARE_SERVICE[@]+"${SHARE_SERVICE[@]}"}; do
      st="$(docker inspect -f '{{.State.Status}}' "$(container_of "$svc")" 2>/dev/null || echo missing)"
      [ "${st%% *}" != removing ] || busy="$busy $svc"
    done
    [ -n "$busy" ] || return 0
    [ "$i" = "$REMOVAL_POLLS" ] || sleep "$HEALTH_INTERVAL"
  done
  echo "still being removed:$busy" >&2
  return 1
}

# compose_up_retry <compose_run args...>: a recreate racing an earlier removal of the
# same container fails with "removal of container ... is already in progress". Wait for
# that removal and retry, a bounded number of times; every other failure returns as is.
REMOVAL_RETRIES=3
compose_up_retry() {
  local attempt rc err="$ENV_DIR/compose-up.err"
  for attempt in $(seq 0 "$REMOVAL_RETRIES"); do
    rc=0
    compose_run "$@" 2>"$err" || rc=$?
    cat "$err" >&2
    [ "$rc" != 0 ] || return 0
    grep -qE 'removal of container .* is already in progress' "$err" || return "$rc"
    [ "$attempt" != "$REMOVAL_RETRIES" ] || break
    echo "a container removal is still in progress; waiting for it, then retrying ($((attempt + 1))/$REMOVAL_RETRIES)" >&2
    wait_removals || return "$rc"
  done
  return "$rc"
}

compose_up() {   # <worktree> <env file> <tag> <commit>
  compose_up_retry "$1" "$2" "$3" "$4" up -d --no-deps --no-build ${APP_SERVICES[@]+"${APP_SERVICES[@]}"} ${EDGE_SERVICE[@]+"${EDGE_SERVICE[@]}"}
}

healthy_commit() {
  local want="$1" i body
  for i in $(seq 1 "$HEALTH_TRIES"); do
    body="$(curl -fsS -m 5 "$HEALTH_URL" 2>/dev/null || true)"
    if printf '%s' "$body" | "$PY" -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get('status')=='ok' and str(d.get('commit','')).startswith(sys.argv[1]) else 1)" "$want" 2>/dev/null; then
      return 0
    fi
    [ "$i" = "$HEALTH_TRIES" ] || sleep "$HEALTH_INTERVAL"
  done
  return 1
}

# services_settled: EVERY recreated container is running, not restarting, not unhealthy,
# and its restart count did not move between two consecutive samples (a crash loop
# fails the deploy even when the web answers health).
container_of() {
  case "$1" in
    dashboard-proxy) echo herdr-cp-dashboard-proxy ;;
    control-plane-web) echo herdr-cp-web ;; control-plane-worker) echo herdr-cp-worker ;;
    llm-proxy) echo herdr-llm-proxy ;; fabric-gateway) echo herdr-fabric-gateway ;; collab-public) echo herdr-collab-public ;;
    collab-edge) echo herdr-collab-edge ;; fabric-whois) echo herdr-collab-fabric-whois ;; share-public) echo herdr-share-public ;; *) echo "$1" ;;
  esac
}
services_settled() {
  local i svc name st status restarting count health ok counts prev="" bad
  for i in $(seq 1 "$HEALTH_TRIES"); do
    ok=1; counts=""; bad=""
    for svc in ${APP_SERVICES[@]+"${APP_SERVICES[@]}"} ${EDGE_SERVICE[@]+"${EDGE_SERVICE[@]}"} ${SHARE_SERVICE[@]+"${SHARE_SERVICE[@]}"}; do
      name="$(container_of "$svc")"
      st="$(docker inspect -f '{{.State.Status}} {{.State.Restarting}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null || echo "missing false 0 none")"
      read -r status restarting count health <<< "$st"
      counts="$counts $name=$count"
      if [ "$status" != running ] || [ "$restarting" = true ] \
          || [ "$health" = unhealthy ] || [ "$health" = starting ]; then
        [ "$health" = none ] && health=""
        ok=0; bad="$bad $svc($status${health:+/$health})"
      fi
    done
    if [ "$ok" = 1 ] && [ "$counts" = "$prev" ]; then return 0; fi
    if [ "$ok" = 1 ]; then prev="$counts"; else prev=""; fi
    [ "$i" = "$HEALTH_TRIES" ] || sleep "$HEALTH_INTERVAL"
  done
  echo "not settled:${bad:- restart count still rising}" >&2
  return 1
}

verify() {   # <commit>: the web reports it AND every recreated service is up
  healthy_commit "$1" && services_settled
}

stop_share_public() {   # never fatal; plain docker, so it works whichever compose files define the service
  if docker inspect herdr-share-public >/dev/null 2>&1; then
    docker stop herdr-share-public >/dev/null 2>&1 \
      || echo "WARNING: could not stop herdr-share-public (the edge conf in place does not route /s/)" >&2
  fi
}

# install_artifact_host_files: the rendered directory into place. Compose ignores secret uid/gid/mode, so the container
# users read the host files with their own mode: the secrets are 0644 inside a 0700 directory (that is what keeps other
# host users out), and roles.sql, which only this script reads, is 0600.
install_artifact_host_files() {
  mkdir -p "$AH_DIR" && chmod 700 "$AH_DIR" || return 1
  local f mode
  for f in ${AH_FILES[@]+"${AH_FILES[@]}"}; do
    mode=0644; [ "$f" != roles.sql ] || mode=0600
    install -m "$mode" "$NEW_AH/$f" "$AH_DIR/$f.install.tmp" && mv -f "$AH_DIR/$f.install.tmp" "$AH_DIR/$f" || return 1
  done
}

# apply_ah_roles <worktree> <tag>: roles.sql as the bootstrap admin over the database container's local socket (idempotent;
# creates the three non-superuser roles and their grants, and moves the passwords with the fleet db_password).
apply_ah_roles() {
  ah_run "$1" "$2" exec -T artifact-host-db psql -U artifact_admin -d artifact_host -X -q -v ON_ERROR_STOP=1 -f - \
    < "$AH_DIR/roles.sql" >/dev/null
}

# backup_ah_database: a custom-format pg_dump kept next to the config (0700 dir, 0600 file), the newest five. Taken AFTER the
# roles exist and BEFORE migrate, so a failed or regretted migration has something to go back to.
backup_ah_database() {
  local dir="$AH_DIR/backups" f
  mkdir -p "$dir" && chmod 700 "$dir" || return 1
  AH_BACKUP_FILE="$dir/pre-$TAG-$(date -u +%Y%m%dT%H%M%SZ).dump"
  ( umask 077; ah_compose exec -T artifact-host-db pg_dump -U artifact_admin -d artifact_host -Fc > "$AH_BACKUP_FILE" ) || {
    rm -f "$AH_BACKUP_FILE"; echo "the database backup before the migration failed; nothing was migrated" >&2; return 1; }
  # shellcheck disable=SC2012
  ls -1t "$dir"/pre-*.dump 2>/dev/null | tail -n +6 | while read -r old; do rm -f "$old"; done
  return 0
}

# ah_schema_count: how many migrations the host database has applied ("" before the first migration has created the table).
ah_schema_count() {
  ah_compose exec -T artifact-host-db psql -U artifact_admin -d artifact_host -X -A -t \
    -c "SELECT count(*) FROM schema_migrations" 2>/dev/null | tr -d '[:space:]' || true
}

# artifact_host_up: database first (never force-recreated: its data directory is not touched by a routine deploy), then the
# roles, a backup, the schema (as the owner role), and last the three services recreated (they read their slice at startup)
# and waited on until healthy. Runs BEFORE the control plane's compose up, which attaches control-plane-web and the edge to
# the networks created here.
artifact_host_up() {
  local before after
  ah_compose up -d --no-build --wait --wait-timeout 120 artifact-host-db >/dev/null || return 1
  apply_ah_roles "$WORK" "$TAG" || return 1
  before="$(ah_schema_count)"
  backup_ah_database || return 1
  # AH_MIGRATED means the SCHEMA may differ from what the previous release's code expects. Roles alone are not that
  # (a rollback re-applies the previous roles.sql), so it is set when the migration failed (it may have applied some of
  # its steps) or when the applied-migrations count changed, and not on a deploy that migrated nothing.
  ah_compose run --rm artifact-host-migrate >/dev/null || { AH_MIGRATED=1; return 1; }
  after="$(ah_schema_count)"
  # an unreadable count after a successful migrate is "moved", never "unchanged": empty == empty must not read as safe
  case "$after" in ''|*[!0-9]*) AH_MIGRATED=1 ;; esac
  [ "$before" = "$after" ] || AH_MIGRATED=1
  ah_compose up -d --no-build --no-deps --force-recreate --wait --wait-timeout 180 \
    artifact-host-public artifact-host-internal artifact-host-relay >/dev/null || return 1
}

stop_artifact_host() {   # never fatal: the host is disabled, so a project a previous deploy started has no job (data stays)
  local ids
  ids="$(docker ps -q --filter "label=com.docker.compose.project=$AH_PROJECT" 2>/dev/null || true)"
  [ -z "$ids" ] || docker stop $ids >/dev/null 2>&1 \
    || echo "WARNING: could not stop the artifact host project $AH_PROJECT (control_plane.artifact_host.enabled is false)" >&2
}

stop_fabric_whois() {   # never fatal: the listener is not configured, so the sidecar a previous deploy started has no job
  if docker inspect herdr-collab-fabric-whois >/dev/null 2>&1; then
    docker stop herdr-collab-fabric-whois >/dev/null 2>&1 \
      || echo "WARNING: could not stop herdr-collab-fabric-whois (fabric_trust.listen_* is not configured)" >&2
  fi
}

forward() {
  deploy_lock_phase forward || return 1
  HOST_MUTATED=1
  web_egress_before forward || return 1
  install_private "$NEW_LLM" "$LLM_DIR/llm-config.json" || return 1
  check_enrollment_dir || return 1
  [ -d "$ENROLLMENT_DIR" ] || mkdir -p -m 700 "$ENROLLMENT_DIR" || return 1
  # mount sources of web/worker (and share-public): created here, after the build, never before
  mkdir -p "$HERDR_SHARES_DIR" "$HERDR_SHARE_EVENTS_DIR" && chmod 755 "$HERDR_SHARES_DIR" "$HERDR_SHARE_EVENTS_DIR" \
    || return 1
  # collaborator bridge directories: ALWAYS (the worker mounts them whether or not the bridge is enabled). Mirror and
  # outbox are the deploying uid's, 0755 (the root worker writes them regardless); the spool is worker-private, 0700.
  mkdir -p "$HERDR_COLLAB_MIRROR_DIR" "$HERDR_COLLAB_OUTBOX_DIR" "$HERDR_COLLAB_SPOOL_DIR" \
    && chmod 755 "$HERDR_COLLAB_MIRROR_DIR" "$HERDR_COLLAB_OUTBOX_DIR" && chmod 700 "$HERDR_COLLAB_SPOOL_DIR" \
    || return 1
  # herdr-jobs bind mounts: created here as the deploying user (docker would create a missing source as root, and the
  # backup scripts refuse a directory that is not theirs). The backup directories are private; state is only read.
  if [ "$JOBS" = 1 ]; then
    mkdir -p "$HOME/.local/share/herdr-engineering/state" "$HOME/.local/share/herdr-engineering/backups/control-plane" \
        "$HOME/.local/share/herdr-memory/backups" \
      && chmod 700 "$HOME/.local/share/herdr-engineering/backups/control-plane" "$HOME/.local/share/herdr-memory/backups" \
      || return 1
    # the certificate, collab and pipelines jobs' directories (private: they hold keys and certificates)
    local cfg="$HOME/.config/herdr-engineering" shr="$HOME/.local/share/herdr-engineering" d
    for d in "$cfg/acme" "$cfg/ca" "$cfg/tailnet-cert" "$cfg/collab" "$cfg/collab-jobs" "$shr/collab-acme"; do
      [ -d "$d" ] || mkdir -p -m 700 "$d" || return 1
    done
    for d in "$shr/pipelines-work" "$shr/inferweave-pipelines.git"; do mkdir -p "$d" || return 1; done
    # the container CI report relay's OWN checkpoint directory (private; the relay refuses one that is not 0700 and owned). Not the
    # host timer's ~/.local/state/herdr-ci-report-relay: the two never share checkpoints, and a report both post is idempotent
    # (the control plane returns the original receipt for a report_id it already holds)
    mkdir -p "$HOME/.local/state/herdr-jobs/ci-report-relay" && chmod 700 "$HOME/.local/state/herdr-jobs" "$HOME/.local/state/herdr-jobs/ci-report-relay" || return 1
    # first deploy only: seed it with a COPY of the host relay's checkpoints, so the container does not re-post every report on Hive
    if [ -z "$(ls -A "$HOME/.local/state/herdr-jobs/ci-report-relay")" ] && [ -d "$HOME/.local/state/herdr-ci-report-relay" ]; then
      # only the checkpoint file the relay reads (checkpoint.json), not its temp files; -p keeps owner and mode (0600, which it demands)
      { [ ! -e "$HOME/.local/state/herdr-ci-report-relay/checkpoint.json" ] \
        || cp -p "$HOME/.local/state/herdr-ci-report-relay/checkpoint.json" "$HOME/.local/state/herdr-jobs/ci-report-relay/checkpoint.json"; } \
        || echo "WARNING: could not seed the container relay's checkpoints; its first run re-posts reports the control plane already holds (harmless)" >&2
    fi
    # the invite provisioner's ledger directory (mounted read-write: the container's root is read-only)
    [ -d "$shr/collab-provision" ] || mkdir -p -m 700 "$shr/collab-provision" || return 1
    # collab off: no job reads a stale jobs.env (collab-sync-job.sh skips without one, instead of failing every minute)
    [ "$COLLAB" = 1 ] || rm -f "$cfg/collab-jobs/jobs.env" || return 1
    for d in ${JOBS_PH_DIRS[@]+"${JOBS_PH_DIRS[@]}"}; do mkdir -p "$d" || return 1; done
    for d in ${JOBS_PH_FILES[@]+"${JOBS_PH_FILES[@]}"}; do mkdir -p "$(dirname "$d")" && : >> "$d" || return 1; done
  fi
  if [ "$SHARE" = 1 ]; then install_private "$NEW_SHARE" "$SHARE_CONFIG" || return 1; fi
  if [ "$ARTIFACT_HOST" = 1 ]; then install_artifact_host_files || return 1; fi
  # the deploy/pipelines refresh timer; its first run is the timer's (a fetch never fails a deploy)
  if [ -f "$PIPELINES_SYNC" ]; then
    local pj=()   # the jobs container runs the sync: install writes the fallback unit and the stable copies but no timer (an older candidate's script lacks the flag)
    if [ "$JOBS" = 1 ] && grep -q -- '--jobs-container' "$PIPELINES_SYNC"; then pj=(--jobs-container); fi
    "$PIPELINES_SYNC" install --dir "$PIPELINES_DIR" ${pj[@]+"${pj[@]}"} || return 1
  fi
  if [ "$COLLAB" = 1 ]; then
    install_private "$NEW_COLLAB" "$COLLAB_CONFIG" || return 1
    mkdir -p "$HERDR_COLLAB_DATA_DIR" && chmod 700 "$HERDR_COLLAB_DATA_DIR" || return 1
    # The access registry directory: collab-public (the deploying uid, like the data dir) writes access.json here and
    # reads requests/<door>/; the lab doors only read it. Created before any container mounts it (docker would make
    # it root-owned, which collab-public could not write).
    mkdir -p "$HERDR_ACCESS_DIR/requests/lab-cp" "$HERDR_ACCESS_DIR/requests/lab-host" \
      && chmod 755 "$HERDR_ACCESS_DIR" \
      && chmod 750 "$HERDR_ACCESS_DIR/requests" "$HERDR_ACCESS_DIR/requests/lab-cp" || return 1   # emails: owner and group only
    # Each lab door WRITES only its own spool directory (its /access-requests mount; /access stays read-only for both),
    # and collab-public (uid $WANT_UID = HERDR_COLLAB_CERT_UID) READS and DELETES the handled files in both:
    #   requests/lab-cp   share-public runs as that same uid: plain 750, owned by it, no shared group needed;
    #   requests/lab-host artifact-host-public runs as uid 10001 (the image's USER and the compose `user:`), a different
    #     uid: the directory is shared by GROUP (setgid 2770, owner $WANT_UID = collab-public, group HERDR_ACCESS_GID),
    #     and compose gives artifact-host-public that gid through group_add. Never sticky: collab-public must be able
    #     to delete files the door created.
    if [ "$(id -u)" = 0 ]; then
      HERDR_ACCESS_GID=10001
      # collab-public (uid $WANT_UID) writes access.json in the top directory, so it must own it (a root-owned 0755
      # directory would refuse the write); the lab doors only read it.
      chown "$WANT_UID:$WANT_UID" "$HERDR_ACCESS_DIR" "$HERDR_ACCESS_DIR/requests" "$HERDR_ACCESS_DIR/requests/lab-cp" || return 1
      chown "$WANT_UID:$HERDR_ACCESS_GID" "$HERDR_ACCESS_DIR/requests/lab-host" || return 1
    else
      HERDR_ACCESS_GID="$(id -g)"      # a group this user may chgrp to (its own); the door joins it via group_add
      chgrp "$HERDR_ACCESS_GID" "$HERDR_ACCESS_DIR/requests/lab-host" || return 1   # explicit, not inherited from the parent
      if [ "$WANT_UID" != "$(id -u)" ]; then
        echo "WARNING: collab-public and share-public run as uid $WANT_UID but the requests directories are owned by uid" \
             "$(id -u); approval requests cannot be recorded or cleared (an unapproved lab recipient still gets awaiting_approval)." >&2
      fi
    fi
    export HERDR_ACCESS_GID
    chmod 2770 "$HERDR_ACCESS_DIR/requests/lab-host" || return 1
    if [ "$FABRIC" = 1 ]; then   # the sidecar's socket directory: created before any container mounts it (collab-public, control-plane-web)
      mkdir -p "$HERDR_COLLAB_FABRIC_WHOIS_DIR" && chmod 700 "$HERDR_COLLAB_FABRIC_WHOIS_DIR" || return 1
    fi
    # keys + membership files, the edge certificate, the 1-minute timer and the cert renew
    # timer (pool, group and the invite provisioner's operator come from the slice; the
    # provisioner reads collab-public's log in the data dir it mounts). Runs BEFORE the new nginx.conf lands, so
    # a reload it triggers (changed certificate) still uses the running conf.
    # This deploy holds the sync lock, so the refresh it runs must be told so (an older
    # candidate's collab-sync.sh lacks the flag: its refresh skips, the timer catches up).
    local held=()
    if grep -q -- '--lock-held' "$WORK/deploy/control-plane/collab-sync.sh"; then held=(--lock-held)
    else echo "WARNING: this commit's collab-sync.sh cannot run under the deploy's lock; its refresh is left to the timer" >&2; fi
    # Shares enabled: the edge serves the share host with this same certificate, so refuse one that does not
    # name it (checked by collab-sync before it copies, and once more on the staged copy).
    local share_host=()
    if [ "$ARTIFACT_HOST" = 1 ]; then   # the artifact host's name is served with this same certificate: the same check
      share_host=(--share-host "$AH_PUBLIC_HOST")
      [ -z "${AH_MEMBER_HOST:-}" ] || share_host+=(--member-host "$AH_MEMBER_HOST")   # the member UI's own name too
    elif [ "$SHARE" = 1 ]; then
      SHARE_HOST_NAME="$("$PY" -c 'import json,sys; from urllib.parse import urlsplit; print(urlsplit(json.load(open(sys.argv[1]))["sections"]["control_plane"]["values"]["share"]["public_url"]).hostname or "")' "$SHARE_CONFIG")" \
        && [ -n "$SHARE_HOST_NAME" ] || { echo "cannot read the share host from $SHARE_CONFIG" >&2; return 1; }
      share_host=(--share-host "$SHARE_HOST_NAME")
      # Optional own origin for the member web UI on the share path (control_plane.share.member_host): the same cert check.
      SHARE_MEMBER_HOST="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["sections"]["control_plane"]["values"]["share"].get("member_host") or "")' "$SHARE_CONFIG")" \
        || { echo "cannot read the share member host from $SHARE_CONFIG" >&2; return 1; }
      [ -z "${SHARE_MEMBER_HOST:-}" ] || share_host+=(--member-host "$SHARE_MEMBER_HOST")
    fi
    local cj=()   # the jobs container runs the sync and the certificate renewal: no systemd timer for them
    if [ "$JOBS" = 1 ] && grep -q -- '--jobs-container' "$WORK/deploy/control-plane/collab-sync.sh"; then cj=(--jobs-container); fi
    "$WORK/deploy/control-plane/collab-sync.sh" install --config "$COLLAB_CONFIG" \
      --dir "$HERDR_COLLAB_SYNC_DIR" --data-dir "$HERDR_COLLAB_DATA_DIR" --cert-dir "$CERT_DIR_VALUE" \
      ${share_host[@]+"${share_host[@]}"} ${held[@]+"${held[@]}"} ${cj[@]+"${cj[@]}"} || return 1
    if [ "$SHARE" = 1 ] || [ "$ARTIFACT_HOST" = 1 ]; then
      "$WORK/deploy/control-plane/collab-sync.sh" cert-host --config "$COLLAB_CONFIG" --cert-dir "$CERT_DIR_VALUE" \
        ${share_host[@]+"${share_host[@]}"} || return 1
    fi
    mkdir -p "$(dirname "$HERDR_COLLAB_EDGE_CONF")" || return 1
    write_edge_conf "$NEW_EDGE" || return 1
  fi
  if [ "$ARTIFACT_HOST" = 1 ]; then artifact_host_up || return 1; fi
  if [ "$SHARE" = 1 ]; then
    # Stateless and it reads its slice only at startup: recreated once, alone, BEFORE the edge (whose conf
    # now names it as an upstream nginx resolves at start and reload).
    compose_up_retry "$WORK" "$ENV_FILE" "$TAG" "$SHA" up -d --no-deps --no-build --force-recreate share-public >/dev/null || return 1
  fi
  if [ "$COLLAB" = 1 ] && [ "$COLLAB_HASH" != "$PREV_COLLAB_HASH" ]; then
    # A changed slice: collab-public reads it only at startup, so force ITS recreate -
    # once, alone, first - and leave it out of the up below. Recreating it twice back to
    # back is what raced Docker's removal of the old container (2026-10-29).
    compose_up_retry "$WORK" "$ENV_FILE" "$TAG" "$SHA" up -d --no-deps --no-build --force-recreate collab-public >/dev/null || return 1
    compose_up_retry "$WORK" "$ENV_FILE" "$TAG" "$SHA" up -d --no-deps --no-build ${APP_SERVICES[@]+"${APP_SERVICES[@]}"} collab-edge ${FABRIC_SERVICE[@]+"${FABRIC_SERVICE[@]}"} >/dev/null || return 1
  else
    compose_up "$WORK" "$ENV_FILE" "$TAG" "$SHA" >/dev/null || return 1
  fi
  memory_client_apply forward "$WORK" || return 1
  web_egress_after forward || return 1
  memory_client_forward_connectivity "$WORK" || return 1
  # The edge resolves collab-public once, at (re)load: a recreated collab-public has a
  # new address, so reload the edge after every collab up, not only on a new conf.
  if [ "$COLLAB" = 1 ]; then EDGE_CONF_CHANGED=1; reload_edge_if_changed || return 1; fi
  # Shares disabled: the edge no longer serves the share host; stop a share-public a previous deploy started (its
  # bundles stay on disk). Never fatal.
  if [ "$SHARE" = 0 ] && [ -n "$NEW_SHARE" ]; then stop_share_public; fi
  if [ "$ARTIFACT_HOST" = 0 ] && [ -n "$NEW_AH" ]; then stop_artifact_host; fi
  if [ "$COLLAB" = 1 ] && [ "$FABRIC" = 0 ]; then stop_fabric_whois; fi
  deploy_lock_phase verify || return 1
  "$PY" "$STATE_HELPER" verify-forward "$ATTEMPT" || return 1
  verify "$SHA" || return 1
  memory_client_promote
}

# The control plane the CI report relay posts to (jobs/ci-report-relay.sh passes the same URL; a test keeps them in step).
CI_RELAY_CONTROL_PLANE=http://dev.lan

# Where the relay reads the reports on Hive (jobs/ci-report-relay.sh passes the same path; a test keeps them in step).
CI_RELAY_SOURCE_DIR=/quobyte/metabolomicsgrp/it/server/woodpecker/artifacts/herdr-inferweave-v1

# ci_relay_key_usable: does the relay's own key reader, inside the running herdr-jobs container, accept the mounted key file?
# (Non-empty is not enough: a file that sets only another variable would fail every run with an authentication error.)
ci_relay_key_usable() {
  docker exec herdr-jobs python3 -c 'import sys
from herdr_engineering.ci_report_relay import read_api_key_file
try:
    read_api_key_file(sys.argv[1])
except ValueError as exc:
    sys.exit(str(exc))' "$HOME/.config/herdr-engineering/ci-report-relay.env" >/dev/null
}

# ci_relay_reaches_hive: can the running herdr-jobs container read the report directory over `ssh hive` (alias, ProxyJump,
# known_hosts and route from its bridge)? A read-only `test -d`, capped on Hive as well. `docker exec` bypasses the entrypoint,
# so it loads the same nss_wrapper identity the entrypoint gave supercronic (ssh refuses a uid without a passwd entry).
# Never multiplex: the mounted host ssh config has `Host * ControlMaster auto` with a ControlPath directory the container lacks
# ("unix_listener: cannot bind", exit 255), so ssh runs with -o flags (they beat the config; `hive` has no ProxyJump, which a -o
# would not reach - see pipelines-sync.sh for the -F approach if that ever changes).
ci_relay_reaches_hive() {
  docker exec herdr-jobs sh -c '
    lib="$(ls /usr/lib/*/libnss_wrapper.so 2>/dev/null | head -n 1)"
    if [ -n "$lib" ] && [ -f /tmp/herdr-jobs.passwd ]; then
      export NSS_WRAPPER_PASSWD=/tmp/herdr-jobs.passwd NSS_WRAPPER_GROUP=/tmp/herdr-jobs.group LD_PRELOAD="$lib"
    fi
    exec timeout 60 ssh -T -oBatchMode=yes -oConnectTimeout=15 -oControlMaster=no -oControlPath=none -oControlPersist=no -- hive "timeout 20 test -d $1"' sh "$(printf %q "$CI_RELAY_SOURCE_DIR")" >/dev/null 2>&1
}

# ci_relay_reaches_control_plane: does the relay's control-plane URL answer HTTP from INSIDE the running herdr-jobs container?
# The container sits alone on its own bridge with Docker's DNS, not the host's resolver, so a name the host resolves may not
# resolve there. Any status counts (401 without a key is fine); curl's 000 means no name or no route.
ci_relay_reaches_control_plane() {
  local code
  code="$(docker exec herdr-jobs curl -sS -o /dev/null -m 10 -w '%{http_code}' "$CI_RELAY_CONTROL_PLANE/health" 2>/dev/null)" || true
  [ -n "$code" ] && [ "$code" != 000 ]
}

# retired_by_deploy UNIT [yes|no]: record (yes), forget (no) or ask (no argument) whether a deploy disabled UNIT. A rollback
# re-enables such a timer, but must not switch on one the operator left off.
retired_by_deploy() {
  local stamp="$HOME/.local/state/herdr-jobs/retired-timers/$1"
  case "${2:-}" in
    yes) mkdir -p -m 700 "${stamp%/*}" && : > "$stamp" ;;
    no) rm -f "$stamp" ;;
    *) [ -e "$stamp" ] ;;
  esac
}

# ci_relay_keep_host UNIT: the container cannot run the relay (key, dev.lan or Hive missing), so the host timer must. If a deploy
# turned it off (its stamp), turn it back on: nothing else would relay. A timer the operator left off stays off.
ci_relay_keep_host() {
  if retired_by_deploy "$1" && ! systemctl --user is-enabled "$1" >/dev/null 2>&1; then
    if systemctl --user enable --now "$1" >/dev/null 2>&1; then
      retired_by_deploy "$1" no || true
      echo "re-enabled timer: $1 (an earlier deploy disabled it, and the herdr-jobs container cannot relay now)"
    else
      echo "WARNING: could not enable $1; run: systemctl --user enable --now $1 (nothing else runs the CI report relay)" >&2
    fi
  fi
}

# ci_relay_manual_hint: an older commit's own deploy.sh knows nothing of the stamp, so a manual rollback must restore the relay
# timer by hand when a deploy disabled it (else neither the host nor that release's container relays CI reports).
ci_relay_manual_hint() {
  if retired_by_deploy herdr-ci-report-relay.timer; then
    echo "  then, if that release's herdr-jobs does not run ci-report-relay: systemctl --user enable --now herdr-ci-report-relay.timer" \
      "&& rm ~/.local/state/herdr-jobs/retired-timers/herdr-ci-report-relay.timer" >&2
  fi
}

# The jobs the herdr-jobs container can schedule, each named like its user timer (herdr-<job>.timer).
SUPERSEDED_JOBS=(gateway-monitor hindsight-backup controlplane-backup fabric-certs collab-cert-renew collab-sync pipelines-sync ci-report-relay)

# jobs_label <release checkout>: the comma list in the `herdr.jobs` label of that release's compose.jobs.yaml (empty: no overlay).
jobs_label() {
  # a release without the overlay has no label: empty, not a failure (sed's exit 2 would end deploy.sh under set -e + pipefail)
  { sed -n 's/^ *herdr\.jobs: *"\([^"]*\)".*/\1/p' "$1/deploy/control-plane/compose.jobs.yaml" 2>/dev/null | head -n 1; } || true
}

# retire_superseded_timers <release checkout> [forward|rollback]: reconcile the user timers with the jobs the herdr-jobs container
# of THAT release schedules (the checkout being deployed, or rolled back to). Only timers that exist are touched, nothing else
# (herdr-collab-spawn.timer stays: it runs host harnesses); each action is logged and a failure only warns.
#  - a job the release schedules: its timer is disabled (forward only, after services_settled proved the container healthy; left
#    enabled it would run the job twice). Exception: pipelines-sync while the container has no ssh key (HERDR_JOBS_SSH_KEY is
#    an empty placeholder): the host timer is the only one that works, so it stays. Likewise ci-report-relay while it has no
#    ssh key or its key file (HERDR_JOBS_CI_RELAY_KEY_FILE, a placeholder when ci-report-relay.env is absent) is missing or empty,
#    or while, from inside the container, the relay's key reader rejects that file (ci_relay_key_usable), $CI_RELAY_CONTROL_PLANE
#    does not answer (ci_relay_reaches_control_plane) or ssh hive cannot read $CI_RELAY_SOURCE_DIR (ci_relay_reaches_hive); then a
#    relay timer an earlier deploy disabled (its stamp) is enabled again. Only a relay timer that was ENABLED gets the stamp.
#  - a job the release does NOT schedule (an older release with the jobs container but fewer jobs, or none): its timer is
#    enabled again if an earlier deploy disabled it, since nothing else would run the job.
retire_superseded_timers() {
  local work="$1" mode="${2:-forward}" label job unit
  command -v systemctl >/dev/null 2>&1 || return 0
  label=",$(jobs_label "$work"),"
  for job in ${SUPERSEDED_JOBS[@]+"${SUPERSEDED_JOBS[@]}"}; do
    unit="herdr-$job.timer"
    systemctl --user cat "$unit" >/dev/null 2>&1 || continue
    if [[ "$label" == *",$job,"* ]]; then
      [ "$mode" = forward ] || continue
      if [ "$job" = pipelines-sync ] && [ ! -s "${HERDR_JOBS_SSH_KEY:-$HOME/.ssh/id_ed25519}" ]; then
        echo "WARNING: the herdr-jobs container has no ssh key (~/.ssh/id_ed25519 is missing or empty): keeping $unit enabled, since the" \
          "pipelines refresh would otherwise stop" >&2
        continue
      fi
      if [ "$job" = ci-report-relay ] && { [ ! -s "${HERDR_JOBS_CI_RELAY_KEY_FILE:-$HOME/.config/herdr-engineering/ci-report-relay.env}" ] \
          || [ ! -s "${HERDR_JOBS_SSH_KEY:-$HOME/.ssh/id_ed25519}" ]; }; then
        echo "WARNING: the herdr-jobs container has no CI report relay key file or no ssh key (~/.config/herdr-engineering/ci-report-relay.env" \
          "or ~/.ssh/id_ed25519 is missing or empty): leaving $unit as it is (enable it if nothing else relays: systemctl --user enable --now $unit)" >&2
        ci_relay_keep_host "$unit"
        continue
      fi
      if [ "$job" = ci-report-relay ] && ! ci_relay_key_usable; then
        echo "WARNING: the CI report relay's key file holds no usable key (see the reason above; it never contains the key):" \
          "leaving $unit as it is (enable it if nothing else relays: systemctl --user enable --now $unit)" >&2
        ci_relay_keep_host "$unit"
        continue
      fi
      if [ "$job" = ci-report-relay ] && ! ci_relay_reaches_control_plane; then
        echo "WARNING: the herdr-jobs container cannot reach $CI_RELAY_CONTROL_PLANE (no name or no route from its bridge network):" \
          "leaving $unit as it is (enable it if nothing else relays: systemctl --user enable --now $unit)" >&2
        ci_relay_keep_host "$unit"
        continue
      fi
      if [ "$job" = ci-report-relay ] && ! ci_relay_reaches_hive; then
        echo "WARNING: the herdr-jobs container cannot read $CI_RELAY_SOURCE_DIR over ssh hive (alias, key, known_hosts or route):" \
          "leaving $unit as it is (enable it if nothing else relays: systemctl --user enable --now $unit)" >&2
        ci_relay_keep_host "$unit"
        continue
      fi
      if [ "$job" = ci-report-relay ] && systemctl --user is-enabled "$unit" >/dev/null 2>&1 \
          && ! retired_by_deploy "$unit" yes 2>/dev/null; then
        # the stamp is what lets a rollback bring the timer back: without it, keep the host relay rather than lose it for good
        echo "WARNING: could not record under ~/.local/state/herdr-jobs/retired-timers that a deploy disabled $unit:" \
          "leaving it enabled (the container relays too; reports are idempotent)" >&2
        continue
      fi
      # (a relay timer that was already off gets no stamp above: the operator's choice, which no later deploy or rollback undoes)
      if systemctl --user disable --now "$unit" >/dev/null 2>&1; then
        echo "disabled superseded timer: $unit (its job now runs in the herdr-jobs container)"
        # a host run in flight (a oneshot of up to 7 min) ends now rather than beside the container's (harmless either way: separate
        # checkpoints, idempotent reports), so the logs show one relay from here on
        [ "$job" != ci-report-relay ] || systemctl --user stop herdr-ci-report-relay.service >/dev/null 2>&1 || true
      else
        [ "$job" != ci-report-relay ] || retired_by_deploy "$unit" no || true   # still enabled: nothing to restore
        echo "WARNING: could not disable $unit; run: systemctl --user disable --now $unit (the herdr-jobs container already runs its job)" >&2
      fi
    elif ! systemctl --user is-enabled "$unit" >/dev/null 2>&1; then
      # the relay's timer comes back only if a deploy turned it off: a host where the operator left it off (no key) keeps it off
      if [ "$job" = ci-report-relay ] && ! retired_by_deploy "$unit"; then
        echo "left $unit off: no deploy disabled it (enable it if this host should relay: systemctl --user enable --now $unit)"
        continue
      fi
      if systemctl --user enable --now "$unit" >/dev/null 2>&1; then
        [ "$job" != ci-report-relay ] || retired_by_deploy "$unit" no || true
        echo "re-enabled timer: $unit (this release's herdr-jobs container does not run the $job job)"
      else
        echo "WARNING: could not enable $unit; run: systemctl --user enable --now $unit (nothing else runs the $job job)" >&2
      fi
    fi
  done
}

# rollback_services: the service list for the checkout being rolled back to. A checkout without the fabric overlay
# cannot name fabric-whois (compose fails "no such service"), so drop it for the whole rollback and stop the sidecar
# the failed forward deploy started (it is an orphan there: nothing of that checkout talks to it).
rollback_services() {
  local svc kept=()
  # A release without the jobs overlay cannot name herdr-jobs (compose fails "no such service"): drop it for the whole
  # rollback AND remove the container the failed deploy started (stopped gracefully first, so a backup in flight finishes):
  # that release schedules the jobs with the systemd timers, and two schedulers would run each job twice. Never fatal.
  if [ "$JOBS" = 1 ] && [ ! -f "$PREV_WORK/deploy/control-plane/compose.jobs.yaml" ]; then
    for svc in ${APP_SERVICES[@]+"${APP_SERVICES[@]}"}; do [ "$svc" = herdr-jobs ] || kept+=("$svc"); done
    APP_SERVICES=(${kept[@]+"${kept[@]}"}); kept=()
    JOBS=0
    if docker inspect --type container herdr-jobs >/dev/null 2>&1; then
      docker stop -t 3700 herdr-jobs >/dev/null 2>&1 || true
      docker rm herdr-jobs >/dev/null 2>&1 \
        || echo "WARNING: could not remove the herdr-jobs container; run: docker rm -f herdr-jobs (the rolled-back release schedules its jobs with systemd timers)" >&2
      echo "rollback: removed the herdr-jobs container (the previous release has none; its disabled systemd timers are re-enabled)"
    fi
  fi
  FABRIC_SERVICE_ORPHAN=0
  [ "$FABRIC" = 1 ] || return 0
  [ ! -f "$PREV_WORK/deploy/control-plane/compose.collab-fabric.yaml" ] || return 0
  for svc in ${EDGE_SERVICE[@]+"${EDGE_SERVICE[@]}"}; do
    [ "$svc" != fabric-whois ] || continue
    kept+=("$svc")
  done
  EDGE_SERVICE=(${kept[@]+"${kept[@]}"})
  FABRIC_SERVICE=()
  FABRIC_SERVICE_ORPHAN=1
}

rollback_share() {
  local conf="${HERDR_COLLAB_EDGE_CONF:-}"
  SHARE_SERVICE=()
  if [ "$COLLAB" = 1 ] && [ -f "$conf" ] && grep -Eq 'location (\^~ )?/s/ ' "$conf" \
      && grep -q '^  share-public:' "$PREV_WORK/deploy/control-plane/compose.collab.yaml" 2>/dev/null; then
    SHARE_SERVICE=(share-public)
    compose_up_retry "$PREV_WORK" "$PREV_ENV" "$PREV_TAG" "$PREV_SHA" \
      up -d --no-deps --no-build --force-recreate share-public >/dev/null
  else
    stop_share_public
  fi
}

# rollback_artifact_host: the host project as the PREVIOUS deploy left it (PREV_AH), before the control plane goes back (its
# overlay joins the host's networks, so they must exist, and must not be required when the previous release had no host).
#  - the previous release had no host: the project this deploy started is stopped (data stays) and the overlay is dropped;
#  - it had one and this deploy never touched its database: roles re-applied from the restored roles.sql and the previous
#    release's own compose file and image bring it back (a failed DISABLE lands here too: nothing was migrated);
#  - it had one and this deploy ran roles or migrations: the previous host code may not run against the changed database,
#    so nothing is guessed. The host stays as it is, the control plane still goes back, and the exact steps to finish are
#    printed (AH_MANUAL makes the whole rollback report failure).
rollback_artifact_host() {
  ARTIFACT_HOST="$PREV_AH"
  if [ "$PREV_AH" = 0 ]; then
    [ -z "$NEW_AH" ] || stop_artifact_host
    return 0
  fi
  if [ ! -f "$PREV_WORK/deploy/artifact-host/compose.yaml" ] || [ ! -f "$PREV_WORK/deploy/control-plane/compose.artifact-host.yaml" ]; then
    ARTIFACT_HOST=0; AH_MANUAL=1
    echo "the artifact host was running before this deploy, but commit $PREV_SHA has no artifact host files to restore it from" >&2
    return 0
  fi
  if [ "$AH_MIGRATED" = 1 ]; then
    AH_MANUAL=1
    {
      echo "ARTIFACT HOST NOT REVERTED: this deploy changed its database (roles and/or migrations), and the previous release's host code"
      echo "may not run against it, so the host project $AH_PROJECT stays on the new release $SHA. To finish the rollback by hand:"
      # $WORK is deleted when this script exits: print the checkout's own compose file, and every variable it requires.
      local AH_ENV="HERDR_ARTIFACT_HOST_TAG=$TAG HERDR_COLLAB_SYNC_DIR=$HERDR_COLLAB_SYNC_DIR HERDR_ACCESS_DIR=$HERDR_ACCESS_DIR HERDR_ACCESS_GID=${HERDR_ACCESS_GID:-10001} HERDR_ARTIFACT_HOST_DIR=$AH_DIR"
      local AH_COMPOSE="docker compose -p $AH_PROJECT -f $REPO/deploy/artifact-host/compose.yaml"
      echo "  (run these from a checkout of $SHA: $REPO/deploy/artifact-host/compose.yaml must be that release's file)"
      echo "  1. stop the roles:   $AH_ENV $AH_COMPOSE stop artifact-host-public artifact-host-internal artifact-host-relay"
      if [ -e "${AH_BACKUP_FILE:-}" ]; then
        echo "  2. restore the pre-migration dump ($AH_BACKUP_FILE):"
        echo "       $AH_ENV $AH_COMPOSE exec -T artifact-host-db pg_restore -U artifact_admin -d artifact_host --clean --if-exists < $AH_BACKUP_FILE"
      else
        echo "  2. no dump was taken by this deploy (it failed before the backup): the database is as the roles step left it"
      fi
      echo "  3. redeploy the previous release: $MANUAL"
    } >&2
    return 0
  fi
  ah_run "$PREV_WORK" "$PREV_TAG" up -d --no-build --wait --wait-timeout 120 artifact-host-db >/dev/null \
    && [ -f "$AH_DIR/roles.sql" ] && apply_ah_roles "$PREV_WORK" "$PREV_TAG" \
    && ah_run "$PREV_WORK" "$PREV_TAG" up -d --no-build --no-deps --force-recreate --wait --wait-timeout 180 \
      artifact-host-public artifact-host-internal artifact-host-relay >/dev/null || {
    AH_MANUAL=1; ARTIFACT_HOST=0
    echo "could not bring the artifact host back on commit $PREV_SHA (project $AH_PROJECT)" >&2
    return 0
  }
}

rollback() {
  trap '' INT TERM HUP
  DEPLOY_FINISHED=1
  deploy_lock_phase rollback || true
  if declare -F web_egress_before >/dev/null; then
    web_egress_before rollback || { echo "private egress revocation failed; preserving network and recovery state" >&2; return 3; }
  fi

  echo "deploy of $SHA failed (an install step or compose up failed, the health check did not report $SHA, or a recreated service is not running)" >&2
  # Host files go back first (slices rendered by the previous deploy, its nginx.conf and
  # collab-sync units), so a rollback - or the old containers left running - read them.
  RESTORED=1
  if ! restore_host_state; then
    RESTORED=0
    echo "WARNING: could not restore every host file this deploy changed" >&2
  fi
  if [ -z "$PREV_COMMIT" ]; then
    "$PY" "$STATE_HELPER" outcome "$ATTEMPT" failed_no_rollback || return 3
    echo "NOT rolled back: $ROLLBACK_NOTE." >&2
    if [ -n "${PREV_COMMIT_OLD:-}" ]; then
      echo "manual rollback (that commit's own deploy.sh reads ~/.config/herdr-engineering/control-plane.env):" >&2
      echo "  git -C $REPO worktree add /tmp/herdr-rollback $PREV_COMMIT_OLD && /tmp/herdr-rollback/deploy/control-plane/deploy.sh --ref $PREV_COMMIT_OLD --no-fetch" >&2
      ci_relay_manual_hint
    elif [ -n "$PREVIOUS_IMAGE" ]; then
      echo "manual rollback: redeploy the commit $PREVIOUS_IMAGE was built from with that commit's deploy/control-plane/deploy.sh" >&2
      ci_relay_manual_hint
    fi
    [ "$RESTORED" = 1 ] || return 3
    return 1
  fi

  echo "rolling back to $PREVIOUS_IMAGE with the compose files and code of commit $PREV_SHA" >&2
  PREV_CONFIG="$ATTEMPT/previous/fleet-config.yaml"
  FLEET_DIR="$(dirname "$PREV_CONFIG")"
  ROLLBACK_IMAGES="$ATTEMPT/rollback-images.json"
  printf -v MANUAL '%q --ref %q --no-fetch --allow-divergent --allow-script-mismatch --fleet-config %q' \
    "$REPO/deploy/control-plane/deploy.sh" "$PREV_COMMIT" "$PREV_CONFIG"
  if [ "$DASHBOARD" = 1 ]; then MANUAL="$MANUAL --with-dashboard-proxy"; fi
  PREV_WORK="$ENV_DIR/rollback-worktree"
  PREV_ENV="$ENV_DIR/rollback-compose.env"
  # the compose env as the PREVIOUS commit's own code renders it
  prev_render() {
    (cd "$PREV_WORK" && PYTHONPATH="$PREV_WORK" "$PY" -m herdr_engineering.cli \
      fleet config render-compose --path "$PREV_CONFIG" --out "$PREV_ENV") >/dev/null 2>&1
  }
  if [ "$RESTORED" = 1 ] \
      && git -C "$REPO" worktree add -q --detach "$PREV_WORK" "$PREV_COMMIT" >/dev/null 2>&1 \
      && prev_render \
      && rollback_artifact_host \
      && rollback_services \
      && compose_up "$PREV_WORK" "$PREV_ENV" "$PREV_TAG" "$PREV_SHA" >/dev/null \
      && { [ "${FABRIC_SERVICE_ORPHAN:-0}" = 0 ] || { stop_fabric_whois; true; }; } \
      && memory_client_apply rollback "$PREV_WORK" \
      && { ! declare -F web_egress_after >/dev/null || web_egress_after rollback; } \
      && rollback_share \
      && { [ "$COLLAB" = 0 ] || { EDGE_CONF_CHANGED=1; reload_edge_if_changed || true; }; } \
      && "$PY" "$STATE_HELPER" verify-rollback "$ATTEMPT" \
      && verify "$PREV_SHA" \
      && [ "$AH_MANUAL" = 0 ]; then
    retire_superseded_timers "$PREV_WORK" rollback   # the release we are back on runs the jobs it knows: give the others their timers back
    if declare -F web_egress_commit >/dev/null; then web_egress_commit rollback || return 3; fi
    if declare -F web_egress_cleanup >/dev/null; then web_egress_cleanup rollback || echo "owned egress network retained; inspect saved receipt" >&2; fi
    "$PY" "$STATE_HELPER" outcome "$ATTEMPT" rolled_back || return 3
    echo "rolled back to $PREVIOUS_IMAGE (commit $PREV_SHA) and healthy (all of: ${APP_SERVICES[*]}${EDGE_SERVICE[*]:+ ${EDGE_SERVICE[*]}}); the deploy of $SHA FAILED" >&2
    return 1
  fi
  "$PY" "$STATE_HELPER" outcome "$ATTEMPT" rollback_failed || return 3
  if [ "$AH_MANUAL" = 1 ]; then
    echo "NOT FULLY ROLLED BACK to $PREVIOUS_IMAGE (commit $PREV_SHA): the artifact host needs the manual steps above" >&2
  fi
  echo "FAILED TO ROLL BACK to $PREVIOUS_IMAGE (commit $PREV_SHA): the control plane may be down or mixed." >&2
  echo "manual rollback: $MANUAL" >&2
  echo "pinned rollback images and recovery metadata: $ATTEMPT" >&2
  return 3
}

if forward; then
  # The receipt names the ref, commits and images (and only a hash of the collab
  # slice) - never configuration. json.dumps: a ref may contain quotes.
  "$PY" "$STATE_HELPER" receipt "$ATTEMPT" "$STATE_DIR/$SHA.json" "$REF" \
    "herdr-engineering:$TAG" "$PREVIOUS_IMAGE" "$COLLAB_HASH" "$(date -u +%FT%TZ)"
  web_egress_commit forward || exit 1
  "$PY" "$STATE_HELPER" outcome "$ATTEMPT" succeeded
  if [ -n "$NEW_AH" ] && [ "$DRY" != 1 ]; then   # what a later rollback must restore (see PREV_AH)
    mkdir -p "$(dirname "$AH_STATE")" && { if [ "$ARTIFACT_HOST" = 1 ]; then echo enabled; else echo disabled; fi; } > "$AH_STATE" \
      || echo "WARNING: could not record the artifact host state in $AH_STATE" >&2
  fi
  DEPLOY_FINISHED=1
  web_egress_cleanup forward || echo "owned egress network retained; inspect saved receipt" >&2
  echo "ok: ${APP_SERVICES[*]}${EDGE_SERVICE[*]:+ ${EDGE_SERVICE[*]}}${SHARE_SERVICE[*]:+ ${SHARE_SERVICE[*]}} running $SHA (receipt $STATE_DIR/$SHA.json)"
  PROBE_HOST=""
  if [ "$SHARE" = 1 ] && [ -n "${SHARE_HOST_NAME:-}" ]; then PROBE_HOST="$SHARE_HOST_NAME"
  elif [ "$ARTIFACT_HOST" = 1 ]; then PROBE_HOST="$AH_PUBLIC_HOST"; fi
  if [ -n "$PROBE_HOST" ]; then
    # Smoke line, never fatal: an unknown token on the share (or artifact) host's own TLS name answers a bare 404 when the
    # DNS record, the SNI route, the certificate and the server behind it all line up.
    probe="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' "https://$PROBE_HOST/s/probe/" 2>/dev/null || true)"
    [ "$probe" = 404 ] || echo "WARNING: probe of https://$PROBE_HOST/s/probe/ answered '${probe:-no response}', expected 404:" \
      "check DNS, the SNI route to the edge and the certificate for the host" >&2
  fi
  MPROBE_HOST="${AH_MEMBER_HOST:-}"
  [ -n "$MPROBE_HOST" ] || MPROBE_HOST="${SHARE_MEMBER_HOST:-}"
  if [ -n "$MPROBE_HOST" ]; then
    # The member host serves no /s/: a bare 404 here proves DNS, the SNI route, the certificate and the server line up.
    mprobe="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' "https://$MPROBE_HOST/s/probe/" 2>/dev/null || true)"
    [ "$mprobe" = 404 ] || echo "WARNING: probe of https://$MPROBE_HOST/s/probe/ answered '${mprobe:-no response}', expected 404:" \
      "check DNS, the SNI route to the edge and the certificate for the member host" >&2
  fi
  # the daily control-plane backup (database + object store); idempotent, loud but never fatal. With the herdr-jobs container
  # (supercronic runs it) NO systemd timer is installed: two schedulers would run the same backup twice.
  if [ "$JOBS" = 1 ]; then
    echo "control-plane backup: scheduled by the herdr-jobs container (daily 03:47); no systemd timer installed"
    retire_superseded_timers "$WORK" forward
  else
    { [ -n "${BACKUP_SCRIPT:-}" ] && "$BACKUP_SCRIPT" install --target control-plane >/dev/null; } \
      || echo "WARNING: could not install the control-plane backup timer; run deploy/control-plane/memory-backup.sh install --target control-plane" >&2
  fi
  if [ "$MEMORY" = 1 ]; then memory_phase || exit 4; fi
  exit 0
fi

rollback_status=0
rollback || rollback_status=$?
exit "$rollback_status"
