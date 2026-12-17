FROM valkey/valkey:9.2.2-alpine

USER root
RUN apk upgrade --no-cache && chmod -R g=u /data
USER 999:0
