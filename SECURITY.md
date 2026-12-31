# Security Policy

1. **Zero Plaintext Secrets, PII, Real Case Fingerprints, or Host Paths in Git**: This is a public open-source repository. Never commit real personal names, ID numbers, phone numbers, home addresses, real court docket numbers, real government work-order/petition IDs, non-example agency emails, PushPlus or e-delivery token URLs, electronic signature images, OAuth tokens, Telegram Bot Tokens, SMS OTPs, browser cookies, hardcoded local usernames, or real case evidence PDFs.
2. **Local Protected Storage**: Personal profile files live strictly on the user's host under `$LEGAL_PROFILE_DIR` (default `~/legal-advisor/private_profile/`) with `chmod 700 / 600`. Persistent browser profiles and pending approval records live under `~/.config/legal-advisor/` with `chmod 700 / 600`.
3. **Human-in-the-Loop Verification & Hard Submit Gate**:
   - **Autonomous outbound submission is disabled by default** (`config/autonomy.example.json`: `"enabled": false`, `"max_per_day": 0`). Every outbound submission requires explicit review and a one-time random four-digit confirmation code verified by `scripts/approval_store.py`.
   - **Automated CAPTCHA and slider solving are disabled by default** (`config/channels.json`: `"captcha_solver": {"enabled": false}`, `"slider_solver": {"enabled": false}`), falling back to human-in-the-loop Telegram relay unless explicitly opted in by the user for their own accounts.
   - Optional SMS relay integration (`PUSHPLUS_RELAY_INBOX_URL` + `PUSHPLUS_RELAY_INBOX_TOKEN`) defaults to `silent_intercept: false`, uses bounded HTTPS leases released in `finally:`, and never logs or persists OTPs or raw SMS bodies.
   - Outbound send/submit actions are code-locked behind `scripts/approval_store.py` (exclusive `flock` + `COMMITTING` lock, full `payload_hash` covering `body_file`, bound specs and upload file bytes, plus an owner-only four-digit code with a five-attempt limit and frozen batch membership). Post-submit unexpected modals use `scripts/modal_resolver.py` (L1 declarative preferences + L2 vision triage with a hard blocklist preventing auto-clicks on payment, withdrawal, service-receipt acknowledgement, or deletion). The generic Playwright MCP browser loads `scripts/browser_submit_guard.js`, which blocks clicks/form submits on final submit/send/pay/delete labels; it is a page-level safety net, not a sandbox, and final submissions still go through the channel adapter.
   - Plan 1A live takeover binds `127.0.0.1` (never `0.0.0.0`) with a random token and 5-minute TTL.
4. **Automated Full-Repository Privacy Audit**: Every push and pull request runs `scripts/gate_check.py --channel skill-audit --skill-dir .` across the entire repository (including `tests/`, `docs/`, `skills/`, `advisor/`, `config/`, `scripts/`, and `.github/workflows/`) plus Gitleaks secret scanning.

## Optional agent sandbox

With `ADVISOR_AGENT_SANDBOX=on`, `agy` runs in `bubblewrap` (0.9.0 or later) as the same user (filesystem namespace isolation rather than separate OS accounts) and reaches credentials only through the operation broker. Isolation is checked directly and through a real `agy` tool call. A failed check pauses `agy`, keeps the bot and reminders running, and sends the owner one notice.

What stays reachable inside the sandbox:

- `agy`'s own login, as a private copy in `~/.config/legal-advisor/sandbox-state/gemini`. Agent tools can read it.
- Case files and the network.
- Local evidence files, which can be edited or deleted as before. The default copy-based sync never deletes the cloud copy; the optional `bisync` mode can.

Permissions and MCP configuration are read-only. Switching modes starts a new conversation from `MEMORY_COMPACT.md`. Frozen inputs are kept for two days, or for 30 days after their approval closes.

The optional browser needs Node (`ADVISOR_NODE_BIN` in `bot.env`, or `PATH`) and `@playwright/mcp@0.0.68` under `~/.local/lib/legal-advisor-mcp/node_modules`. If it is installed, the check also requires a screenshot.

Run on the host as the service user:

- `bash ~/legal-advisor/scripts/sandbox_mode.sh --enable` starts the broker, checks isolation and restarts the bot. If the check fails it switches itself off again.
- `python3 ~/legal-advisor/scripts/agent_launcher.py --status` shows the mode and the last check.
- `bash ~/legal-advisor/scripts/sandbox_mode.sh --disable` returns to the previous mode.
