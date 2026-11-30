#!/usr/bin/env bash
# herdr-jobs: the collab membership/key refresh (was the herdr-collab-sync user timer, every minute). It runs collab-sync.sh once
# with the flags the unit's ExecStart had; `collab-sync.sh install --jobs-container` (run by deploy.sh on the host) wrote them to
# collab-jobs/jobs.env (beside the slice's directory, which collab-public mounts whole), because the paths are deploy-time values (the edge's certificate directory comes from the rendered
# env file) that the container's bind mounts follow. The file is read, never sourced.
# Skipped on a host without collab (no slice, no jobs.env): a fresh host has nothing to refresh.
set -euo pipefail
conf="$HOME/.config/herdr-engineering/collab"; env_file="$HOME/.config/herdr-engineering/collab-jobs/jobs.env"
if [ ! -f "$conf/collab-config.json" ] || [ ! -f "$env_file" ]; then
  echo "collab: not deployed on this host (no $env_file); skipping"; exit 0
fi
args=(--config "$conf/collab-config.json")
while IFS='=' read -r k v; do
  case "$k" in
    SYNC_DIR) args+=(--dir "$v") ;;
    DATA_DIR) args+=(--data-dir "$v") ;;
    CERT_DIR) args+=(--cert-dir "$v") ;;
    CERT_SRC) args+=(--cert-src "$v") ;;
    RAKAZO_GROUP) args+=(--rakazo-group "$v") ;;
    SHARE_HOST) [ -z "$v" ] || args+=(--share-host "$v") ;;
    MEMBER_HOST) [ -z "$v" ] || args+=(--member-host "$v") ;;
  esac
done < "$env_file"
exec "$(dirname "$0")/collab-sync.sh" once "${args[@]}"
