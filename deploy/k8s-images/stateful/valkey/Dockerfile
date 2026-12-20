FROM valkey/valkey:9.2.2-alpine

ARG APK_REFRESH=0
USER root
RUN echo "package refresh ${APK_REFRESH}" && apk upgrade --no-cache && chmod -R g=u /data
USER 999:0
