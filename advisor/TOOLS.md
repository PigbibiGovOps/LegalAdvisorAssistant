# 运行环境与高频命令速查

启用隔离后仍用原命令调用工具。材料放在 inbox、outbound 或案件目录，生成文件在 outbound/ops，正式提交仍由委托人确认。

## 一、运行环境

- **主脑与桥接**：可插拔 `agent_runners.py`（默认 `agy`）+ `telegram_bot_bridge.py`（兼容 `telegram_agy_bridge.py`，四位码确认）。
- **Python**：`~/legal-advisor/.venv/bin` 在 `PATH` 最前，直接运行 `python3 scripts/<脚本>`。
- **浏览器**：`@playwright/mcp` 隔离时不保留登录，需登录或预填一律走 `advisor_ops.py` 的 `web-login` / `web-agent`（弹窗交 `modal_resolver.py`）；禁调 `browser_evaluate` / `browser_run_code` / `browser_handle_dialog`。
- **知识与配置**：`./skills/legal-advisor/SKILL.md`、`./config/channels.json`、`./config/portal_preferences.json`；隐私路径见 `./AGENTS.md`。

## 二、高频命令一行直达（不必翻源码或反复 `--help`）

- **跟进与提醒（`scripts/followup.py`，北京时间）**：
  - `followup.py add --kind remind|work --goal "<短句>" --at "YYYY-MM-DD HH:MM" [--case-id <id>] [--every-days N] [--until "YYYY-MM-DD HH:MM"]`
  - `followup.py list [--all]`｜`update --number N [--at ...] [--next ...] [--note ...]`｜`wait --number N --question "<问题>"`｜`done --number N --result "<结果>"`｜`cancel --number N`
- **案卷状态与官方文书入卷**：
  - `case_state.py list`｜`get <id>`｜`digest`｜`case_state.py event --case-id <id> --type <类型> --summary "<摘要>"`｜`done-deadline --case-id <id> [--name "<名>"|--date YYYY-MM-DD]`
  - `intake_official_doc.py --case-id <id> --doc-type <ruling|judgment|petition_reply|hearing_notice|supplement_notice|other> --service-date YYYY-MM-DD --file <路径>`（自动 `0444` 保护、索引并算期）
  - `case_search_index.py search -q "<词>"`｜`legal_deadlines.py --rule <规则> --start YYYY-MM-DD`｜金额必用 `legal_calc.py`
- **法条核验、排版、打包与门禁**：
  - `law_check.py lookup <法名> <条号>`（也支持 `--law`/`--article`）｜`law_check.py check --doc <路径>`
  - `build_pleading.py --input <spec.json> --output-dir <目录> [--skip-pdf]`
  - `pack_evidence.py`（`email`/`12388`/`12309`/`court_online`/`print`）｜`enhance_scan_pdf.py`（默认 `auto` 区分纸质文书扫描增强与邮寄/实物/截图原图保真；显式 `--mode document|original|clean`）｜`build_print_bundle.py`｜`pdf_img_convert.py`
  - `gate_check.py --channel <judicial|web_portal|...> --doc <路径> [--attachment <路径>]`（改 skill 后用 `--channel skill-audit`）
- **平台登录、巡查与待批（统一入口 `scripts/advisor_ops.py`）**：
  - 登录：`check-session` / `clear-session` / `login` / `web-login --channel <key> --url <url>` / `login-takeover`（8 类渠道 + 未知站 `web_portal`，政府 HTTPS 官方站可用本人手机号，其他新站等按钮授权）
  - 只读查与代签收：`check-cases --channel <court_online|petition|12315|...> [--region guangdong] [--within-days 180] [--active-only]` / `portal-read --url <链接> [--organ <机关>]` / `sign-court-delivery [--case-no <案号>] [--delivery-url <链接>]` / `petition-detail` / `check-inbox` / `search-recordings --query <词>` / `check-leads` / `list-approvals [--status PENDING]`
  - 草稿与预填：`court-drafts --action list|cleanup --court <法院名> --keep 1`｜`plan-web-form` / `web-agent` / `prepare [--live-prefill]` / `prepare-web` / `prepare-lead-12315` / `cancel` / `resolve-unknown`（准备好后输出 `[APPROVAL_CARD: <approval_id>]`）
- **信访队列与静默巡检**：
  - `petition_queue.py list`｜`petition_queue.py enqueue --target-organ "<机关>" --summary "<摘要>" --payload-json <json>`
  - `deadline_watch.py --dismiss "<案名或案号>" [--dismiss-date YYYY-MM-DD]`（委托人说办妥或不用管时，与 `case_state.py done-deadline` 和台账同步执行）
