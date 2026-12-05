#!/bin/sh
# herdr-jobs entrypoint: give the host user's uid a passwd/group entry, then become supercronic (PID 1).
# compose runs the container as the deploying host user's numeric uid:gid, which the image has no entry for, and ssh (pipelines
# sync) refuses to run for a uid without one ("No user exists for uid"). libnss-wrapper adds the entry from files written to the
# tmpfs; nothing on the read-only root filesystem changes. Skipped when the uid already resolves.
set -eu
uid="$(id -u)"; gid="$(id -g)"
if ! getent passwd "$uid" >/dev/null 2>&1; then
  lib="$(ls /usr/lib/*/libnss_wrapper.so 2>/dev/null | head -n 1 || true)"
  if [ -n "$lib" ] && [ -d /tmp ] && [ -w /tmp ]; then
    printf 'herdr:x:%s:%s:herdr jobs:%s:/bin/sh\n' "$uid" "$gid" "${HOME:-/}" > /tmp/herdr-jobs.passwd
    printf 'herdr:x:%s:\n' "$gid" > /tmp/herdr-jobs.group
    export NSS_WRAPPER_PASSWD=/tmp/herdr-jobs.passwd NSS_WRAPPER_GROUP=/tmp/herdr-jobs.group LD_PRELOAD="$lib"
  fi
fi
exec /usr/local/bin/supercronic -split-logs -prometheus-listen-address 127.0.0.1:9746 "${HERDR_JOBS_CRONTAB:-/opt/herdr-jobs/crontab}" "$@"
