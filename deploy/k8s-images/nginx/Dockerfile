# deploy/k8s-images/nginx/Dockerfile — config-agnostic nginx wrapper image,
# shared by both shipped front doors. The k3s release builds it as
# `indramesh-nginx:<tag>` (IMG-01, D-06); since the 1.0.2 CVE round the Compose
# `nginx` service builds this same Dockerfile under the same tag, because no
# published `nginx:1.30.x-alpine` tag carries the libxml2 fixes and this one
# `apk upgrade` layer closes them. One Dockerfile for both paths on purpose: a
# second copy would drift the moment either base moves.
# Mirrors the stateful-wrapper shape (see
# deploy/k8s-images/stateful/postgres/Dockerfile): pin the upstream base,
# prepare group-writable runtime paths for the cluster-assigned arbitrary UID
# (Phase 255 D-10 group-writable pattern), then step down to the image's own
# nginx user (101) — the cluster overrides it at runtime, and the Compose
# service restores root with `user: "0:0"` because it binds :80/:443 and runs
# the entrypoint's certificate script as root, exactly as the upstream image did.
#
# CONFIG-AGNOSTIC by design: no nginx.conf COPY, no certs COPY. The config
# variant mounts from the indramesh-nginx-config ConfigMap (D-02) and the TLS
# material mounts from the installer-owned indramesh-nginx-tls Secret (D-01) —
# both at deploy time, never baked into this image. No capability-stripping
# step either: the shared restricted securityContext already drops ALL
# capabilities, and this image only ever binds the unprivileged ports 8080/
# 8443 (D-03), so there is nothing to strip (unlike the frontend Caddy image,
# which needs cap_net_bind_service removed — see deploy/k8s-images/frontend/
# Dockerfile).
# 2026-11-27 (1.0.2 CVE round): the base moves one patch step from 1.30.6 to
# 1.30.7 — the tag that carries nginx 1.30.7-r0 with refreshed libxml2/libxslt
# and thereby closes the four CRITICAL findings the Compose front door closes
# with the same bump. Same 1.30 stable line, no mainline bump (INFRA-01).
FROM nginx:1.30.7-alpine

USER root
RUN apk upgrade --no-cache && chmod -R g=u /var/cache/nginx
USER 101
