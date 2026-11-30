#!/usr/bin/env bash
# Refresh the files the (credential-less, offline) collab container reads:
#   jwks.json    - the Cognito pool's signing keys
#   members.json - usernames in the required group, stamped with the refresh time, plus "disabled": the
#                  usernames in the required group whose Cognito account is disabled (additive key)
# Runs on the host with the operator's AWS credentials; the container only sees the output.
# The pool and group come from the central fleet config (control_plane.collab), via the
# slice deploy.sh renders with `herdr-eng fleet config render-collab`.
# It also hands the edge its TLS certificate (certs) and, on install, a renew timer for that
# one certbot lineage. Paths are flags (no environment): deploy.sh passes --cert-dir from
# control_plane.compose.HERDR_COLLAB_CERT_DIR (the directory collab-edge mounts), and install
# writes every flag into the units' ExecStart.
# The operator invite provisioner (collab-provision.py) gets the operator, pool and group from
# the same slice, and reads collab-public's log under --data-dir (the directory collab-public
# mounts at /data; deploy.sh passes it).
# --share-host HOST (shares enabled): the edge presents this one certificate for the share host too, so a
# certificate whose subjectAltName lacks HOST is refused (never copied to the edge; `once` and the timer exit
# non-zero) and `cert-host` checks the staged copy. deploy.sh passes it and install writes it into the unit.
# --member-host HOST (artifact host with member_host set): the same refusal for the member UI's own name.
# Usage: collab-sync.sh once|install|renew-check|cert-host [--config SLICE] [--dir SYNC_DIR] [--data-dir DIR]
#          [--cert-dir DIR] [--cert-src LIVE_DIR] [--acme-dir DIR] [--certbot BIN] [--cert-name NAME]
# Unless --certbot is explicit, Certbot is read from the ACME directory's sibling DIR-venv.
# --jobs-container (install): the herdr-jobs container (deploy/control-plane/jobs) runs the refresh and the certificate renewal
# instead of systemd timers, so `install` installs neither herdr-collab-sync.timer nor herdr-collab-cert-renew.timer (only the
# spawn timer, which runs host harnesses) and writes the flags the container's job needs to jobs.env in the collab-jobs directory beside --config's directory (the slice's own directory is mounted whole into collab-public and may hold nothing else). --rakazo-group
# NAME (jobs.env passes it) replaces the lookup in the central fleet config, which the container does not mount.
# --lock-held: the caller (deploy.sh) already holds SYNC_DIR.lock for its whole container work,
# which is what keeps the minute timer's run out of a deploy; without the flag this run would
# see that lock and skip its own refresh. Never written into a unit.
set -euo pipefail
USAGE="usage: $0 once|install|renew-check|cert-host [--config SLICE] [--dir SYNC_DIR] [--data-dir DIR] [--cert-dir DIR] [--cert-src LIVE_DIR] [--acme-dir DIR] [--certbot BIN] [--cert-name NAME] [--share-host HOST] [--member-host HOST] [--rakazo-group NAME] [--jobs-container] [--lock-held]"
ACTION="${1:-once}"; [ $# -gt 0 ] && shift
CONFIG="$HOME/.config/herdr-engineering/collab/collab-config.json"
FLEET="$HOME/.config/herdr-engineering/fleet/fleet-config.yaml"
DIR="$HOME/.local/share/herdr-engineering/collab-sync"
DATA_DIR="$HOME/.local/share/herdr-engineering/collab"
CERT_DIR="$HOME/.local/share/herdr-engineering/collab-edge-certs"
CERT_NAME="localdev.mcp.metabolomics.us"
ACME="$HOME/.local/share/herdr-engineering/collab-acme"
CERT_SRC=""
CERTBOT=""
LOCK_HELD=0
SHARE_HOST=""
MEMBER_HOST=""
JOBS_CONTAINER=0
RAKAZO_OVERRIDE=0
RAKAZO_GROUP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG="${2:?--config needs a value}"; shift 2 ;;
    --fleet-config) FLEET="${2:?--fleet-config needs a value}"; shift 2 ;;
    --dir) DIR="${2:?--dir needs a value}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:?--data-dir needs a value}"; shift 2 ;;
    --cert-dir) CERT_DIR="${2:?--cert-dir needs a value}"; shift 2 ;;
    --cert-src) CERT_SRC="${2:?--cert-src needs a value}"; shift 2 ;;
    --acme-dir) ACME="${2:?--acme-dir needs a value}"; shift 2 ;;
    --certbot) CERTBOT="${2:?--certbot needs a value}"; shift 2 ;;
    --cert-name) CERT_NAME="${2:?--cert-name needs a value}"; shift 2 ;;
    --share-host) SHARE_HOST="${2:?--share-host needs a value}"; shift 2 ;;
    --member-host) MEMBER_HOST="${2:?--member-host needs a value}"; shift 2 ;;
    --rakazo-group) RAKAZO_GROUP="${2-}"; RAKAZO_OVERRIDE=1; [ $# -ge 2 ] || { echo "$USAGE" >&2; exit 2; }; shift 2 ;;
    --jobs-container) JOBS_CONTAINER=1; shift ;;
    --lock-held) LOCK_HELD=1; shift ;;
    *) echo "$USAGE" >&2; exit 2 ;;
  esac
