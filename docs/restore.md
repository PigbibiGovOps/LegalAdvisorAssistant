# Recover a lost computer

Use a new Linux account with a working systemd user manager, the same absolute home and data paths as before, a synchronized clock and space for both a staged copy and a live copy. Retire the old instance first.

Keep other workers and deployment jobs stopped. Use a trusted checkout of the release that made the backup or a compatible newer release. Run from the checkout root, outside the runtime workspace.

## Collect inputs once

Have the owner sign in to the official agy CLI on this computer and provide repository access separately. Install Python 3.11+, uv, rclone and agy in the locations below, plus Git, Node with npx, Chromium dependencies and bubblewrap for isolated installations.

Arrange the previous browser and sandbox configuration before starting services. Keep the previous isolation setting. Restore the original local overrides in the private runtime configuration, including custom paths if any.

Inject the following through the owner's private secret store or protected deployment environment. Never paste values into chat, command lines, the checkout or a log. Do not display the environment.

- Supply `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and the owner's Drive authorization `RCLONE_GDRIVE_TOKEN`. For a custom OAuth client include `RCLONE_GDRIVE_CLIENT_ID` and `RCLONE_GDRIVE_CLIENT_SECRET`. Alternatively restore the original private rclone configuration and omit those Drive variables. Preserve any existing crypt remote, its keys and the original `CLOUD_REMOTE`. The ordinary generated Drive configuration has no client-side encryption. Check the parent folder's sharing before use.
- Restore the original `ADVISOR_MODEL` if pinned, and the configured account, mail, SMS, gateway and watchdog inputs from the managed keys in `scripts/apply_secrets.sh`. The owner must renew expired authorizations. No browser sessions or confirmation codes come from the backup.
- The default layout uses `$HOME/legal-advisor`, `$HOME/LegalCases` and `gdrive:法律案件`. For a custom layout set the same `ADVISOR_WORKSPACE`, `LEGAL_CASES_DIR`, `LEGAL_CASE_STATE_DIR`, `LEGAL_EVIDENCE_INDEX_DIR`, `ADVISOR_INBOX_DIR` and `ADVISOR_OUTBOUND_DIR` in the recovery environment and private service configuration. For an older Dropbox installation use the original `DROPBOX_REMOTE` as the recovery source and the owner's matching rclone configuration.

## Run once in Bash

Use a private shell with tracing disabled. No bot or timer should be running. The configuration-only mode prepares credentials without starting the bot.

The recovery command verifies the newest dated archive in the sibling folder `法律顾问备份`, including `originals.json` when present, in private temporary storage before installing files. Omit `--apply` on that command for a rehearsal only and stop there.

```bash
set -euo pipefail
umask 077
export PATH="$HOME/.local/bin:$PATH"
export ADVISOR_WORKSPACE="${ADVISOR_WORKSPACE:-$HOME/legal-advisor}"
remote="${CLOUD_REMOTE:-gdrive:法律案件}"
test -x "$HOME/.local/bin/agy"
test -x "$HOME/.local/bin/rclone"
test -n "$TELEGRAM_BOT_TOKEN"
test -n "$TELEGRAM_CHAT_ID"
mkdir -p "$ADVISOR_WORKSPACE" "$HOME/.config/legal-advisor"
bash scripts/apply_secrets.sh --configure
test "$(stat -c %a "$HOME/.config/legal-advisor/bot.env")" = 600
test "$(stat -c %a "$HOME/.config/rclone/rclone.conf")" = 600
bash scripts/deploy_host.sh --provision
py="$ADVISOR_WORKSPACE/.venv/bin/python3"
"$py" -m playwright install chromium
result=0
"$py" -I scripts/state_backup.py recover --remote "$remote" --apply || result=$?
case "$result" in
  0|3) ;;
  *) exit "$result" ;;
esac
test -s "$ADVISOR_WORKSPACE/MEMORY.md"
test -f "$HOME/.config/legal-advisor/autonomy.json" || printf '%s\n' '{"enabled":false}' > "$HOME/.config/legal-advisor/autonomy.json"
bash scripts/deploy_workspace.sh --deploy
systemctl --user is-active --quiet legal-advisor-bot.service
systemctl --user is-active --quiet dropbox-sync.timer
systemctl --user is-active --quiet dropbox-restore-check.timer
systemctl --user is-active --quiet legal-advisor-watchdog.timer
```

## Interpret the result

- **Exit 0:** everything is back. If the command says that the old backup did not contain originals, tell the owner that those files need another copy.
- **Exit 3:** the records and all intact files are back. Continue with the remaining commands, then tell the owner the file names the command printed. A different file that already exists on this computer is kept and named too.
- **Anything else:** stop. Check authorization, the newest archive, free space and that the original folders are used. Keep the old computer offline.

Replaced state files are kept under `~/.config/legal-advisor/ops`.

## Afterwards

Ask the owner to open one restored document and to look at the reminders. Automatic filing stays off until the owner turns it on again. Submissions that were in progress must be checked with the owner, never repeat an old confirmation.

## What the backup covers

Once a day the state is saved to the folder `法律顾问备份` next to the case folder on the owner's Drive. Files that exist only on this computer are added in steps of a few minutes, files over 64 MiB are not, and the owner is told their names. On the first of each month the newest backup is tried in a private folder. `bash scripts/sync_dropbox.sh --rehearse` does the same by hand.
