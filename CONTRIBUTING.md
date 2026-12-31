# Contributing

Thank you for your interest in contributing to `LegalAdvisorAssistant`!

## Guidelines

1. **Privacy First**: Never commit real personal names, ID numbers, phone numbers, addresses, real docket numbers (always use the synthetic `示` court code such as `（2026）示0001民初0001号`), real government work-order/petition numbers, real PushPlus/delivery URL tokens, non-example email addresses, credentials, cookies, or real case files. Use synthetic placeholders in all tests and docs.
2. **Conventional Commits**: Use Conventional Commit prefixes (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).
3. **Verification**: Run the unit tests and full-repository PII audit before opening a PR:
   ```bash
   python3 tests/test_gates.py
   python3 tests/test_workflow_ops.py
   python3 scripts/gate_check.py --channel skill-audit --skill-dir .
   ```
4. **Human-in-the-Loop Safety**: Preserve code-enforced pre-submit approval gates (`ApprovalStore`) and safe disabled-by-default autonomy/CAPTCHA settings for all external submission channels.
