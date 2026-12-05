#!/usr/bin/env bash
# herdr-jobs: renew the collab edge's Let's Encrypt lineage (was the herdr-collab-cert-renew user timer: UMask=0077). The
# DNS-01 plugin (route53) and its AWS credentials come from the lineage's renewal config and the default profile of
# ~/.aws/credentials, exactly as on the host. The edge gets the renewed files from collab-sync, which runs every minute.
# The lineage name and the ACME directory are the --cert-name / --acme-dir that `collab-sync.sh install --jobs-container` was
# given: it wrote them to collab-jobs/jobs.env (read here, never sourced), as it did the flags of collab-sync-job.sh.
set -euo pipefail
umask 077
env_file="$HOME/.config/herdr-engineering/collab-jobs/jobs.env"
if [ ! -f "$env_file" ]; then echo "collab certificate: not deployed on this host (no $env_file); skipping"; exit 0; fi
name=""; acme=""
while IFS='=' read -r k v; do
  case "$k" in
    CERT_NAME) name="$v" ;;
    ACME_DIR) acme="$v" ;;
  esac
done < "$env_file"
if [ -z "$name" ] || [ -z "$acme" ]; then echo "collab certificate: $env_file names no CERT_NAME/ACME_DIR (run deploy.sh); skipping"; exit 0; fi
if [ ! -f "$acme/config/renewal/$name.conf" ]; then echo "collab certificate: no renewal config for $name under $acme; skipping"; exit 0; fi
exec certbot renew --non-interactive --cert-name "$name" --config-dir "$acme/config" --work-dir "$acme/work" --logs-dir "$acme/logs"