done
CERT_SRC="${CERT_SRC:-$ACME/config/live/$CERT_NAME}"
CERTBOT="${CERTBOT:-${ACME}-venv/bin/certbot}"
read -r POOL GROUP OPERATOR < <(python3 - "$CONFIG" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))["sections"]["control_plane"]["values"]["collab"]
print(c["cognito_pool"], c.get("cognito_group") or "local.dev", c.get("operator_user") or "-")
PY
) || { echo "cannot read control_plane.collab from $CONFIG (run deploy.sh)" >&2; exit 1; }
[ "$OPERATOR" = "-" ] && OPERATOR=""
REGION="${POOL%%_*}"

# People the operator invites are added to the group here, on the host, because the public
# container has no AWS credentials. Runs first so a new member shows up in this very refresh.
provision() {
  local p; p="$(dirname "$0")/collab-provision.py"
  [ -f "$p" ] || p="$HOME/.local/share/herdr-engineering/collab-provision.py"
  [ -f "$p" ] || return 0
  [ -n "$OPERATOR" ] || return 0
  timeout 120 python3 "$p" --operator "$OPERATOR" --pool "$POOL" --group "$GROUP" --data-dir "$DATA_DIR" || echo "WARNING: collab-provision failed; membership refresh continues" >&2
}

