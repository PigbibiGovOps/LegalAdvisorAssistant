#!/usr/bin/env bash
set -euo pipefail

# Idempotently apply runtime secrets onto the local agy Telegram bridge & rclone without echoing secrets.
# Model is pinned (default: gemini-4-neon-high) and only updated manually via ADVISOR_MODEL or bot.env.
export PATH="$HOME/.local/bin:$PATH"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRY_RUN="${DRY_RUN:-false}"
ENV_FILE="$HOME/.config/legal-advisor/bot.env"

echo "[apply_secrets] dry_run=${DRY_RUN}"

if [ "$DRY_RUN" = "true" ]; then
  echo "[apply_secrets] dry-run: would deploy workspace, update chmod-600 bot.env & rclone.conf, enable timers, and restart legal-advisor-bot.service."
  exit 0
fi

# The controller calls back here only after validating the staged workspace.
if [ "${1:-}" != "--configure" ] && [ "${1:-}" != "--save-inputs" ]; then
  exec "$REPO_ROOT/scripts/deploy_workspace.sh" --apply
fi

# A guarded switch renders into a private shadow before publishing either file.
if [ "${1:-}" = --configure ] && [ -n "${2:-}" ]; then
  ENV_FILE="$2/bot.env"
fi

# Update bot.env atomically (chmod 600 temp file + os.replace, never echoes secrets)
python3 - "$ENV_FILE" "$@" <<'PY'
import os, pathlib, sys
p = pathlib.Path(sys.argv[1])
p.parent.mkdir(parents=True, exist_ok=True)
os.chmod(p.parent, 0o700)
kv = {}
if p.exists():
    for ln in p.read_text(encoding="utf-8").splitlines():
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            kv[k.strip()] = v.strip()
managed_keys = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "ADVISOR_MODEL",
    "GEMINI_API_KEY",
    "CAPTCHA_GEMINI_MODEL",
    "CAPTCHA_SOLVER_BACKENDS",
    "CAPTCHA_AUTO_SOLVE",
    "AI_GATEWAY_URL",
    "AI_GATEWAY_TOKEN",
    "AI_GATEWAY_SECRET",
    "AI_GATEWAY_CALLER_ID",
    "AI_SERVICE_URL",
    "AI_SERVICE_TOKEN",
    "AI_SERVICE_CLIENT_ID",
    "AI_SERVICE_REFRESH_TOKEN",
    "AI_SERVICE_VISION_SCENARIO",
    "AI_SERVICE_TEXT_SCENARIO",
    "SMS_SILENT_INTERCEPT",
    "SLIDER_AUTO_SOLVE",
    "MODAL_VISION_RESOLVE",
    "WATCHDOG_DEADMAN_URL",
    "WATCHDOG_DEADMAN_TOKEN",
    "PUSHPLUS_RELAY_INBOX_URL",
    "PUSHPLUS_RELAY_INBOX_TOKEN",
    "SMS_REALTIME_ENABLED",
    "SMS_REALTIME_INTERVAL_SEC",
    "SMS_WEBHOOK_BIND_HOST",
    "SMS_WEBHOOK_PORT",
    "SMS_WEBHOOK_TOKEN",
    "WOMAIL_PHONE",
    "WOMAIL_USER",
    "WOMAIL_PWD",
    "WOMAIL_SMTP_USER",
    "WOMAIL_SMTP_AUTH_CODE",
    "COURT_ONLINE_USER",
    "COURT_ONLINE_PWD",
    "P12315_USER",
    "P12315_PWD",
    "P12309_USER",
    "P12309_PWD",
    "P12309_PHONE",
    "P12315_PORTAL_URL",
    "GD_SSO_USER",
    "GD_SSO_PWD",
    "PETITION_USER",
    "PETITION_PWD",
    "PETITION_PORTAL_URL",
    "PETITION_SMS_PRESET",
    "TAKEOVER_BIND_HOST",
    "TAKEOVER_ADVERTISE_HOST",
)
if sys.argv[2] == "--save-inputs":
    import json
    keys = (*managed_keys, "RCLONE_GDRIVE_TOKEN", "RCLONE_GDRIVE_CLIENT_ID",
            "RCLONE_GDRIVE_CLIENT_SECRET", "RCLONE_DROPBOX_TOKEN")
    with open(sys.argv[3], "x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump({k: os.environ[k] for k in keys if k in os.environ}, stream)
    sys.exit(0)
for key in managed_keys:
    val = os.environ.get(key, "").replace("\r", "").replace("\n", "").strip()
    if val:
        kv[key] = val
    elif key in ("TAKEOVER_BIND_HOST", "TAKEOVER_ADVERTISE_HOST"):
        kv.pop(key, None)
kv.setdefault("ADVISOR_WORKSPACE", str(pathlib.Path.home() / "legal-advisor"))
kv.setdefault("AGY_BIN", str(pathlib.Path.home() / ".local/bin/agy"))
kv.setdefault("ADVISOR_MODEL", "gemini-4-neon-high")
if kv.get("ADVISOR_AGY_MODE") == "accept-edits":
    kv.pop("ADVISOR_AGY_MODE", None)
content = "\n".join(f"{k}={v}" for k, v in sorted(kv.items())) + "\n"
tmp = p.parent / f".{p.name}.{os.getpid()}.tmp"
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
except Exception:
    tmp.unlink(missing_ok=True)
    raise
PY

if [ "$1" = --save-inputs ]; then exit 0; fi

# Configure Google Drive (5 TB primary) and/or Dropbox rclone remotes if secrets provided
if [ -n "${RCLONE_GDRIVE_TOKEN:-}" ] || [ -n "${RCLONE_DROPBOX_TOKEN:-}" ]; then
  RCLONE_CONF_DIR="${2:-$HOME/.config/rclone}"
  RCLONE_CONF="$RCLONE_CONF_DIR/rclone.conf"
  mkdir -p "$RCLONE_CONF_DIR"
  chmod 700 "$RCLONE_CONF_DIR"
  python3 - "$RCLONE_CONF" <<'PY'
import configparser, io, os, pathlib, sys
conf_path = pathlib.Path(sys.argv[1])
cp = configparser.ConfigParser(interpolation=None)
if conf_path.exists():
    cp.read(str(conf_path), encoding="utf-8")
gtok = os.environ.get("RCLONE_GDRIVE_TOKEN", "").replace("\r", "").replace("\n", "").strip()
if gtok:
    gsec = {"type": "drive", "scope": "drive", "token": gtok}
    cid = os.environ.get("RCLONE_GDRIVE_CLIENT_ID", "").replace("\r", "").replace("\n", "").strip()
    csec = os.environ.get("RCLONE_GDRIVE_CLIENT_SECRET", "").replace("\r", "").replace("\n", "").strip()
    if cid:
        gsec["client_id"] = cid
    if csec:
        gsec["client_secret"] = csec
    cp["gdrive"] = gsec
dtok = os.environ.get("RCLONE_DROPBOX_TOKEN", "").replace("\r", "").replace("\n", "").strip()
if dtok:
    cp["dropbox"] = {"type": "dropbox", "token": dtok}
buf = io.StringIO()
cp.write(buf)
tmp = conf_path.parent / f".{conf_path.name}.{os.getpid()}.tmp"
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(buf.getvalue())
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, conf_path)
except Exception:
    tmp.unlink(missing_ok=True)
    raise
PY
  echo "[apply_secrets] rclone cloud remote(s) configured."
fi

# The plain installer may also refresh credentials directly.
if [ -z "${2:-}" ]; then
  systemctl --user disable --now session-keepalive.timer 2>/dev/null || true
fi
