# LegalAdvisorAssistant AGENTS.md

## What this repository is

Open-source legal workflow & case management assistant (`LegalAdvisorAssistant`) providing single-window Telegram orchestration, pleading/evidence packaging, deterministic citation & deadline checks, code-enforced pre-submit approval gates, a visual web agent (`web_agent_runner.py`), and pluggable channel adapters (`womail`, `court_online`, `petition`, `12315`, `gdla_bar`, `gd_ysqgk`, `hotline12345`, `web_portal`).

## Stack

- Python 3.11+ (`scripts/`, `scripts/adapters/`, `tests/`)
- Playwright Chromium persistent profiles & PyMuPDF / Pillow / python-docx
- Pluggable agent/LLM runner layer (`scripts/agent_runners.py`: `agy`, `claude`, `codex`, `gemini`, `openai_compat`, `custom`) + single-window Telegram bridge (`scripts/telegram_bot_bridge.py` / `scripts/telegram_agy_bridge.py`) + optional `systemd` user timers on Linux/macOS hosts
- Zero-fork personal customization overlay (`scripts/personal_profile.py`, `docs/customization.md`, `~/.config/legal-advisor/custom/`) with code-enforced safety invariants

## Layout

- `advisor/` — Runtime persona, permissions, and memory workspace rules (`advisor/AGENTS.md`, `SOUL.md`, `TOOLS.md`, `MEMORY.md`)
- `config/` — Declarative channel gates, autonomy defaults (`enabled: false`), and calendar definitions
- `deploy/` — Example `systemd` user service and timer templates
- `scripts/` — Core bridge, Telegram gateway (`tg_client.py`), atomic I/O (`io_utils.py`), gates, packager, watcher, and `scripts/adapters/` channel plugins
- `skills/legal-advisor/` — Unified legal advisor skill and references
- `tests/` — Offline unit and regression test suites (synthetic fixtures only)

## Local checks

```bash
python3 tests/test_gates.py
python3 tests/test_watchdog.py
python3 tests/test_model_selector.py
python3 tests/test_bridge.py
python3 tests/test_workflow_ops.py
python3 tests/test_captcha_solver.py
python3 tests/test_slider_solver.py
python3 tests/test_autonomy_policy.py
python3 tests/test_case_ops.py
python3 tests/test_case_event_bus.py
python3 tests/test_governance_constraints.py
python3 tests/test_identity_mode.py
python3 tests/test_12345_identity_cases.py
python3 tests/test_enhance_scan_pdf.py
python3 tests/test_pdf_img_convert.py
python3 tests/test_auth_flows.py
python3 tests/test_web_agent.py
python3 tests/test_personal_profile.py
python3 tests/test_agent_runners.py
python3 tests/test_static_ast.py
python3 scripts/gate_check.py --channel skill-audit --skill-dir .
```

## Do not

- Do not bypass `ApprovalStore` or submit any external email, court filing, petition, or regulatory report without explicit four-digit confirmation from the user. Never use the generic Playwright MCP browser to click a final submit/send/confirm/payment button; always route final submissions through the channel adapter + `ApprovalStore`.
- **Optional Tier-2 policy (`config/autonomy.example.json`)**: Disabled by default (`"enabled": false`, `"max_per_day": 0`) in this open-source distribution. Unlinked first-time matters and all Tier-1 judicial filings/appeals/retrials/protests/reconsideration/terminal `信访复核`/withdrawals/settlements/payments remain code-blocked and strictly human-confirmed.
  - When explicitly opted in via local `~/.config/legal-advisor/autonomy.json`, established active real-name cases may allow bounded non-dispositive follow-ups (`womail` with prior/case/route-discovered `.gov.cn` recipients, `gd_ysqgk`, `12309` procedural supervision only, `12388`, `12389`).
  - Optional Tier-2 also supports `court_online` read-only `dossier_reading_request` & scoped `--court` + `--keep >= 1` draft cleanup, `"不满意"` `petition_evaluate`, `petition_review`, and official `https://*.gov.cn` portals.
- Explicitly declare the per-action identity mode (`real_name` vs `anonymous`) when submitting to platforms that support both modes; never silently switch identity mode without approval.
- Do not pin third-party GitHub Actions to mutable tags; always use full commit SHAs with minimal permissions (`contents: read`).

<!-- content-boundary:begin -->
- Public open-source repository: NEVER commit personal PII (phone numbers, ID numbers, addresses), real docket or work-order numbers, non-example agency emails, credentials, SMS OTP codes, session cookies, hardcoded home paths, private org/repo names, or real case evidence files.
- All secrets and cloud tokens enter exclusively via local `chmod 600` runtime env files on the user's host.
<!-- content-boundary:end -->

## Commits and pull requests

- Use English Conventional Commits (`feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `ci`) with headers at most 72 characters.
- Run all unit tests and full-repository `skill-audit` zero-PII checks (`--skill-dir .`) before pushing.
