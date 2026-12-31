#!/usr/bin/env bash
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

# Deploy version-controlled advisor workspace, single-source scripts, declarative config,
# unified legal-advisor skill, and systemd units onto the target host.
source "$(dirname "${BASH_SOURCE[0]}")/sandbox_mode.sh"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ADVISOR_WS="${ADVISOR_WORKSPACE:-$HOME/legal-advisor}"
SKILL_DST="$HOME/.agents/skills/legal-advisor"


if [ "$1" = --agy ]; then
  SANDBOX_CHECK_MAX_SEC=180 SANDBOX_ASYNC="$3" sandbox_service_check --agy "$2"
  exit 0
fi
if [ "$1" = --broker ]; then
  export SANDBOX_CHECK_MAX_SEC=215
  if [[ "${2:-}" == --direct ]]; then export SANDBOX_CHECK_MAX_SEC=38; fi
  if sandbox_enabled; then
    rm -f "$HOME/.config/legal-advisor/sandbox-check.json"
    systemctl --user enable legal-advisor-broker.service &&
      systemctl --user restart legal-advisor-broker.service &&
      sandbox_service_check "${2:---recheck}" &&
      systemctl --user is-active --quiet legal-advisor-broker.service || {
        python3 "$REPO_ROOT/scripts/sandbox_health.py" --deploy-failed
        exit 1
      }
  elif systemctl --user is-enabled --quiet legal-advisor-broker.service ||
       systemctl --user is-active --quiet legal-advisor-broker.service; then
    systemctl --user disable --now legal-advisor-broker.service
  fi
  exit 0
fi
if [ "$1" = --provision ]; then
  # Provision a first install only. Never repair a candidate by mutating the live interpreter.
  VENV_DIR="$ADVISOR_WS/.venv"
  if [ "${SKIP_VENV_SETUP:-0}" != "1" ] && [ ! -x "$VENV_DIR/bin/python3" ]; then
    UV_BIN="${UV_BIN:-$HOME/.local/bin/uv}"
    if [ ! -x "$UV_BIN" ]; then
      UV_BIN="$(command -v uv)"
    fi
    "$UV_BIN" venv "$VENV_DIR"
    "$UV_BIN" pip install --python "$VENV_DIR/bin/python3" \
      pymupdf pillow numpy python-docx playwright rapidocr-onnxruntime
  fi
  exit 0
fi
mkdir -p "$ADVISOR_WS"/{inbox,outbound,skills,scripts/adapters/local}
python3 -I - "$REPO_ROOT/scripts" "$ADVISOR_WS/MEMORY.md" "$REPO_ROOT/advisor/MEMORY.md" <<'PYTHON'
import sys
sys.path.insert(0, sys.argv[1])
from trusted_files import seed_memory
seed_memory(*sys.argv[2:])
PYTHON

# Create the local B-level autonomy policy once; never overwrite owner edits.
AUTONOMY_FILE="$HOME/.config/legal-advisor/autonomy.json"
if [ ! -f "$AUTONOMY_FILE" ]; then
  cp "$REPO_ROOT/config/autonomy.example.json" "$AUTONOMY_FILE"
  chmod 600 "$AUTONOMY_FILE"
fi

ln -sfn "$SKILL_DST" "$ADVISOR_WS/skills/legal-advisor"
rm -f "$ADVISOR_WS/skills/legal-case-strategy" "$ADVISOR_WS/skills/petition-supervision-workflow" "$ADVISOR_WS/skills/legal-pleading-workflow"

# Archive deprecated global split skills so agy only loads the unified legal-advisor skill.
LEGACY_SKILL_BACKUP="$HOME/.agents/skills/_legacy_backup"
mkdir -p "$LEGACY_SKILL_BACKUP"
for legacy in legal-case-strategy legal-pleading-workflow petition-supervision-workflow; do
  if [ -d "$HOME/.agents/skills/$legacy" ]; then
    mv "$HOME/.agents/skills/$legacy" "$LEGACY_SKILL_BACKUP/${legacy}.$(date +%Y%m%d%H%M%S)"
  fi
done

# Keepalive timer is retired in favor of Just-In-Time layered auth (password -> silent SMS -> QR on active demand)
systemctl --user disable --now session-keepalive.timer 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/session-keepalive.timer" "$HOME/.config/systemd/user/session-keepalive.service"
# Ensure headless Chromium symlink exists in ~/.local/bin so build_pleading.py & Playwright run natively
if sandbox_enabled; then
  if [ ! -x "$HOME/.local/bin/chromium" ]; then
    for chrome in "$HOME"/.cache/ms-playwright/chromium-*/chrome-linux64/chrome; do
      [ -x "$chrome" ] || continue
      mkdir -p "$HOME/.local/bin"
      ln -sfn "$chrome" "$HOME/.local/bin/chromium"
      break
    done
  fi
elif ! command -v chromium >/dev/null 2>&1 && [ -d "$HOME/.cache/ms-playwright" ]; then
  CHROME_FOUND="$(find "$HOME/.cache/ms-playwright" -maxdepth 4 -type f -name chrome 2>/dev/null | head -n 1 || true)"
  if [ -n "$CHROME_FOUND" ]; then
    mkdir -p "$HOME/.local/bin"
    ln -sfn "$CHROME_FOUND" "$HOME/.local/bin/chromium"
  fi
fi

# Ensure PORTAL_PLAYBOOKS.md is synced from persistent self-learned store (never wiping learned rules)
ADVISOR_WORKSPACE="$ADVISOR_WS" python3 -c "import sys; sys.path.insert(0, '$ADVISOR_WS/scripts'); import portal_playbooks as pp; pp.sync_playbooks_markdown()" || true

# Refresh read-only ACTIVE_CASES_DIGEST.md from durable case_state store if present
if [ -d "${LEGAL_CASE_STATE_DIR:-$HOME/LegalCases/案件状态}" ]; then
  python3 "$ADVISOR_WS/scripts/case_state.py" digest --output "$ADVISOR_WS/ACTIVE_CASES_DIGEST.md" >/dev/null 2>&1 || true
fi

# Sync agy headless permissions so MEMORY.md / skills / LegalCases edits never get falsely blocked
if [ -f "$REPO_ROOT/scripts/setup_playwright_mcp.sh" ] && ! sandbox_enabled; then
  ADVISOR_WORKSPACE="$ADVISOR_WS" bash "$REPO_ROOT/scripts/setup_playwright_mcp.sh" --permissions-only || true
fi
