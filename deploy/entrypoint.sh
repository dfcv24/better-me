#!/usr/bin/env bash
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if ! getent group "${PGID}" >/dev/null 2>&1; then
  groupadd -g "${PGID}" betterme
fi
GROUP_NAME="$(getent group "${PGID}" | cut -d: -f1)"

if ! id -u betterme >/dev/null 2>&1; then
  useradd -u "${PUID}" -g "${GROUP_NAME}" -m -s /bin/bash betterme
fi

mkdir -p /workspace
chown -R "${PUID}:${PGID}" /workspace
if [ -f /app/.env ]; then
  chown "${PUID}:${PGID}" /app/.env || true
fi

# Ensure git identity exists for workspace auto-snapshots
gosu betterme git config --global user.name "${GIT_AUTHOR_NAME:-Better Me}" || true
gosu betterme git config --global user.email "${GIT_AUTHOR_EMAIL:-better-me@local}" || true
gosu betterme git config --global --add safe.directory /workspace || true

exec gosu betterme "$@"
