# External Dead-Man's Switch (Cloudflare Worker)

Replaces unreliable GitHub Actions `schedule` polling with a push-based heartbeat:
Your host's local `legal-advisor-watchdog.timer` (every 5 min) sends `POST /ping` when healthy;
Cloudflare Cron Trigger (`*/15 * * * *`) alerts Telegram if silence exceeds `MAX_SILENCE_MIN` (45 min).

## Setup

1. Copy `wrangler.toml.example` to a local untracked `wrangler.toml` (or deploy via GitHub Actions) and bind a KV namespace (`WATCHDOG_KV`).
2. Set Worker secrets (`wrangler secret put`):
   - `PING_TOKEN` (random 32+ char token)
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. Add `WATCHDOG_DEADMAN_URL=https://<worker-host>/ping` and `WATCHDOG_DEADMAN_TOKEN=<PING_TOKEN>` into your host's protected `~/.config/legal-advisor/bot.env` (`chmod 600`).
