# herdr-jobs: the headnode's periodic jobs (gateway monitor, Hindsight and control-plane backups) in ONE container,
# scheduled by supercronic from one crontab. Built by deploy.sh from the same commit as the rest of the stack, on top of the
# herdr-engineering image it just built (curl, python3, bash and coreutils come from there), so every deploy updates it:
#   docker build -f deploy/control-plane/jobs/Dockerfile --build-arg BASE_IMAGE=herdr-engineering:<tag> -t herdr-jobs:<tag> .
# Build context = repository root.
#
# The jobs drive their sibling containers with the docker CLI (`docker exec|cp|inspect|stats`), so this image carries the static
# docker CLI and compose.jobs.yaml mounts the host's docker socket. No daemon, no compose plugin.
#
# Both binaries are pinned by version AND sha256 (checked with sha256sum -c; a mismatch fails the build), for amd64 and arm64:
#   supercronic  https://github.com/aptible/supercronic/releases/tag/v0.2.51  (digests shown on the release page, 2026-10-21)
#   docker CLI   https://download.docker.com/linux/static/stable/{x86_64,aarch64}/docker-29.9.3.tgz  (published 2026-11-03;
#                sha256 computed from the download over https, there is no .sha256 file for this release)
# Bump deliberately: change the version and all four sums together.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG SUPERCRONIC_VERSION=v0.2.51
ARG SUPERCRONIC_SHA256_AMD64=cc232108374e8e2b537045f2d5eaa1229f619db314c3ba6a14d38b35dc0aa123
ARG SUPERCRONIC_SHA256_ARM64=4ae22576a78223d8ccdf5f3b3660a5cbb5288416bf0ca96afc4a36d195932b94
ARG DOCKER_CLI_VERSION=29.9.3
ARG DOCKER_CLI_SHA256_AMD64=3fb5d1f13014c18cc54945bc177c58a9056a482dada031e17d12cf2e6922c973
ARG DOCKER_CLI_SHA256_ARM64=1b27fd739378ef938401e81ce5afb73b7ad7432d4f598814a9ff5f826bb464d2

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) sc=amd64; dk=x86_64; sc_sum="$SUPERCRONIC_SHA256_AMD64"; dk_sum="$DOCKER_CLI_SHA256_AMD64" ;; \
      arm64) sc=arm64; dk=aarch64; sc_sum="$SUPERCRONIC_SHA256_ARM64"; dk_sum="$DOCKER_CLI_SHA256_ARM64" ;; \
      *) echo "unsupported architecture: $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    tmp="$(mktemp -d)"; \
    curl -fsSL -o "$tmp/supercronic" "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${sc}"; \
    echo "${sc_sum}  $tmp/supercronic" | sha256sum -c -; \
    install -m 0755 "$tmp/supercronic" /usr/local/bin/supercronic; \
    curl -fsSL -o "$tmp/docker.tgz" "https://download.docker.com/linux/static/stable/${dk}/docker-${DOCKER_CLI_VERSION}.tgz"; \
    echo "${dk_sum}  $tmp/docker.tgz" | sha256sum -c -; \
    tar -xzf "$tmp/docker.tgz" -C "$tmp" docker/docker; \
    install -m 0755 "$tmp/docker/docker" /usr/local/bin/docker; \
    rm -rf "$tmp"

COPY scripts/monitor-fabric-gateway.sh /opt/herdr-jobs/monitor-fabric-gateway.sh
COPY deploy/control-plane/memory-backup.sh /opt/herdr-jobs/memory-backup.sh
COPY deploy/control-plane/jobs/crontab /opt/herdr-jobs/crontab
RUN chmod 0755 /opt/herdr-jobs/monitor-fabric-gateway.sh /opt/herdr-jobs/memory-backup.sh \
 && chmod 0644 /opt/herdr-jobs/crontab

# Log timestamps and the crontab's schedule are local time; supercronic reads TZ (tzdata comes with the base image).
ENV TZ=America/Los_Angeles
# The base image's HOME/user are irrelevant: compose sets the host user and HOME. The scheduler must be PID 1 (it reaps
# the jobs' children). -split-logs: info to stdout, errors to stderr. The metrics listener is loopback-only and exists for
# the healthcheck (supercronic has no other probe).
WORKDIR /opt/herdr-jobs
ENTRYPOINT ["/usr/local/bin/supercronic", "-split-logs", "-prometheus-listen-address", "127.0.0.1:9746", "/opt/herdr-jobs/crontab"]
CMD []
HEALTHCHECK NONE
