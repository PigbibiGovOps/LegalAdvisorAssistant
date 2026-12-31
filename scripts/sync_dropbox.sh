#!/usr/bin/env bash
set -euo pipefail

# Sync unified legal case directory from a Google Drive remote onto the local host via rclone,
# with safe outbound and ledger/state push-back (copy --update only, never deletes cloud originals).
# Falls back to `dropbox:` only if `gdrive:` is not configured yet.
# Keeps `~/Dropbox` symlinked to `~/LegalCases` so legacy path references never break.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/sandbox_mode.sh"
RCLONE="${RCLONE_BIN:-$HOME/.local/bin/rclone}"
LOCAL_DIR="${LEGAL_CASES_DIR:-$HOME/LegalCases}"
LEGACY_LINK="$HOME/Dropbox"
OUTBOUND_DIR="${ADVISOR_OUTBOUND_DIR:-$HOME/legal-advisor/outbound}"
MARKER="${DROPBOX_SYNC_MARKER:-$HOME/.config/legal-advisor/dropbox_last_sync}"

# The sandboxed agent can place links in both folders. Confine rclone so that a link
# can never lead a transfer to files outside them.
rclone_run() {
  if sandbox_enabled; then
    python3 -I "$SCRIPT_DIR/rclone_confined.py" "$RCLONE" "$LOCAL_DIR" "$OUTBOUND_DIR" -- "$@"
  else
    "$RCLONE" "$@"
  fi
}

if "$RCLONE" listremotes | grep -qx "gdrive:"; then
  REMOTE="${CLOUD_REMOTE:-gdrive:法律案件}"
elif "$RCLONE" listremotes | grep -qx "dropbox:"; then
  REMOTE="${DROPBOX_REMOTE:-dropbox:}"
else
  echo "[sync_cloud] Neither 'gdrive:' nor 'dropbox:' remote is configured in rclone." >&2
  exit 2
fi

if [[ "${1:-}" == --rehearse ]]; then
  exec python3 -I "$SCRIPT_DIR/state_backup.py" recover --remote "$REMOTE"
fi

# One-time lossless migration: reuse existing ~/Dropbox files inside ~/LegalCases and leave a symlink
if [ -d "$LEGACY_LINK" ] && [ ! -L "$LEGACY_LINK" ] && [ ! -e "$LOCAL_DIR" ]; then
  mv "$LEGACY_LINK" "$LOCAL_DIR"
  ln -sfn "$LOCAL_DIR" "$LEGACY_LINK"
fi

mkdir -p "$LOCAL_DIR" "$(dirname "$MARKER")"
if [ ! -e "$LEGACY_LINK" ]; then
  ln -sfn "$LOCAL_DIR" "$LEGACY_LINK"
fi

SYNC_MODE="${SYNC_MODE:-pull}"
SYNC_EXCLUDES=(
  --exclude "/法律顾问备份/**"
  --exclude ".DS_Store"
  --exclude "Thumbs.db"
  --exclude "mcp-browser/**"
  --exclude "__pycache__/**"
  --exclude "*.py"
  --exclude "*.pyc"
  --exclude "*.log"
  --exclude "*.tmp"
  --exclude ".*.lock"
  --exclude "*.lock"
  --exclude "*.bak.*"
  --exclude "~$*"
)
if [ "$SYNC_MODE" = "bisync" ]; then
  rclone_run bisync "$REMOTE" "$LOCAL_DIR" \
    "${SYNC_EXCLUDES[@]}" \
    --fast-list
else
  rclone_run copy "$REMOTE" "$LOCAL_DIR" \
    --update \
    --retries 3 \
    --low-level-retries 5 \
    --contimeout 15s \
    "${SYNC_EXCLUDES[@]}" \
    --fast-list
  # Safe one-way upload of advisor-generated deliverables (never deletes existing cloud originals)
  if [ -d "$OUTBOUND_DIR" ] && [ -n "$(ls -A "$OUTBOUND_DIR" 2>/dev/null)" ]; then
    rclone_run copy "$OUTBOUND_DIR" "$REMOTE" \
      --update \
      --retries 3 \
      --low-level-retries 5 \
      --contimeout 15s \
      "${SYNC_EXCLUDES[@]}" \
      --fast-list
  fi
  # Safe push-back of locally updated ledger and structured case-state store (never deletes cloud originals)
  LEDGER_FILE="$LOCAL_DIR/案件总台账.md"
  if [ -s "$LEDGER_FILE" ]; then
    rclone_run copy "$LEDGER_FILE" "$REMOTE" \
      --update \
      --retries 3 \
      --low-level-retries 5 \
      --contimeout 15s
  fi
  STATE_DIR="$LOCAL_DIR/案件状态"
  if [ -d "$STATE_DIR" ] && [ -n "$(ls -A "$STATE_DIR" 2>/dev/null)" ]; then
    if [[ "$REMOTE" == *: ]]; then
      REMOTE_STATE="${REMOTE}案件状态"
    else
      REMOTE_STATE="${REMOTE%/}/案件状态"
    fi
    rclone_run copy "$STATE_DIR" "$REMOTE_STATE" \
      --update \
      --retries 3 \
      --low-level-retries 5 \
      --contimeout 15s \
      "${SYNC_EXCLUDES[@]}" \
      --fast-list
  fi
fi

touch "$MARKER"

# Run directly on the host. Backup health has its own freshness alert.
if [ -z "${ADVISOR_BROKER_SOCKET:-}${ADVISOR_BROKERED:-}" ]; then
  # Bound the backup so a slow remote cannot hold the timer unit and block deploy cutover.
  BACKUP_GUARD=()
  if command -v timeout >/dev/null 2>&1; then BACKUP_GUARD=(timeout --kill-after=10 600); fi
  if command -v nice >/dev/null 2>&1; then BACKUP_GUARD+=(nice -n 19); fi
  ${BACKUP_GUARD[@]+"${BACKUP_GUARD[@]}"} python3 -I "$SCRIPT_DIR/state_backup.py" backup --remote "$REMOTE" || echo "[sync_cloud] State backup failed" >&2
fi

# Refresh incremental offline FTS5 search index after cloud sync (non-fatal)
INDEX_SCRIPT="${ADVISOR_WORKSPACE:-$HOME/legal-advisor}/scripts/case_search_index.py"
VENV_PY="${ADVISOR_WORKSPACE:-$HOME/legal-advisor}/.venv/bin/python3"
if [ -f "$INDEX_SCRIPT" ]; then
  if [ -x "$VENV_PY" ]; then
    "$VENV_PY" "$INDEX_SCRIPT" index --root "$LOCAL_DIR" >/dev/null 2>&1 || true
  else
    python3 "$INDEX_SCRIPT" index --root "$LOCAL_DIR" >/dev/null 2>&1 || true
  fi
fi

# Inbox originals may be the only copy until the next verified backup.
echo "[sync_cloud] OK ($(TZ=Asia/Shanghai date -Iseconds)) ${REMOTE} -> $LOCAL_DIR"