once() {
  if [ "$LOCK_HELD" = 0 ]; then   # no overlapping runs (deploy.sh holds this same lock while it recreates containers)
    exec 9>"${DIR}.lock"; flock -n 9 || { echo "another collab-sync is running" >&2; return 0; }
  fi
  provision
  mkdir -p "$DIR"; chmod 755 "$DIR"
  # Scratch dirs of earlier runs that died (a RETURN trap does not fire when set -e exits the script) go first.
  rm -rf "$DIR"/.tmp.* 2>/dev/null || true
  local tmp; tmp="$(mktemp -d "$DIR/.tmp.XXXXXX")"; ONCE_TMP="$tmp"; trap 'rm -rf "${ONCE_TMP:-}"' EXIT
  curl -fsS -m 10 "https://cognito-idp.${REGION}.amazonaws.com/${POOL}/.well-known/jwks.json" -o "$tmp/jwks.json"
  python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["keys"]' "$tmp/jwks.json"
  aws cognito-idp list-users-in-group --region "$REGION" --user-pool-id "$POOL" --group-name "$GROUP" \
    --query 'Users[].Username' --output json > "$tmp/users.json"
  # The disabled members of the same group ride along (the artifact host revokes a disabled account at any age).
  aws cognito-idp list-users-in-group --region "$REGION" --user-pool-id "$POOL" --group-name "$GROUP" \
    --query 'Users[?Enabled==`false`].Username' --output json > "$tmp/disabled.json"
  python3 - "$tmp/users.json" "$tmp/members.json" "$GROUP" "$tmp/disabled.json" <<'PY'
import json, sys, time
groups = {sys.argv[3]: json.load(open(sys.argv[1]))}
json.dump({"updated": time.time(), "groups": groups, "disabled": json.load(open(sys.argv[4]))}, open(sys.argv[2], "w"))
PY
  chmod 644 "$tmp"/*.json
  mv -f "$tmp/jwks.json" "$DIR/jwks.json"; mv -f "$tmp/members.json" "$DIR/members.json"   # atomic per file
  certs
}

# <pem> <host>: 0 when the certificate's subjectAltName names the host (exactly, or by a one-label wildcard).
cert_covers_host() {
  local sans
  sans="$(openssl x509 -in "$1" -noout -ext subjectAltName 2>/dev/null)" || return 1
  python3 - "$2" "$sans" <<'PY'
import sys
host = sys.argv[1].lower()
names = [part.strip()[4:].lower() for part in sys.argv[2].replace("\n", ",").split(",") if part.strip().startswith("DNS:")]
first, _, rest = host.partition(".")
sys.exit(0 if host in names or (rest and "*." + rest in names) else 1)
PY
}

check_cert_host() {   # <pem> <where>: the loud refusal
  local kind host
  for kind in share member; do
    if [ "$kind" = share ]; then host="$SHARE_HOST"; else host="$MEMBER_HOST"; fi
    [ -z "$host" ] && continue
    cert_covers_host "$1" "$host" && continue
    echo "ERROR: the $2 certificate ($1) does not name the $kind host $host in its subjectAltName;" \
         "browsers would fail the TLS handshake. Run certbot --expand to add it (or fix the DNS-01 plugin for its zone)" \
         "before deploying; the previous certificate stays in place." >&2
    return 1
  done
  return 0
}

# Hand the edge ONLY its own certificate. Mounting certbot's whole config dir would give the
# internet-facing container every lineage's private key and the ACME account key.
certs() {
  local src="$CERT_SRC" dst="$CERT_DIR" changed=0 f
  mkdir -p "$dst"; chmod 700 "$dst"
  check_cert_host "$src/fullchain.pem" "certbot" || return 1    # an unusable certificate never reaches the edge
  for f in fullchain.pem privkey.pem; do
    if ! cmp -s "$src/$f" "$dst/$f"; then
      install -m 0600 "$src/$f" "$dst/$f.new"; mv -f "$dst/$f.new" "$dst/$f"; changed=1
    fi
  done
  # renewal starts 30 days out; still unrenewed at 14 days means it is failing: say so in the journal
  openssl x509 -in "$dst/fullchain.pem" -noout -checkend $((14 * 86400)) >/dev/null \
    || echo "WARNING: collab edge certificate expires within 14 days; check herdr-collab-cert-renew" >&2
  if [ "$changed" = 1 ] && docker inspect herdr-collab-edge >/dev/null 2>&1; then
    docker exec herdr-collab-edge nginx -s reload || true
  fi
}

# Renews ONLY this lineage. The old bender-failover renew timer was stopped when that TLS front was
# retired, and its deploy hook execs into that stopped container, so nothing renewed this cert.
# No deploy hook is needed: the minute timer above copies a renewed cert to the edge and reloads it.
write_renew_service() {
  local u="$1"
  cat > "$u/herdr-collab-cert-renew.service" <<UNIT
[Unit]
Description=Renew the collab edge TLS certificate
After=network-online.target
[Service]
Type=oneshot
UMask=0077
TimeoutStartSec=15min
ExecStart="$CERTBOT" renew --non-interactive --cert-name "$CERT_NAME" --config-dir "$ACME/config" --work-dir "$ACME/work" --logs-dir "$ACME/logs"
UNIT
}

install_renew_timer() {
  local u="$HOME/.config/systemd/user"
  [ -x "$CERTBOT" ] || { echo "certbot not found at $CERTBOT (pass --certbot or --acme-dir)" >&2; return 1; }
  write_renew_service "$u"
  cat > "$u/herdr-collab-cert-renew.timer" <<UNIT
[Unit]
Description=Check collab edge certificate renewal twice daily
[Timer]
OnCalendar=*-*-* 03,15:00:00
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable --now herdr-collab-cert-renew.timer
}

certbot_dry_run() {   # proves the renewal path end to end against Let's Encrypt staging
  "$CERTBOT" renew --dry-run --no-random-sleep-on-renew --non-interactive --cert-name "$CERT_NAME" --config-dir "$ACME/config" --work-dir "$ACME/work" --logs-dir "$ACME/logs"
}

# Starts the fleets the dashboard owner asks for on their own hosts, over herdr (see collab-spawn.py).
# Its own short timer: a request should start within seconds, not at the next minute tick.
install_spawn_timer() {
  local u="$HOME/.config/systemd/user" d="$HOME/.local/share/herdr-engineering"
  install -m 0755 "$(dirname "$0")/collab-spawn.py" "$d/collab-spawn.py"
  install -m 0644 "$(dirname "$0")/collab-worker.sh" "$d/collab-worker.sh"
  install -m 0644 "$(dirname "$0")/collab-sandbox.sh" "$d/collab-sandbox.sh"
  install -m 0755 "$(dirname "$0")/collab-egress.py" "$d/collab-egress.py"
  install -m 0755 "$(dirname "$0")/collab-audit-verify.py" "$d/collab-audit-verify.py"
  install -m 0755 "$(dirname "$0")/collab-secrets.py" "$d/collab-secrets.py"     # room secrets for helpers
  cat > "$u/herdr-collab-spawn.service" <<UNIT
[Unit]
Description=Start collab agent fleets on the owner's hosts over herdr
[Service]
Type=oneshot
TimeoutStartSec=10min
# A helper's supervisor and egress proxy outlive the cycle that started them; the next cycles watch them
# through the state directory. control-group (the default) would kill them when each cycle ends.
KillMode=process
ExecStart=/usr/bin/python3 "$d/collab-spawn.py" once --worker "$d/collab-worker.sh" --sandbox "$d/collab-sandbox.sh"
UNIT
  cat > "$u/herdr-collab-spawn.timer" <<UNIT
[Unit]
Description=Look for collab agent fleets to start every 10 seconds
[Timer]
OnBootSec=45s
OnUnitInactiveSec=10s
AccuracySec=1s
[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable --now herdr-collab-spawn.timer
}

# The herdr-jobs container runs the refresh and the renewal: write what its job needs (flags, as KEY=VALUE lines, 0600, atomic) next
# to the slice the container mounts read-only, and install only the spawn timer. Nothing here enables a timer.
install_for_jobs_container() {
  local d f; d="$(dirname "$(dirname "$CONFIG")")/collab-jobs"; f="$d/jobs.env"
  mkdir -p "$d" && chmod 700 "$d" || return 1
  ( umask 077
    printf 'SYNC_DIR=%s\nDATA_DIR=%s\nCERT_DIR=%s\nCERT_SRC=%s\nRAKAZO_GROUP=%s\nSHARE_HOST=%s\nMEMBER_HOST=%s\n' \
      "$DIR" "$DATA_DIR" "$CERT_DIR" "$CERT_SRC" "$RAKAZO_GROUP" "$SHARE_HOST" "$MEMBER_HOST" > "$f.tmp" ) \
    && mv -f "$f.tmp" "$f"
  echo "collab sync and certificate renewal: scheduled by the herdr-jobs container; no systemd timer installed"
  install_spawn_timer
}

write_sync_service() {
  local u="$1" bin="$2"
  cat > "$u/herdr-collab-sync.service" <<UNIT
[Unit]
Description=Refresh collab Cognito membership and keys
[Service]
Type=oneshot
ExecStart="$bin" once --config "$CONFIG" --dir "$DIR" --data-dir "$DATA_DIR" --cert-dir "$CERT_DIR" --cert-src "$CERT_SRC"${SHARE_HOST:+ --share-host "$SHARE_HOST"}${MEMBER_HOST:+ --member-host "$MEMBER_HOST"}
UNIT
}

install_timer() {
  local u="$HOME/.config/systemd/user" bin="$HOME/.local/share/herdr-engineering/collab-sync.sh"
  mkdir -p "$u"; install -m 0755 "$0" "$bin"   # stable copy: deploy.sh runs from a temporary worktree
  install -m 0755 "$(dirname "$0")/collab-provision.py" "$HOME/.local/share/herdr-engineering/collab-provision.py"
  # the service unit is written in both modes (no timer drives it in the container mode: a manual `systemctl --user start` fallback)
  if [ "$JOBS_CONTAINER" = 1 ]; then
    write_sync_service "$u" "$bin"
    [ -x "$CERTBOT" ] && write_renew_service "$u"
    install_for_jobs_container; return
  fi
  write_sync_service "$u" "$bin"
  cat > "$u/herdr-collab-sync.timer" <<UNIT
[Unit]
Description=Refresh collab Cognito membership every minute
[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=5s
[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable --now herdr-collab-sync.timer
  install_renew_timer
  install_spawn_timer
}

case "$ACTION" in once) once ;; install) once; install_timer ;; renew-check) certbot_dry_run ;; cert-host) check_cert_host "$CERT_DIR/fullchain.pem" "staged edge" ;; *) echo "$USAGE" >&2; exit 2 ;; esac
