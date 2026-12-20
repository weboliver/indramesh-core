# Wrapper image for OpenSearch — one image for both install paths (Compose and Kubernetes).
#
# The upstream image ships the security plugin's tooling — including
# install_demo_configuration.sh, which the entrypoint runs on a fresh config directory —
# as mode 750 owned by the image's own user (uid 1000). A Kubernetes pod started with an
# arbitrary UID (the repo's SCC-conformant security context deliberately assigns none)
# cannot even READ that directory, so the demo security configuration would never install
# and no client could authenticate. `chmod -R g=u` makes the tree group-readable; on
# Kubernetes the process runs with group 0 as its primary group, which is what lets an
# arbitrary UID reach group-owned files.
#
# Compose does not need the permission change, but it builds this same wrapper so both
# paths run one image and the THIRD-PARTY-NOTICES table records one repository.
#
# The upstream image also ships a demo internal_users.yml with six extra users whose
# passwords are known (readall can read every index). This image replaces that file
# with its own admin-only copy BEFORE the entrypoint's demo installer reads it, so a
# fresh security index can only ever contain the admin user. The file is mode 0640:
# group-readable for an arbitrary-UID Kubernetes pod (group 0 is its primary group)
# and for the image's own uid (1000, group 0) in Compose, with no wider access.
# Tag-pinned only — digest pinning stays FUTURE-02.
FROM opensearchproject/opensearch:3.10.1

ARG APK_REFRESH=0
# The upstream image is built on Amazon Linux 2023, which binds dnf to the AL2023 release version
# (releasever) the image was built from (deterministic upgrades). A security fix that ships in a
# later AL2023 release is invisible to a plain `dnf upgrade --security`, so the release version is
# named here and raised on purpose for each IndraMesh release (expat ALAS2023-2026-3657 needed
# 2023.12.20261219; the base ships 2023.12.20261215).
ARG AL2023_RELEASEVER=2023.12.20261219
USER root
RUN echo "package refresh ${APK_REFRESH}" && dnf upgrade -y --security --releasever="${AL2023_RELEASEVER}" && dnf clean all \
 && chmod -R g=u /usr/share/opensearch/plugins/opensearch-security/tools
COPY --chown=1000:0 internal_users.yml /usr/share/opensearch/config/opensearch-security/internal_users.yml
RUN chmod 0640 /usr/share/opensearch/config/opensearch-security/internal_users.yml
# The image's own uid with group 0 as the primary group — the same shape as the postgres
# (70:0) and valkey (999:0) wrappers; scripts/k8s/verify_stateful_services.sh asserts
# exactly this value.
USER 1000:0
