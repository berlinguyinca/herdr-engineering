#!/usr/bin/env bash
# herdr-jobs: renew the collab edge's Let's Encrypt lineage (was the herdr-collab-cert-renew user timer: UMask=0077). The
# DNS-01 plugin (route53) and its AWS credentials come from the lineage's renewal config and the default profile of
# ~/.aws/credentials, exactly as on the host. The edge gets the renewed files from collab-sync, which runs every minute.
set -euo pipefail
umask 077
acme="$HOME/.local/share/herdr-engineering/collab-acme"
name="localdev.mcp.metabolomics.us"
if [ ! -f "$acme/config/renewal/$name.conf" ]; then echo "collab certificate: no renewal config for $name under $acme; skipping"; exit 0; fi
exec certbot renew --non-interactive --cert-name "$name" --config-dir "$acme/config" --work-dir "$acme/work" --logs-dir "$acme/logs"
