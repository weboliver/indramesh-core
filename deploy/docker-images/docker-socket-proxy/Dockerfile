# deploy/docker-images/docker-socket-proxy/Dockerfile — Compose-only wrapper around the
# pinned socket proxy (no Kubernetes path runs one; grep for docker-socket-proxy outside
# docker-compose*.yml). It exists for one reason: `ghcr.io/tecnativa/docker-socket-proxy`
# has published only `v0.5.0`, whose Alpine 3.24 layer still carries seven fixable HIGH
# findings (pcre2, musl, libcrypto3/libssl3, zlib — measured 2026-11-27 with
# `aquasec/trivy:0.76.1`). Upstream's newer release moved to a different tag scheme on
# Docker Hub only, so 1.0.2 keeps the pinned base and applies the Alpine updates itself,
# exactly as the nginx and stateful wrappers do. One layer, nothing else: the entrypoint,
# user, configuration and the API-section environment stay upstream's.
FROM ghcr.io/tecnativa/docker-socket-proxy:v0.5.0

RUN apk upgrade --no-cache
