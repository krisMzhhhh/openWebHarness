# syntax=docker/dockerfile:1.7
# OpenWebHarness DSH Runtime Image (pinned to dsh-v0.2.2-rc.5)
# All pins mirror docker/dsh/versions.env.

ARG UPSTREAM_DSH_IMAGE=ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.2.2-rc.5@sha256:9f2c8b6f20246731617e60c8da451bd08a59d4c5245974449a47494a20cb22d4

FROM $UPSTREAM_DSH_IMAGE AS runtime

USER root

COPY --chmod=0755 docker/dsh/entrypoint.sh /usr/local/bin/dsh-entrypoint

# Default offline-safe telemetry posture (no external OTLP export in LAN)
ENV DSH_TELEMETRY_MODE=DISABLED \
    DSH_PATCH_FILE=/etc/openharness/cordis.patch.yml

USER node
WORKDIR /home/node/.dsh/workspace
EXPOSE 3080
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/dsh-entrypoint"]
