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

if ! cfg_err="$(restic cat config 2>&1 >/dev/null)"; then
  if printf '%s' "${cfg_err}" | grep -Eqi 'does not exist|Is there a repository|no such file|not found'; then
    echo "[backup] Initializing new encrypted restic repository..."
    restic init
  else
    echo "[backup] Failed to access restic repository: ${cfg_err}" >&2
    exit 1
  fi
fi

SNAP_DIR="${WORKSPACE_DIR}/.state/db_snapshots"
cleanup() {
  rm -rf "${SNAP_DIR}"
}
trap cleanup EXIT

# Create consistent online snapshots of active SQLite WAL databases before restic reads files
if command -v python3 >/dev/null 2>&1; then
  rm -rf "${SNAP_DIR}"
  mkdir -p "${SNAP_DIR}"
  python3 - "${WORKSPACE_DIR}" "${SNAP_DIR}" <<'PY'
import os, pathlib, sqlite3, sys

ws = pathlib.Path(sys.argv[1]).resolve()
snap = pathlib.Path(sys.argv[2]).resolve()
for root, dirs, files in os.walk(ws):
    root_p = pathlib.Path(root)
    if snap in root_p.parents or root_p == snap:
        dirs[:] = []
        continue
    for name in files:
        if not name.endswith((".db", ".sqlite", ".sqlite3")):
            continue
        src = root_p / name
        rel = src.relative_to(ws)
        dst = snap / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as sconn, sqlite3.connect(str(dst)) as dconn:
                sconn.backup(dconn)
        except Exception as exc:
            print(f"[backup] warn: sqlite snapshot skipped for {rel}: {exc}", file=sys.stderr)
PY
fi

echo "[backup] Backing up ${WORKSPACE_DIR}..."
restic backup "${WORKSPACE_DIR}" \
  --exclude "**/.state/logs/*" \
  --exclude "**/.state/ocr_models/*" \
  --exclude "**/.state/*.lock" \
  --exclude "**/*.db-wal" \
  --exclude "**/*.db-shm" \
  --exclude "**/*.sqlite-wal" \
  --exclude "**/*.sqlite-shm" \
  --exclude "**/*.sqlite3-wal" \
  --exclude "**/*.sqlite3-shm"

# Keep 14 daily, 8 weekly, 12 monthly encrypted snapshots
restic forget --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --prune
echo "[backup] Done."
