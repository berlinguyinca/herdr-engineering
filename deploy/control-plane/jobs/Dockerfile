# herdr-jobs: the headnode's periodic jobs (gateway monitor, Hindsight and control-plane backups, fabric and collab
# certificates, collab membership sync, pipelines sync, CI report relay) in ONE container, scheduled by supercronic from one crontab. Built by deploy.sh from the same commit as the rest of the stack, on top of the
# herdr-engineering image it just built (curl, python3, bash and coreutils come from there), so every deploy updates it:
#   docker build -f deploy/control-plane/jobs/Dockerfile --build-arg BASE_IMAGE=herdr-engineering:<tag> -t herdr-jobs:<tag> .
# Build context = repository root.
#
# The jobs drive their sibling containers with the docker CLI (`docker exec|cp|inspect|stats`), so this image carries the static
# docker CLI and compose.jobs.yaml mounts the host's docker socket. No daemon, no compose plugin.
#
# The network jobs add: AWS CLI v2 (collab-sync: Cognito), certbot + certbot-dns-route53 (fabric and collab certificates,
# installed under jobs/constraints.txt, exported from uv.lock like the base image's pins), the tailscale CLI (`tailscale cert`
# and `status` over the host's tailscaled socket), git + openssh-client (pipelines sync and the CI report relay, which reads Hive, over ssh) and openssl (certificate checks).
#
# Every downloaded binary is pinned by version AND sha256 (checked with sha256sum -c; a mismatch fails the build), for amd64 and arm64:
#   supercronic  https://github.com/aptible/supercronic/releases/tag/v0.2.51  (digests shown on the release page, 2026-10-21)
#   docker CLI   https://download.docker.com/linux/static/stable/{x86_64,aarch64}/docker-29.9.3.tgz  (published 2026-11-03;
#                sha256 computed from the download over https, there is no .sha256 file for this release)
#   tailscale    https://pkgs.tailscale.com/stable/tailscale_1.104.7_{amd64,arm64}.tgz  (the digests Tailscale publishes next to
#                each tarball as <file>.sha256, fetched 2026-11-30; the same version as the host's tailscaled)
#   AWS CLI v2   https://awscli.amazonaws.com/awscli-exe-linux-{x86_64,aarch64}-2.42.7.zip  (AWS publishes only a PGP signature;
#                sha256 computed from the download over https, 2026-11-30; both zips also verified on 2026-11-30 with gpg against
#                the AWS PGP signature (the .sig beside each zip), key AWS CLI Team FB5D B77F D5C1 18B8 0511 ADA8 A631 0ACC 4672 475C:
#                "Good signature". Caveat: the copy of that key on keyserver.ubuntu.com is marked expired (2026-07-07) although the
#                signatures were made 2026-11-29, so it is a good signature by an expired key copy, not a clean verification)
# Every curl retries transient failures (plain --retry covers DNS resolution failures (exit 6, checked against curl 8.5), timeouts and
# HTTP 408/429/5xx; --retry-connrefused adds refused connections) but NOT 403/404, so a wrong URL fails at once; --connect-timeout and
# --max-time bound a stalled attempt so the retry can start. The sha256 checks still gate each download. RUN uses sh, so the
# retry flags are one word-split variable, not an array.
# Bump deliberately: change the version and all its sums together.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG SUPERCRONIC_VERSION=v0.2.51
ARG SUPERCRONIC_SHA256_AMD64=cc232108374e8e2b537045f2d5eaa1229f619db314c3ba6a14d38b35dc0aa123
ARG SUPERCRONIC_SHA256_ARM64=4ae22576a78223d8ccdf5f3b3660a5cbb5288416bf0ca96afc4a36d195932b94
ARG DOCKER_CLI_VERSION=29.9.3
ARG DOCKER_CLI_SHA256_AMD64=3fb5d1f13014c18cc54945bc177c58a9056a482dada031e17d12cf2e6922c973
ARG DOCKER_CLI_SHA256_ARM64=1b27fd739378ef938401e81ce5afb73b7ad7432d4f598814a9ff5f826bb464d2
ARG TAILSCALE_VERSION=1.104.7
ARG TAILSCALE_SHA256_AMD64=e56693ff74a64f2591b7e819c280635a100aae1ddfb0ef058fcd052b7cd8d16c
ARG TAILSCALE_SHA256_ARM64=d6bed2720310b328b861f943d7b4016c5358a9bad60575eb51e8143b79068484
ARG AWS_CLI_VERSION=2.42.7
ARG AWS_CLI_SHA256_AMD64=cee18910517b04198a454cc23c52c17181974f90f22a04b02b7d01d7935227ec
ARG AWS_CLI_SHA256_ARM64=6258377c4517a9c8faee3df3402f3b7573288576be32676cebf84faa6720dc73

