#!/usr/bin/env bash
# Client-side encrypted off-site backup example for Better Me Brain workspace/ using restic.
# Schedule daily via cron or systemd timer (e.g. 04:00 AM).
#
# Required env vars:
#   RESTIC_REPOSITORY   e.g. s3:https://s3.amazonaws.com/my-better-me-backup  or  rclone:oss:better-me
#   RESTIC_PASSWORD     strong client-side encryption passphrase (store safely!)
set -euo pipefail

WORKSPACE_DIR="${1:-$(cd "$(dirname "$0")/.." && pwd)/workspace}"

if ! command -v restic >/dev/null 2>&1; then
  echo "Please install restic first (e.g. sudo apt install restic / brew install restic)." >&2
  exit 1
fi

: "${RESTIC_REPOSITORY:?Set RESTIC_REPOSITORY}"
: "${RESTIC_PASSWORD:?Set RESTIC_PASSWORD}"

if ! restic snapshots >/dev/null 2>&1; then
  echo "[backup] Initializing new encrypted restic repository..."
  restic init
fi

echo "[backup] Backing up ${WORKSPACE_DIR}..."
restic backup "${WORKSPACE_DIR}" \
  --exclude "**/.state/logs/*" \
  --exclude "**/.state/ocr_models/*" \
  --exclude "**/.state/*.lock"

# Keep 14 daily, 8 weekly, 12 monthly encrypted snapshots
restic forget --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --prune
echo "[backup] Done."
