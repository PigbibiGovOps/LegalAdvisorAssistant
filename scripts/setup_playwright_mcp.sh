#!/usr/bin/env bash
# Idempotently configure the owner's agy Playwright MCP with the submit guard
# and a narrow tool allowlist. Run manually on the host that runs agy.
set -euo pipefail

AGY_BIN="${AGY_BIN:-$HOME/.local/bin/agy}"
WORKSPACE="${ADVISOR_WORKSPACE:-$HOME/legal-advisor}"
GUARD="$WORKSPACE/scripts/browser_submit_guard.js"
PROFILE="${MCP_BROWSER_PROFILE:-$HOME/.config/legal-advisor/mcp-browser}"
OUTPUT="${MCP_BROWSER_OUTPUT:-$WORKSPACE/outbound/mcp-browser}"
CHROME="${MCP_CHROMIUM:-$HOME/.local/bin/chromium}"

SETTINGS="$HOME/.gemini/antigravity-cli/settings.json"
SANDBOX=false
PERMS_ONLY=false
if [ "${1:-}" = "--permissions-only" ]; then
  PERMS_ONLY=true
fi

if [ "${1:-}" = "--sandbox" ]; then
  umask 077
  SANDBOX=true
  PERMS_ONLY=true
  SETTINGS="$HOME/.config/legal-advisor/sandbox-config/antigravity-cli/settings.json"
else
  mkdir -p "$PROFILE" "$OUTPUT"
  chmod 700 "$PROFILE" 2>/dev/null || true
fi

if [ "$PERMS_ONLY" != "true" ]; then
  DESKTOP_UA="$(python3 -c 'import sys; sys.path.insert(0, "'"$WORKSPACE"'/scripts"); import session_manager as sm; print(sm.DESKTOP_USER_AGENT)' 2>/dev/null || echo 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Safari/537.36')"

  "$AGY_BIN" mcp add playwright npx -y @playwright/mcp@latest \
    --headless --browser chromium --executable-path "$CHROME" \
    --user-agent "$DESKTOP_UA" \
    --user-data-dir "$PROFILE" --output-dir "$OUTPUT" \
    --caps vision,pdf --idle-timeout 600000 \
    --redact-url-params token,code,access_token \
    --init-script "$GUARD"
fi

python3 - "$SETTINGS" "$HOME" "$WORKSPACE" "$SANDBOX" "$(dirname "${BASH_SOURCE[0]}")" <<'PY'
import json, sys
from pathlib import Path
allow_tools = [
    "browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_find",
    "browser_click", "browser_type", "browser_fill_form", "browser_file_upload",
    "browser_select_option", "browser_press_key", "browser_hover", "browser_tabs",
    "browser_take_screenshot", "browser_pdf_save", "browser_console_messages",
    "browser_network_request", "browser_network_requests", "browser_wait_for",
    "browser_resize", "browser_emulate_media", "browser_close",
]
deny_tools = [
    "browser_evaluate", "browser_run_code", "browser_run_code_unsafe",
    "browser_handle_dialog", "browser_drag", "browser_mouse_click_xy",
    "browser_mouse_move_xy", "browser_mouse_down", "browser_mouse_up",
]
p = Path(sys.argv[1])
home = Path(sys.argv[2])
ws = Path(sys.argv[3])
allow_commands = [
    "command(uv run)",
    "command(python3)",
    "command(ls)",
    "command(cat)",
    "command(head)",
    "command(tail)",
    "command(wc)",
    "command(find)",
    "command(grep)",
    "command(rg)",
    "command(stat)",
    "command(file)",
    "command(sha256sum)",
    "command(pdfinfo)",
    "command(pdftotext)",
    "command(date)",
    "command(mkdir)",
    "command(cp)",
    "command(gh issue list)",
    "command(gh issue view)",
]
allow_paths = [
    f"read_file({ws})",
    f"read_file({home / 'LegalCases'})",
    f"read_file({home / 'Dropbox'})",
    f"read_file({home / 'RecordingsArchive'})",
    f"write_file({home / 'LegalCases'})",
    f"write_file({ws / 'outbound'})",
    f"write_file({ws / 'inbox'})",
    f"write_file({ws / 'MEMORY.md'})",
    f"write_file({ws / 'MEMORY_COMPACT.md'})",
    f"write_file({ws / 'PORTAL_PLAYBOOKS.md'})",
    f"write_file({ws / 'skills' / 'legal-advisor'})",
    "read_url(*)",
    "execute_url(*)",
]
deny_commands = [
    "command(rm)",
    "command(sudo)",
    "command(chmod)",
    "command(chown)",
    "command(mkfs)",
    "command(dd)",
    "command(systemctl)",
    "command(kill)",
    "command(pkill)",
    "command(git push)",
    "command(gh pr merge)",
]

sandbox = sys.argv[4] == "true"
data = json.loads(p.read_text(encoding="utf-8")) if not sandbox and p.is_file() else {}
if sandbox:
    sys.path.insert(0, sys.argv[5])
    from sandbox_browser import servers as sandbox_servers
    config = p.parents[1] / "config/mcp_config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    servers = sandbox_servers(ws)
    config.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n")
perm = data.get("permissions") or {}
managed_allow_prefixes = (
    "mcp(playwright", "command(", "read_file(", "write_file(", "read_url(", "execute_url(",
)
current_allow = [x for x in (perm.get("allow") or []) if not str(x).startswith(managed_allow_prefixes)]
current_allow.extend(f"mcp(playwright/{t})" for t in allow_tools)
current_allow.extend(allow_commands)
current_allow.extend(allow_paths)

current_deny = [x for x in (perm.get("deny") or []) if not str(x).startswith(("mcp(playwright", "command("))]
current_deny.extend(f"mcp(playwright/{t})" for t in deny_tools)
current_deny.extend(deny_commands)

perm["allow"] = current_allow
perm["deny"] = current_deny
data["permissions"] = perm
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("agy_permissions_configured", f"allow={len(current_allow)}", f"deny={len(current_deny)}")
PY

if [ "$SANDBOX" = true ]; then
  echo "[setup_playwright_mcp] sandbox configuration ready"
else
  echo "[setup_playwright_mcp] configured $AGY_BIN mcp playwright with submit guard"
fi
