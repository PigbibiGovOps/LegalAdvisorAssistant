# Read the final EnvironmentFile assignment without evaluating shell code.
sandbox_enabled() {
  [ -f "$HOME/.config/legal-advisor/bot.env" ] && awk '
    /^[[:space:]]*ADVISOR_AGENT_SANDBOX[[:space:]]*=/ {
      value=$0
      sub(/^[^=]*=[[:space:]]*/, "", value)
      sub(/[[:space:]]*$/, "", value)
    }
    END {exit !(value == "on" || value == "\"on\"" || value == "\047on\047")}
  ' "$HOME/.config/legal-advisor/bot.env"
}

sandbox_service_check() {
  local options=(--wait --pipe) command=("$HOME/legal-advisor/scripts/agent_launcher.py" "${1:---check}")
  if [[ "${1:-}" == --direct || "${1:-}" == --agy ]]; then
    command=(-I -B "$HOME/.config/legal-advisor/deployment/recovery/scripts/sandbox_check.py" "$@")
  fi
  if [[ "${SANDBOX_ASYNC:-0}" == 1 ]]; then options=(--no-block); fi
  systemd-run --user "${options[@]}" --collect --quiet \
    -p "RuntimeMaxSec=${SANDBOX_CHECK_MAX_SEC:-infinity}" \
    -p "Environment=PATH=$HOME/legal-advisor/.venv/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
    -p "EnvironmentFile=$HOME/.config/legal-advisor/bot.env" -p "WorkingDirectory=$HOME/.config/legal-advisor" \
    "$HOME/legal-advisor/.venv/bin/python3" "${command[@]}"
}

sandbox_set() {
  local env="$HOME/.config/legal-advisor/bot.env" tmp
  [ -f "$env" ] || { echo "bot.env not found" >&2; return 1; }
  tmp="$(umask 077; mktemp "$env.XXXXXX")" || return 1
  if { grep -vE '^[[:space:]]*ADVISOR_AGENT_SANDBOX[[:space:]]*=' "$env"; echo "ADVISOR_AGENT_SANDBOX=$1"; } > "$tmp"; then
    mv "$tmp" "$env"
  else
    rm -f "$tmp"
    return 1
  fi
}

sandbox_restart_bot() {
  python3 "$HOME/legal-advisor/scripts/wait_bridge_idle.py" --timeout 180 || true
  systemctl --user restart legal-advisor-bot.service && sleep 2 &&
    systemctl --user is-active legal-advisor-bot.service
}

sandbox_disable() {
  sandbox_set off && systemctl --user disable --now legal-advisor-broker.service
  sandbox_restart_bot
}

# A failed activation returns to the previous, unsandboxed service.
sandbox_enable() {
  command -v bwrap >/dev/null || { echo "bubblewrap is not installed" >&2; return 1; }
  if sandbox_set on && systemctl --user enable legal-advisor-broker.service &&
     systemctl --user restart legal-advisor-broker.service && sandbox_service_check; then
    sandbox_restart_bot && echo "SANDBOX ON"
    return
  fi
  sandbox_disable
  echo "SANDBOX CHECK FAILED, SWITCHED BACK OFF"
  return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}" in
    --check) sandbox_service_check ;;
    --enable) sandbox_enable ;;
    --disable) sandbox_disable ;;
    *) echo "usage: sandbox_mode.sh --enable | --disable | --check" >&2; exit 2 ;;
  esac
fi
