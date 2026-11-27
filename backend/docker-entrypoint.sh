#!/bin/sh
set -e

# SEC-HARD-10 (D-12) — group contract for the ./frontend/locales bind mount: the
# directory is prepared once by scripts/docker/install.sh, its group must be the
# gid this process runs with — appuser's PRIMARY gid, i.e. the image's APP_GID
# build arg (${LOCAL_GID:-1001} in Compose) — and it must be group-writable.
# A recursive permission widening here would loosen the HOST directory, and
# taking ownership of it would lock the host user out of editing these files.
# Both are rejected on purpose; whether the mount is usable is reported below,
# never repaired.
if [ "$(id -u)" = "0" ]; then
  # One non-mutating diagnostic in place of the silent repair this file used to
  # perform: an operator who learns that the export will fail is better off than
  # one who meets a bare permission error later. The call sits in a condition, so
  # `set -e` is never tripped by a non-writable mount.
  if [ -d /workspace/frontend-locales ] && ! setpriv --reuid=appuser --regid=appuser --init-groups test -w /workspace/frontend-locales; then
    echo "WARNING: /workspace/frontend-locales is not writable for the backend user; UI translation export will fail. See docs/DEVELOPMENT.md (frontend/locales group contract)." >&2
  fi
  # setpriv drops uid/gid but does not touch HOME — left at /root it makes
  # libraries that probe $HOME (e.g. asyncpg's default SSL key lookup at
  # ~/.postgresql/postgresql.key) hit a permission error as non-root.
  export HOME=/home/appuser
  exec setpriv --reuid=appuser --regid=appuser --init-groups "$@"
fi

exec "$@"
