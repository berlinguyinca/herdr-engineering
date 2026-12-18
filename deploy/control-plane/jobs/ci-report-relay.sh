#!/usr/bin/env bash
# herdr-jobs: relay the native InferWeave Hive CI test reports to the control plane (was the herdr-ci-report-relay user timer,
# every 2 minutes). Same flags as the unit's ExecStart, except the operator key: it is read from a file the container mounts
# read-only (~/.config/herdr-engineering/ci-report-relay.env, the file the unit used as its EnvironmentFile; compose.jobs.yaml
# mounts an empty placeholder when it is absent), never from the environment. The relay reads Hive over `ssh hive` (the mounted
# ~/.ssh config holds the alias) and keeps its OWN checkpoint in ~/.local/state/herdr-jobs/ci-report-relay (mode 0700, a bind mount; never the host
# timer's directory, so a handover never shares checkpoints, and the control plane ignores a report it already holds).
# An empty key file (the placeholder) means the relay is not deployed here: one log line, exit 0, like the other wrappers.
set -euo pipefail
umask 077
key_file="$HOME/.config/herdr-engineering/ci-report-relay.env"
# deploy.sh mounts an empty placeholder when the host has no key file: the relay is not deployed here
if [ ! -s "$key_file" ]; then echo "CI report relay: not deployed on this host (no $key_file); skipping"; exit 0; fi
exec python3 -m herdr_engineering.ci_report_relay \
  --source-host hive \
  --source-dir /quobyte/metabolomicsgrp/it/server/woodpecker/artifacts/herdr-inferweave-v1 \
  --control-plane http://dev.lan \
  --api-key-file "$key_file" \
  --state-dir "$HOME/.local/state/herdr-jobs/ci-report-relay" \
  --once
