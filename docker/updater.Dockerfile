# The updater (server/src/assistant/updater_service.py): updates this computer's Kelo copies to the newest signed release when the owner
# presses Update in the app. The ONLY Kelo container with the Docker socket. No AI, no model keys, no web or mail content; it listens
# only on the internal network updater-net (compose.yml, profile `updater`) and answers only the main copy's server (UPDATER_TOKEN).
#
# What is inside: Python's standard library and ten files of this project (no third-party Python packages), the Docker CLI with the
# Compose and Buildx plugins (to pull, tag, build the Claude/agy sidecars and restart, exactly as `assistant update` does from a terminal), cosign (to check the signatures of
# release images), and compose.yml (the setup file of the release it came with). Multi-arch: linux/amd64, linux/arm64.
ARG DOCKER_CLI=docker:27.5.1-cli@sha256:851f91d241214e7c6db86513b270d58776379aacc5eb9c4a87e5b47115e3065c
ARG COSIGN=ghcr.io/sigstore/cosign/cosign:v2.4.1@sha256:b03690aa52bfe94054187142fba24dc54137650682810633901767d8a3e15b31

FROM ${DOCKER_CLI} AS dockercli
FROM ${COSIGN} AS cosign

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
# lets updates delete only Kelo's own unused images (updates.prune_untagged)
LABEL chat.kelo.image="1"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/kelo HOME=/tmp DOCKER_CONFIG=/tmp/.docker
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tini && rm -rf /var/lib/apt/lists/*
# static Go binaries: they run on this Debian base as they are
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY --from=cosign /ko-app/cosign /usr/local/bin/cosign
COPY server/src/assistant/__init__.py server/src/assistant/cli.py server/src/assistant/instances.py server/src/assistant/updates.py server/src/assistant/release.py \
     server/src/assistant/kelo_address.py server/src/assistant/updater_service.py server/src/assistant/update_gate.py \
     server/src/assistant/installers.py server/src/assistant/setup_files.py server/src/assistant/cli_images.py /opt/kelo/assistant/
COPY compose.yml /opt/kelo/compose.yml
COPY releases/compose-hashes.json /opt/kelo/compose-hashes.json
# the build fails when a file the updater runs is missing: it imports every module the updater imports later, and runs GET /status
RUN python -c "import subprocess, tempfile; import assistant.updater_service as us, assistant.kelo_address, assistant.update_gate, assistant.installers, assistant.setup_files, assistant.cli_images; st = us.Service(tempfile.mkdtemp(), token='x' * 16, run=lambda *a, **k: subprocess.CompletedProcess(a, 1, '', ''), host='build').status(); assert st['restart_after'] == 0.0, st" \
    && docker --version && docker compose version && docker buildx version && cosign version >/dev/null
# runs as the user that owns the Kelo folder (KELO_UID/KELO_GID, with the socket's group): compose.yml sets it
EXPOSE 9400
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "assistant.updater_service"]
CMD ["serve"]
