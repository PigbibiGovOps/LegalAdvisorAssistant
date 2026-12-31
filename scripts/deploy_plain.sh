#!/usr/bin/env bash
# Emergency path independent of the Python deployment controller and its metadata.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ws="${ADVISOR_WORKSPACE:-$HOME/legal-advisor}"
units="$HOME/.config/systemd/user"
store="$HOME/.config/legal-advisor/deployment"
skill="$HOME/.agents/skills/legal-advisor"
mode="$1"
shift
mkdir -p "$store" "$units" "$ws"/{config,scripts/adapters/local} "$skill"
exec 9>"$store/lock"
if command -v flock >/dev/null 2>&1; then
  flock -n 9
else
  mkdir "$store/lock.d" 2>/dev/null || exit 1
  trap 'rmdir "$store/lock.d" 2>/dev/null || true' EXIT
fi
systemctl --user disable --now legal-advisor-retry.timer legal-advisor-recovery.path 2>/dev/null || true
for file in unfinished.json journal.json waiting.json current.json; do
  if [[ -e "$store/$file" ]]; then mv "$store/$file" "$store/$file.disabled"; fi
done
rm -f "$store/inputs.json" "$store/unconfirmed.json"
bash "$repo/scripts/deploy_host.sh" --provision
cp "$repo"/advisor/{SOUL,TOOLS,AGENTS}.md "$ws/"
cp "$repo"/config/*.json "$ws/config/"
for file in "$@"; do install -m 700 "$repo/scripts/$file" "$ws/scripts/"; done
cp "$repo"/scripts/adapters/*.py "$ws/scripts/adapters/"
cp -R "$repo/skills/legal-advisor/." "$skill/"
cp "$repo"/deploy/*.{service,timer} "$units/"
if [[ "$mode" == --apply ]]; then bash "$repo/scripts/apply_secrets.sh" --configure; fi
bash "$repo/scripts/deploy_host.sh" --setup
systemctl --user daemon-reload
bash "$repo/scripts/deploy_host.sh" --broker
for file in "$repo"/deploy/*.timer; do
  [[ "${file##*/}" != dropbox-*.timer || -f "$HOME/.config/rclone/rclone.conf" ]] || continue
  systemctl --user enable --now "${file##*/}"
done
systemctl --user enable legal-advisor-bot.service
systemctl --user restart legal-advisor-bot.service
systemctl --user is-active --quiet legal-advisor-bot.service
