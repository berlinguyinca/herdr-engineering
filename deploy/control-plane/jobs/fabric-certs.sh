#!/usr/bin/env bash
# herdr-jobs: the fabric gateway's certificate upkeep (was the herdr-fabric-certs user timer). Same environment as that unit:
# the dedicated least-privilege Route 53 key (never the operator's), herdr-eng with the [acme] extra on PATH.
# Skipped on a host where `certs-sync.sh install` never ran (no private CA there): a fresh host has nothing to renew.
set -euo pipefail
base="$HOME/.config/herdr-engineering"
if [ ! -f "$base/ca/ca.pem" ]; then echo "fabric certificates: not set up on this host (no $base/ca/ca.pem); skipping"; exit 0; fi
export HERDR_ENG=herdr-eng
export FABRIC_ACME_AWS_CREDENTIALS="$base/aws-acme-credentials"
export AWS_SHARED_CREDENTIALS_FILE="$base/aws-acme-credentials" AWS_CONFIG_FILE=/dev/null AWS_DEFAULT_REGION=us-east-1
exec "$(dirname "$0")/certs-sync.sh" renew