# git + openssh-client: pipelines sync; openssl: the certificate checks of collab-sync; libnss-wrapper: ssh refuses to run for a
# uid without a passwd entry and the host user's uid has none here (entrypoint.sh); unzip only to unpack the AWS CLI.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client openssl libnss-wrapper unzip \
 && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) sc=amd64; dk=x86_64; ts=amd64; aw=x86_64; sc_sum="$SUPERCRONIC_SHA256_AMD64"; dk_sum="$DOCKER_CLI_SHA256_AMD64"; ts_sum="$TAILSCALE_SHA256_AMD64"; aw_sum="$AWS_CLI_SHA256_AMD64" ;; \
      arm64) sc=arm64; dk=aarch64; ts=arm64; aw=aarch64; sc_sum="$SUPERCRONIC_SHA256_ARM64"; dk_sum="$DOCKER_CLI_SHA256_ARM64"; ts_sum="$TAILSCALE_SHA256_ARM64"; aw_sum="$AWS_CLI_SHA256_ARM64" ;; \
      *) echo "unsupported architecture: $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    tmp="$(mktemp -d)"; \
    retry="--retry 5 --retry-delay 3 --retry-connrefused --connect-timeout 20 --max-time 600"; \
    curl $retry -fsSL -o "$tmp/supercronic" "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${sc}"; \
    echo "${sc_sum}  $tmp/supercronic" | sha256sum -c -; \
    install -m 0755 "$tmp/supercronic" /usr/local/bin/supercronic; \
    curl $retry -fsSL -o "$tmp/docker.tgz" "https://download.docker.com/linux/static/stable/${dk}/docker-${DOCKER_CLI_VERSION}.tgz"; \
    echo "${dk_sum}  $tmp/docker.tgz" | sha256sum -c -; \
    tar -xzf "$tmp/docker.tgz" -C "$tmp" docker/docker; \
    install -m 0755 "$tmp/docker/docker" /usr/local/bin/docker; \
    curl $retry -fsSL -o "$tmp/tailscale.tgz" "https://pkgs.tailscale.com/stable/tailscale_${TAILSCALE_VERSION}_${ts}.tgz"; \
    echo "${ts_sum}  $tmp/tailscale.tgz" | sha256sum -c -; \
    tar -xzf "$tmp/tailscale.tgz" -C "$tmp" "tailscale_${TAILSCALE_VERSION}_${ts}/tailscale"; \
    install -m 0755 "$tmp/tailscale_${TAILSCALE_VERSION}_${ts}/tailscale" /usr/local/bin/tailscale; \
    curl $retry -fsSL -o "$tmp/awscli.zip" "https://awscli.amazonaws.com/awscli-exe-linux-${aw}-${AWS_CLI_VERSION}.zip"; \
    echo "${aw_sum}  $tmp/awscli.zip" | sha256sum -c -; \
    unzip -q "$tmp/awscli.zip" -d "$tmp"; \
    "$tmp/aws/install" -i /usr/local/aws-cli -b /usr/local/bin; \
    apt-get purge -y unzip >/dev/null; \
    rm -rf "$tmp"

# certbot + the Route 53 DNS-01 plugin + boto3 (the `acme` extra), pinned by uv.lock's versions (the same file the base image's
# pins come from, plus this extra; a test keeps it equal to a fresh export). certs-sync.sh finds `herdr-eng` on PATH and
# `herdr-eng devfabric cert` finds certbot beside this interpreter.
COPY deploy/control-plane/jobs/constraints.txt /opt/herdr-jobs/constraints.txt
RUN pip install --no-cache-dir -c /opt/herdr-jobs/constraints.txt certbot certbot-dns-route53 boto3

COPY scripts/monitor-fabric-gateway.sh /opt/herdr-jobs/monitor-fabric-gateway.sh
COPY deploy/control-plane/memory-backup.sh /opt/herdr-jobs/memory-backup.sh
COPY deploy/control-plane/collab-sync.sh /opt/herdr-jobs/collab-sync.sh
COPY deploy/control-plane/collab-provision.py /opt/herdr-jobs/collab-provision.py
COPY deploy/control-plane/pipelines-sync.sh /opt/herdr-jobs/pipelines-sync.sh
COPY herdr_engineering/control_plane/deployment_definitions.py /opt/herdr-jobs/deployment_definitions.py
COPY deploy/fabric-stack/certs-sync.sh /opt/herdr-jobs/certs-sync.sh
COPY deploy/control-plane/jobs/fabric-certs.sh /opt/herdr-jobs/fabric-certs.sh
COPY deploy/control-plane/jobs/collab-cert-renew.sh /opt/herdr-jobs/collab-cert-renew.sh
COPY deploy/control-plane/jobs/collab-sync-job.sh /opt/herdr-jobs/collab-sync-job.sh
COPY deploy/control-plane/jobs/ci-report-relay.sh /opt/herdr-jobs/ci-report-relay.sh
COPY deploy/control-plane/jobs/entrypoint.sh /opt/herdr-jobs/entrypoint.sh
COPY deploy/control-plane/jobs/crontab /opt/herdr-jobs/crontab
RUN chmod 0755 /opt/herdr-jobs/monitor-fabric-gateway.sh /opt/herdr-jobs/memory-backup.sh /opt/herdr-jobs/collab-sync.sh \
      /opt/herdr-jobs/pipelines-sync.sh /opt/herdr-jobs/certs-sync.sh /opt/herdr-jobs/fabric-certs.sh \
      /opt/herdr-jobs/collab-cert-renew.sh /opt/herdr-jobs/collab-sync-job.sh /opt/herdr-jobs/ci-report-relay.sh /opt/herdr-jobs/entrypoint.sh \
 && chmod 0644 /opt/herdr-jobs/crontab /opt/herdr-jobs/collab-provision.py /opt/herdr-jobs/deployment_definitions.py

# Log timestamps and the crontab's schedule are local time; supercronic reads TZ (tzdata comes with the base image).
ENV TZ=America/Los_Angeles
# The base image's HOME/user are irrelevant: compose sets the host user and HOME. entrypoint.sh gives that uid a passwd entry
# and then EXECs supercronic, which is therefore PID 1 (it reaps the jobs' children). -split-logs: info to stdout, errors to
# stderr. The metrics listener is loopback-only and exists for the healthcheck (supercronic has no other probe).
WORKDIR /opt/herdr-jobs
ENTRYPOINT ["/opt/herdr-jobs/entrypoint.sh"]
CMD []
HEALTHCHECK NONE
